"""Kalender-Feed der Vertragsfristen (ICS): RFC 5545, bin/calendar, Status, Einrichtung."""
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
sys.path.insert(0, str(MODULE / "lib"))
import havora_calendar as hcal  # noqa: E402

D = datetime.date
NOW = datetime.datetime(2026, 11, 11, 8, 0, tzinfo=datetime.timezone.utc)
CONTRACT = {"id": 7, "title": "Strom; Büro, Hauptsitz", "correspondent": "Stadtwerke Musterstadt GmbH & Co. KG",
            "number": "V-123\\4", "end": D(2027, 12, 31), "notice": "3 Monate zum Quartalsende",
            "renewal": "um 12 Monate", "cancel_by": D(2027, 9, 30),
            "modified": datetime.datetime(2026, 10, 1, 12, 30, tzinfo=datetime.timezone.utc)}


def unfold(text):
    return text.replace("\r\n ", "")


def props(text):
    return [line for line in unfold(text).split("\r\n") if line]


# --- RFC 5545 ---------------------------------------------------------------
def test_escape():
    assert hcal.escape("a\\b;c,d\ne\r\nf") == "a\\\\b\\;c\\,d\\ne\\nf"


def test_fold_octets_and_utf8():
    line = "DESCRIPTION:" + "ä" * 100 + "x" * 50
    folded = hcal.fold(line)
    parts = folded.split("\r\n")
    assert len(parts) > 1
    for i, part in enumerate(parts):
        assert len(part.encode("utf-8")) <= 75
        assert i == 0 or part.startswith(" ")
        part.encode("utf-8").decode("utf-8")      # kein halbes Zeichen
    assert folded.replace("\r\n ", "") == line
    assert hcal.fold("kurz") == "kurz"


def test_calendar_valid():
    text = hcal.calendar([CONTRACT], "dms.muster.de", "https://dms.muster.de", NOW, [60, 30, 7, 0])
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    for raw in text.split("\r\n")[:-1]:
        assert len(raw.encode("utf-8")) <= 75
    lines = props(text)
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-1] == "END:VCALENDAR"
    assert "VERSION:2.0" in lines and any(x.startswith("PRODID:") for x in lines)
    assert lines.count("BEGIN:VEVENT") == 1 and lines.count("BEGIN:VALARM") == 4
    assert "DTSTART;VALUE=DATE:20270930" in lines and "DTEND;VALUE=DATE:20271001" in lines
    assert "UID:havora-dms-7-kuendigen-bis-20270930@dms.muster.de" in lines
    assert "DTSTAMP:20261001T123000Z" in lines
    summary = next(x for x in lines if x.startswith("SUMMARY:"))
    assert summary == "SUMMARY:Kündigen bis: Strom\\; Büro\\, Hauptsitz (Stadtwerke Musterstadt GmbH & Co. KG)"
    desc = next(x for x in lines if x.startswith("DESCRIPTION:"))
    assert "https://dms.muster.de/documents/7/details" in desc and "V-123\\\\4" in desc and "\\n" in desc
    assert "URL:https://dms.muster.de/documents/7/details" in lines
    # 9 Uhr am Tag x vor der Frist: 7 Tage = -(7*24-9) h; Tag 0 = +9 h
    assert "TRIGGER;RELATED=START:-PT159H" in lines and "TRIGGER;RELATED=START:PT9H" in lines
    # Jede Zeile außer BEGIN/END ist NAME[;PARAM]:WERT
    for x in lines:
        assert re.match(r"^[A-Z-]+(;[A-Z-]+=[^:;]+)*:", x), x
    # Ohne Laufzeitende-Option kein zweiter Termin, mit: ohne Erinnerung
    both = props(hcal.calendar([CONTRACT], "h", "https://h", NOW, [7], term_end=True))
    assert both.count("BEGIN:VEVENT") == 2 and both.count("BEGIN:VALARM") == 1
    assert "UID:havora-dms-7-laufzeitende-20271231@h" in both


def test_uid_stable_and_dtstamp_fallback():
    a = hcal.calendar([CONTRACT], "h", "https://h", NOW, [7])
    b = hcal.calendar([CONTRACT], "h", "https://h", NOW + datetime.timedelta(hours=5), [7])
    assert a == b       # gleiche Daten, gleicher Feed (keine unnötigen Änderungen)
    c = dict(CONTRACT, modified=None)
    assert "DTSTAMP:20261111T080000Z" in props(hcal.calendar([c], "h", "https://h", NOW))
    moved = dict(CONTRACT, cancel_by=D(2028, 9, 30))
    assert "UID:havora-dms-7-kuendigen-bis-20280930@h" in props(hcal.calendar([moved], "h", "https://h", NOW))


def test_tokens():
    t = hcal.new_token()
    assert hcal.token_ok(t) and len(t) == 43 and t != hcal.new_token()
    assert not hcal.token_ok("../etc/passwd") and not hcal.token_ok("")
    assert len(hcal.token_id(t)) == 8 and hcal.token_id(t) not in t


def test_job_compiles():
    job = (MODULE / "lib/calendar_job.py").read_text()
    compile(job, "calendar_job.py", "exec")
    assert "get_objects_for_user_owner_aware" in job and "root_document__isnull=True" in job
    assert "permitted_document_ids" in job  # Paperless ab 3.x
    assert "is_active" in job and "STATUS_INACTIVE" in job


# --- bin/calendar -----------------------------------------------------------
FAKE_EXEC = """#!/bin/sh
echo "exec $*" >>"$LOG"
cat >"$SPEC"
cat "$RESULT"
"""


@pytest.fixture
def cal(tmp_path):
    fake = tmp_path / "exec"
    fake.write_text(FAKE_EXEC)
    fake.chmod(0o755)
    env = dict(os.environ, HAVORA_DMS_EXEC=str(fake), HAVORA_DMS_STATE=str(tmp_path / "state"),
               HAVORA_DMS_CALENDAR_DIR=str(tmp_path / "feeds"), HAVORA_DMS_NOW="2026-11-11T08:00:00+00:00",
               LOG=str(tmp_path / "log"), SPEC=str(tmp_path / "spec.json"), RESULT=str(tmp_path / "result.json"))
    conf = tmp_path / "sync.json"
    conf.write_text(json.dumps({"url": "https://dms.muster.de",
                                "contracts": {"enabled": True, "reminder_days": [30, 7], "ics": True}}))
    contract = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in CONTRACT.items()}
    (tmp_path / "result.json").write_text(json.dumps({
        "contracts": {"7": contract, "8": dict(contract, id=8, title="Miete")},
        "visible": {"anna": [7, 8], "bernd": [8]}, "inactive": ["carl"], "unknown": ["dora"]}))
    return env, conf, tmp_path


def url_of(done):
    return next(x for x in done.stdout.splitlines() if x.startswith("https://"))


def run(cal, *args):
    env, conf, _ = cal
    return subprocess.run([sys.executable, str(MODULE / "bin/calendar"), "--config", str(conf), *args],
                          capture_output=True, text=True, env=env)


def test_issue_run_revoke(cal):
    _, _, tmp = cal
    urls = {}
    for user in ("anna", "bernd", "carl", "dora"):
        done = run(cal, "issue", user)
        assert done.returncode == 0, done.stderr
        urls[user] = url_of(done)
        assert re.match(r"^https://dms\.muster\.de/havora-calendar/[A-Za-z0-9_-]{43}\.ics$", urls[user])
    tokens = json.loads((tmp / "state/calendar-tokens.json").read_text())
    assert oct((tmp / "state/calendar-tokens.json").stat().st_mode & 0o777) == "0o600"
    assert json.loads((tmp / "spec.json").read_text())["users"] == ["anna", "bernd", "carl", "dora"]
    feed = {u: tmp / "feeds" / f"{tokens[u]['token']}.ics" for u in tokens}
    assert feed["anna"].read_text().count("BEGIN:VEVENT") == 2
    assert feed["bernd"].read_text().count("BEGIN:VEVENT") == 1 and "Miete" in feed["bernd"].read_text()
    assert not feed["carl"].exists() and not feed["dora"].exists()
    assert oct(feed["anna"].stat().st_mode & 0o777) == "0o640"
    assert oct((tmp / "feeds").stat().st_mode & 0o777) == "0o710"
    # Gleiche Adresse bei erneutem issue, neue mit --new (alte Datei weg)
    assert url_of(run(cal, "issue", "anna")) == urls["anna"]
    assert url_of(run(cal, "issue", "anna", "--new")) != urls["anna"]
    assert not feed["anna"].exists()
    # Kein Token im Lauf des Timers und in list
    done = run(cal, "run")
    assert done.returncode == 0 and "Feed(s)" in done.stdout
    listed = run(cal, "list").stdout
    tokens = json.loads((tmp / "state/calendar-tokens.json").read_text())
    for entry in tokens.values():
        assert entry["token"] not in done.stdout + done.stderr + listed
    assert "anna" in listed and "Feed vorhanden" in listed
    # Sperren: Datei sofort weg
    bernd = tmp / "feeds" / f"{tokens['bernd']['token']}.ics"
    assert bernd.exists()
    assert run(cal, "revoke", "bernd").returncode == 0 and not bernd.exists()
    assert "bernd" not in json.loads((tmp / "state/calendar-tokens.json").read_text())
    assert run(cal, "revoke", "bernd").returncode == 1
    state = json.loads((tmp / "state/calendar.json").read_text())
    assert state["ok"] and state["feeds"] == 2 and state["inactive"] == ["carl"] and state["unknown"] == ["dora"]


def test_locked_and_failure(cal):
    env, conf, tmp = cal
    run(cal, "issue", "anna")
    token = json.loads((tmp / "state/calendar-tokens.json").read_text())["anna"]["token"]
    path = tmp / "feeds" / f"{token}.ics"
    assert path.exists()
    # Paperless kaputt: Feeds bleiben, Zustand Fehler
    (tmp / "result.json").write_text("")
    assert run(cal, "run").returncode == 1 and path.exists()
    assert json.loads((tmp / "state/calendar.json").read_text())["ok"] is False
    # Gesperrtes AD-Konto (locked.json des Abgleichs): sofort weg, auch ohne Paperless
    (tmp / "state/locked.json").write_text(json.dumps([{"user": "anna", "ad": "anna"}]))
    run(cal, "run")
    assert not path.exists()
    # Fremde Dateien im Verzeichnis (kein gültiges Token) bleiben unberührt, Tokens ohne Nutzer verschwinden
    (tmp / "feeds/README").write_text("x")
    stray = tmp / "feeds" / f"{hcal.new_token()}.ics"
    stray.write_text("x")
    (tmp / "state/locked.json").write_text("[]")
    (tmp / "result.json").write_text(json.dumps({"contracts": {}, "visible": {"anna": []}, "inactive": [],
                                                 "unknown": []}))
    assert run(cal, "run").returncode == 0
    assert path.exists() and not stray.exists() and (tmp / "feeds/README").exists()
    assert "BEGIN:VEVENT" not in path.read_text()


def test_disabled(cal):
    env, conf, tmp = cal
    run(cal, "issue", "anna")
    data = json.loads(conf.read_text())
    data["contracts"]["ics"] = False
    conf.write_text(json.dumps(data))
    done = run(cal, "run")
    assert done.returncode == 0 and "abgeschaltet" in done.stdout
    assert not list((tmp / "feeds").glob("*.ics"))
    assert json.loads((tmp / "state/calendar.json").read_text())["enabled"] is False


# --- bin/status -------------------------------------------------------------
def status_line(tmp_path, contracts, calendar, now):
    (tmp_path / "consume").mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state/contracts.json").write_text(json.dumps(contracts))
    (tmp_path / "state/calendar.json").write_text(json.dumps(calendar))
    env = dict(os.environ, HAVORA_HOME=str(tmp_path), HAVORA_DMS_SOCKET=str(tmp_path / "kein.sock"),
               HAVORA_DMS_UNIT_STATE="active", HAVORA_DMS_SYNC_CONFIG=str(tmp_path / "keine.json"),
               HAVORA_DMS_STATE=str(tmp_path / "state"), HAVORA_DMS_NOW=str(now))
    out = subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True, env=env, check=True).stdout
    return out.splitlines()[2]


def test_status_calendar(tmp_path):
    stamp = "2026-11-11T05:40:00+00:00"
    t = datetime.datetime.fromisoformat(stamp).timestamp()
    contracts = {"time": stamp, "ok": True, "enabled": True, "contracts": 3, "upcoming": 1, "reminders": [],
                 "mail_errors": [], "problems": []}
    ok = {"time": stamp, "ok": True, "enabled": True, "feeds": 2}
    line = status_line(tmp_path, contracts, ok, t + 60)
    assert line.startswith('0 "Dokumentenarchiv Verträge" contracts=3|upcoming=1|feeds=2 ') and "Kalender-Feeds: 2" in line
    assert status_line(tmp_path, contracts, ok, t + 2 * 3600).startswith("1 ")
    bad = {"time": stamp, "ok": False, "enabled": True, "error": "Container aus"}
    line = status_line(tmp_path, contracts, bad, t + 60)
    assert line.startswith("1 ") and "Kalender-Feed: Lauf gescheitert: Container aus" in line
    assert "Kalender" not in status_line(tmp_path, contracts, {"time": stamp, "ok": True, "enabled": False}, t)


# --- Einrichtung ------------------------------------------------------------
def test_units_and_proxy():
    import configparser
    svc = configparser.ConfigParser(strict=False, interpolation=None)
    svc.optionxform = str
    svc.read_string((ROOT / "debian/havora-dms.havora-dms-calendar.service").read_text())
    assert svc["Service"]["ExecStart"] == "/usr/share/havora/modules/dms/bin/calendar run"
    assert svc["Unit"]["ConditionPathIsMountPoint"] == "/srv/hv/dms"
    timer = (ROOT / "debian/havora-dms.havora-dms-calendar.timer").read_text()
    assert "OnUnitActiveSec=15min" in timer
    assert "havora-dms-calendar" in (ROOT / "debian/rules").read_text()
    assert "havora-dms-calendar.timer" in (MODULE / "module.yaml").read_text()
    assert "d /run/havora-proxy/dms-calendar 0710 root hv-proxy -" in (ROOT / "share/tmpfiles/havora-dms.conf").read_text()
    caddy = (MODULE / "templates/proxy.caddy.j2").read_text()
    block = caddy[caddy.index("@dms_calendar path"):caddy.index("@dms_admin path")]
    # Sichtbarkeit wie dms.web (Site-Import), kein eigenes only-internal
    assert "import havora-only-internal" not in block and "log_skip" in block
    assert "path: /havora-calendar" not in (MODULE / "module.yaml").read_text()
    assert "root * /run/havora-proxy/dms-calendar" in block and "file_server" in block and "browse" not in block
    schema = json.loads((MODULE / "schema.json").read_text())
    props_ = schema["properties"]["dms"]["properties"]["contracts"]["properties"]
    assert props_["ics"]["default"] is True and props_["ics_term_end"]["default"] is False


# --- Kalender-Adresse in Erinnerungsmails (havora contracts) ----------------
def test_plan_mails():
    import havora_contracts as hc
    tokens = {"anna": "A" * 43}
    counter = iter(["B" * 43, "C" * 43])
    mails = hc.plan_mails([("bernd", "Bernd@muster.de"), ("anna", "anna@muster.de"), ("bernd", "bernd@muster.de"),
                           ("leer", "")],
                          ["buchhaltung@muster.de", "ANNA@muster.de"], tokens,
                          "https://dms.muster.de/havora-calendar/", lambda: next(counter))
    assert mails == [
        {"to": ["anna@muster.de"], "user": "anna", "calendar": f"https://dms.muster.de/havora-calendar/{'A' * 43}.ics"},
        {"to": ["bernd@muster.de"], "user": "bernd", "calendar": f"https://dms.muster.de/havora-calendar/{'B' * 43}.ics"},
        {"to": ["buchhaltung@muster.de"], "user": None, "calendar": None}]
    assert tokens == {"anna": "A" * 43, "bernd": "B" * 43}
    # Feed aus: keine Adresse, kein Token
    off = hc.plan_mails([("carl", "c@x.de")], [], {}, "", lambda: 1 / 0)
    assert off == [{"to": ["c@x.de"], "user": "carl", "calendar": None}]
    job = (MODULE / "lib/contracts_job.py").read_text()
    assert "plan_mails" in job and 'to=mail["to"]' in job and "mail[\"calendar\"]" in job


def test_contracts_passes_and_stores_tokens(tmp_path):
    fake = tmp_path / "exec"
    fake.write_text(FAKE_EXEC)
    fake.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    (state / "calendar-tokens.json").write_text(json.dumps({"anna": {"token": "A" * 43, "created": "x"}}))
    new = hcal.new_token()
    (tmp_path / "result.json").write_text(json.dumps({
        "contracts": 1, "updated": [], "rolled": [], "open_ended": [], "problems": [], "reminders": [],
        "mail_errors": [], "sent": [], "upcoming": 0, "tokens": {"bernd": new, "anna": "Z" * 43}}))
    conf = tmp_path / "sync.json"
    conf.write_text(json.dumps({"url": "https://dms.muster.de", "admin_group": "a",
                                "contracts": {"enabled": True, "reminder_days": [7], "ics": True}}))
    env = dict(os.environ, HAVORA_DMS_EXEC=str(fake), HAVORA_DMS_STATE=str(state), LOG=str(tmp_path / "log"),
               SPEC=str(tmp_path / "spec.json"), RESULT=str(tmp_path / "result.json"))
    done = subprocess.run([sys.executable, str(MODULE / "bin/contracts"), "--config", str(conf)],
                          capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    spec = json.loads((tmp_path / "spec.json").read_text())
    assert spec["calendar"] == {"base": "https://dms.muster.de/havora-calendar/", "tokens": {"anna": "A" * 43}}
    tokens = json.loads((state / "calendar-tokens.json").read_text())
    assert tokens["anna"]["token"] == "A" * 43 and tokens["bernd"]["token"] == new
    assert oct((state / "calendar-tokens.json").stat().st_mode & 0o777) == "0o600"
    assert new not in done.stdout + done.stderr + (state / "contracts.json").read_text()
    # ics aus: keine Kalender-Angaben an den Lauf
    data = json.loads(conf.read_text())
    data["contracts"]["ics"] = False
    conf.write_text(json.dumps(data))
    subprocess.run([sys.executable, str(MODULE / "bin/contracts"), "--config", str(conf)], env=env, check=True,
                   capture_output=True)
    assert "calendar" not in json.loads((tmp_path / "spec.json").read_text())


def test_sent_per_recipient():
    import havora_contracts as hc
    mails = [{"to": ["anna@x.de"], "user": "anna", "calendar": None},
             {"to": ["bernd@x.de"], "user": "bernd", "calendar": None},
             {"to": ["a@x.de", "b@x.de"], "user": None, "calendar": None}]
    keys = ["7:2026-12-31:30", "7:2026-12-31:60"]
    assert hc.recipient_id(mails[2]) == "@a@x.de,b@x.de"
    assert hc.pending_mails(mails, keys, set()) == mails
    # anna bekam beide Stufen, bernd nur eine: anna fällt weg
    sent = {f"{k}:anna" for k in keys} | {"7:2026-12-31:60:bernd"}
    assert hc.pending_mails(mails, keys, sent) == mails[1:]
    sent |= {"7:2026-12-31:30:bernd", "7:2026-12-31:30:@a@x.de,b@x.de", "7:2026-12-31:60:@a@x.de,b@x.de"}
    assert hc.pending_mails(mails, keys, sent) == []
    # Aufräumen kennt die längeren Schlüssel
    assert hc.prune_sent({"7:2026-12-31:30:anna", "7:2020-01-01:7:anna"}, D(2026, 11, 11)) == ["7:2026-12-31:30:anna"]
    job = (MODULE / "lib/contracts_job.py").read_text()
    assert "hc.pending_mails(mails, keys, sent)" in job and "recipient_id(mail)" in job


def test_warranty_event():
    doc = {"id": 9, "title": "Kaufbeleg Laptop", "correspondent": "Händler", "cancel_by": None,
           "warranty": D(2028, 3, 1), "modified": None}
    lines = props(hcal.calendar([doc, CONTRACT], "h", "https://h", NOW, [30], term_end=True))
    assert lines.count("BEGIN:VEVENT") == 3      # Kündigen bis, Laufzeitende (Vertrag), Gewährleistung
    assert "UID:havora-dms-9-gewaehrleistung-20280301@h" in lines
    assert "SUMMARY:Gewährleistung endet: Kaufbeleg Laptop (Händler)" in lines
    i = lines.index("UID:havora-dms-9-gewaehrleistung-20280301@h")
    assert "BEGIN:VALARM" in lines[i:lines.index("END:VEVENT", i)]
    assert hcal.contract_from_json({"id": 9, "title": "x", "warranty": "2028-03-01"})["warranty"] == D(2028, 3, 1)
    job = (MODULE / "lib/calendar_job.py").read_text()
    assert "Gewährleistung/Garantie bis" in job and "document__deleted_at__isnull=True" in job


def test_job_recipients_and_warranty():
    job = (MODULE / "lib/contracts_job.py").read_text()
    # Eigentümer und Gruppen mit Bearbeitungsrecht; globale Empfänger nur als Rückfall
    assert "get_groups_with_perms(doc, attach_perms=True)" in job and '"change_document" in perms' in job
    rec = job[job.index("def recipients("):job.index("def reminder(")]
    assert rec.index("if doc.owner is not None or groups:") < rec.index("spec.get(\"notify_addresses\")")
    assert 'f"w{doc.id}"' in job and "run_warranty(spec, out, sent, tokens, today)" in job
    setup = (MODULE / "lib/paperless_setup.py").read_text()
    assert '("Gewährleistung/Garantie bis", DATE, None)' in setup
