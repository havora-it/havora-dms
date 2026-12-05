"""Fristen der Verträge (havora contracts): Rechenregeln, bin/contracts, Status, Einrichtung."""
import ast
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
sys.path.insert(0, str(MODULE / "lib"))
import havora_contracts as hc  # noqa: E402

D = datetime.date


def notice(label):
    n = hc.parse_notice(label)
    assert n is not None, label
    return n


# --- Optionen ---------------------------------------------------------------
def test_parse_options():
    assert hc.parse_notice("3 Monate") == hc.Notice(3, "months", None)
    assert hc.parse_notice("1 Monat zum Monatsende") == hc.Notice(1, "months", "month")
    assert hc.parse_notice("3 Monate zum Quartalsende") == hc.Notice(3, "months", "quarter")
    assert hc.parse_notice("4 Wochen") == hc.Notice(4, "weeks", None)
    assert hc.parse_notice("bis Jahresende") is None and hc.parse_notice("") is None
    assert hc.parse_renewal("keine") == 0 and hc.parse_renewal("um 12 Monate") == 12
    assert hc.parse_renewal("um 1 Monat") == 1 and hc.parse_renewal("unbefristet") == "indefinite"
    assert hc.parse_renewal("jährlich") is None


def test_options_match_setup():
    """Jede Option der Einrichtung ist auswertbar, IDs passen in value_select (16 Zeichen)."""
    # CONTRACT_FIELDS nennt Typen aus Django: Liste aus dem Quelltext lesen
    text =(MODULE / "lib/paperless_setup.py").read_text()
    block = text.split("CONTRACT_FIELDS = [", 1)[1].split("\n]\n", 1)[0]
    pairs = ast.literal_eval("[" + block.replace("STRING", "None").replace("DATE", "None")
                             .replace("SELECT", "None") + "]")
    by_name = {name: opts for name, _kind, opts in pairs}
    assert list(by_name) == ["Vertragsnummer", "Vertragsbeginn", "Laufzeitende", "Kündigungsfrist",
                             "Verlängerung", "Kündigen bis", "Vertragsstatus", "Gewährleistung/Garantie bis"]
    # Texte wie in havora-sign (Schnittstelle der Brücke)
    assert [label for label, _ in by_name["Kündigungsfrist"]] == [
        "1 Monat", "1 Monat zum Monatsende", "3 Monate", "3 Monate zum Monatsende", "3 Monate zum Quartalsende",
        "6 Monate", "6 Monate zum Monatsende", "12 Monate"]
    assert [label for label, _ in by_name["Verlängerung"]] == [
        "keine", "um 1 Monat", "um 12 Monate", "um 24 Monate", "unbefristet"]
    assert [label for label, _ in by_name["Vertragsstatus"]] == ["Entwurf", "Freigabe", "aktiv", "gekündigt",
                                                                 "beendet"]
    for name in ("Kündigungsfrist", "Verlängerung", "Vertragsstatus"):
        ids = [i for _, i in by_name[name]]
        assert len(set(ids)) == len(ids) and all(len(i) <= 16 for i in ids), name
    assert all(hc.parse_notice(label) for label, _ in by_name["Kündigungsfrist"])
    assert all(hc.parse_renewal(label) is not None for label, _ in by_name["Verlängerung"])
    assert set(hc.STATUS_INACTIVE) < {label for label, _ in by_name["Vertragsstatus"]}
    assert "Verträge, Kündigen bis < 90 Tage" in text
    assert '[deadline, "range", ["today", "in 90 days"]]' in text
    # Signaturfelder bleiben bei havora-sign
    for name in ("Signaturstatus", "Unterzeichnet am", "Unterzeichner", "Signatur-Vorgang", "Vorlage/Fassung",
                 "Prüfprotokoll"):
        assert f'"{name}"' not in text


# --- Monatsrechnung ---------------------------------------------------------
@pytest.mark.parametrize("start, months, expected", [
    (D(2026, 1, 15), 1, D(2026, 2, 15)),
    (D(2026, 1, 31), 1, D(2026, 2, 28)),           # fehlender Tag → Monatsletzter
    (D(2026, 1, 30), 1, D(2026, 2, 28)),
    (D(2026, 2, 28), 12, D(2027, 2, 28)),
    (D(2027, 2, 28), 12, D(2028, 2, 29)),           # Monatsletzter bleibt Monatsletzter (Schaltjahr)
    (D(2028, 2, 29), 12, D(2029, 2, 28)),
    (D(2026, 4, 30), 2, D(2026, 6, 30)),
    (D(2026, 3, 31), -1, D(2026, 2, 28)),
    (D(2026, 1, 15), -3, D(2025, 10, 15)),
    (D(2026, 12, 31), 1, D(2027, 1, 31)),
])
def test_add_months(start, months, expected):
    assert hc.add_months(start, months) == expected


def test_quarter_and_month_end():
    assert hc.quarter_end_on_or_before(D(2026, 12, 31)) == D(2026, 12, 31)
    assert hc.quarter_end_on_or_before(D(2026, 12, 30)) == D(2026, 9, 30)
    assert hc.quarter_end_on_or_before(D(2026, 2, 10)) == D(2025, 12, 31)
    assert hc.quarter_end_on_or_before(D(2026, 6, 30)) == D(2026, 6, 30)
    assert hc.quarter_end_on_or_before(D(2026, 7, 1)) == D(2026, 6, 30)
    assert hc.month_end_on_or_before(D(2026, 6, 15)) == D(2026, 5, 31)
    assert hc.month_end_on_or_before(D(2028, 2, 29)) == D(2028, 2, 29)


# --- Kündigen bis -----------------------------------------------------------
@pytest.mark.parametrize("end, label, expected", [
    (D(2026, 12, 31), "3 Monate", D(2026, 9, 30)),                   # 3 Monate zum 31.12. → 30.09.
    (D(2026, 6, 30), "3 Monate", D(2026, 3, 31)),                    # Monatsletzter → Monatsletzter
    (D(2026, 6, 15), "3 Monate", D(2026, 3, 15)),
    (D(2026, 5, 30), "3 Monate", D(2026, 2, 28)),                    # 30.02. gibt es nicht
    (D(2028, 5, 30), "3 Monate", D(2028, 2, 29)),                    # Schaltjahr
    (D(2028, 5, 31), "3 Monate", D(2028, 2, 29)),
    (D(2027, 3, 31), "1 Monat", D(2027, 2, 28)),
    (D(2026, 6, 15), "3 Monate zum Monatsende", D(2026, 2, 28)),     # wirkt zum 31.05.
    (D(2026, 6, 30), "1 Monat zum Monatsende", D(2026, 5, 31)),
    (D(2026, 12, 31), "3 Monate zum Quartalsende", D(2026, 9, 30)),
    (D(2026, 11, 15), "3 Monate zum Quartalsende", D(2026, 6, 30)),  # wirkt zum 30.09.
    (D(2027, 1, 31), "3 Monate zum Quartalsende", D(2026, 9, 30)),   # wirkt zum 31.12.2026
    (D(2028, 5, 31), "3 Monate zum Quartalsende", D(2027, 12, 31)),  # wirkt zum 31.03.2028
    (D(2026, 12, 31), "12 Monate", D(2025, 12, 31)),
    (D(2026, 12, 31), "6 Monate zum Monatsende", D(2026, 6, 30)),
    (D(2026, 12, 31), "4 Wochen", D(2026, 12, 3)),
])
def test_cancel_by(end, label, expected):
    assert hc.cancel_by(end, notice(label)) == expected


# --- Fortschreiben ----------------------------------------------------------
def test_roll_forward_several_periods():
    end, prev = hc.roll_forward(D(2023, 12, 31), 12, D(2026, 11, 11))
    assert end == D(2026, 12, 31) and prev == [D(2023, 12, 31), D(2024, 12, 31), D(2025, 12, 31)]
    # Laufzeitende heute: läuft noch, nichts fortschreiben
    assert hc.roll_forward(D(2026, 11, 11), 12, D(2026, 11, 11)) == (D(2026, 11, 11), [])
    # Schaltjahr: Monatsletzter Februar bleibt Monatsletzter
    end, prev = hc.roll_forward(D(2027, 2, 28), 12, D(2028, 3, 1))
    assert end == D(2029, 2, 28) and prev == [D(2027, 2, 28), D(2028, 2, 29)]
    # monatlich
    end, prev = hc.roll_forward(D(2026, 8, 31), 1, D(2026, 11, 11))
    assert end == D(2026, 11, 30) and len(prev) == 3
    assert hc.roll_forward(D(2020, 1, 1), 0, D(2026, 1, 1)) == (D(2020, 1, 1), [])
    # Schutz vor Endlosschleifen
    end, prev = hc.roll_forward(D(1, 1, 31), 1, D(9000, 1, 1))
    assert len(prev) == hc.MAX_ROLLS


def contract(**kw):
    base = {"status": "aktiv", "end": D(2026, 12, 31), "notice": "3 Monate", "renewal": "um 12 Monate",
            "cancel_by": None}
    base.update(kw)
    return base


def test_plan():
    today = D(2026, 11, 11)
    p = hc.plan(contract(), today)
    assert p["cancel_by"] == D(2026, 9, 30) and p["set_cancel_by"] and not p["previous_ends"]
    # abgelaufen, Verlängerung um 12 Monate: fortschreiben, neue Frist
    p = hc.plan(contract(end=D(2025, 12, 31)), today)
    assert p["end"] == D(2026, 12, 31) and p["previous_ends"] == [D(2025, 12, 31)]
    assert p["cancel_by"] == D(2026, 9, 30)
    # keine Verlängerung: Ende bleibt, Frist bleibt die alte
    p = hc.plan(contract(end=D(2025, 12, 31), renewal="keine"), today)
    assert p["end"] == D(2025, 12, 31) and not p["previous_ends"] and p["cancel_by"] == D(2025, 9, 30)
    # gekündigt / Entwurf: nicht fortschreiben
    for status in ("gekündigt", "Entwurf"):
        assert not hc.plan(contract(end=D(2025, 12, 31), status=status), today)["previous_ends"]
    # Status leer zählt als aktiv
    assert hc.plan(contract(end=D(2025, 12, 31), status=None), today)["previous_ends"]
    # beendet: nichts anfassen
    p = hc.plan(contract(status="beendet", cancel_by=D(2020, 1, 1)), today)
    assert not p["set_cancel_by"] and p["cancel_by"] == D(2020, 1, 1)
    # ohne Frist: „Kündigen bis“ bleibt, wie es ist (von Hand eingetragen)
    p = hc.plan(contract(notice=None, cancel_by=D(2026, 10, 1)), today)
    assert not p["set_cancel_by"] and p["cancel_by"] == D(2026, 10, 1)
    # ohne Laufzeitende: nichts
    assert not hc.plan(contract(end=None), today)["set_cancel_by"]
    # unbekannte Option: gemeldet, Frist nicht gesetzt
    p = hc.plan(contract(notice="bis Jahresende"), today)
    assert p["problem"] and not p["set_cancel_by"]


def test_plan_open_ended():
    today = D(2026, 11, 11)
    # vor dem Laufzeitende: normale Frist
    p = hc.plan(contract(renewal="unbefristet"), today)
    assert p["cancel_by"] == D(2026, 9, 30) and not p["open_ended"]
    # danach: unbestimmte Zeit, Frist leeren, Laufzeitende bleibt
    p = hc.plan(contract(end=D(2026, 6, 30), renewal="unbefristet", cancel_by=D(2026, 3, 31)), today)
    assert p["open_ended"] and p["set_cancel_by"] and p["cancel_by"] is None and p["end"] == D(2026, 6, 30)


# --- Erinnerungen -----------------------------------------------------------
def test_due_reminder():
    deadline = D(2026, 12, 31)
    days = [60, 30, 7]
    assert hc.due_reminder(1, deadline, D(2026, 10, 31), days, set()) is None       # 61 Tage
    left, keys = hc.due_reminder(1, deadline, D(2026, 11, 1), days, set())
    assert left == 60 and keys == ["1:2026-12-31:60"]
    sent = set(keys)
    assert hc.due_reminder(1, deadline, D(2026, 11, 2), days, sent) is None
    left, keys = hc.due_reminder(1, deadline, D(2026, 12, 1), days, sent)
    assert left == 30 and keys == ["1:2026-12-31:30", "1:2026-12-31:60"]
    # erster Lauf 5 Tage vorher: eine Mail für alle Stufen
    left, keys = hc.due_reminder(2, deadline, D(2026, 12, 26), days, set())
    assert left == 5 and len(keys) == 3
    # am Tag selbst noch, danach nicht mehr
    assert hc.due_reminder(3, deadline, deadline, [0], set())[0] == 0
    assert hc.due_reminder(3, deadline, D(2027, 1, 1), days, set()) is None
    # neue Frist (fortgeschrieben): neue Erinnerungen
    assert hc.due_reminder(1, D(2027, 12, 31), D(2027, 11, 1), days, sent | {"1:2026-12-31:7"})
    assert hc.due_reminder(1, deadline, D(2026, 12, 1), [], set()) is None


def test_prune_sent():
    sent = {"1:2026-12-31:60", "2:2026-01-01:7", "kaputt", "3:xx:7"}
    assert hc.prune_sent(sent, D(2026, 11, 11)) == ["1:2026-12-31:60"]


def test_notes():
    text = hc.roll_note([D(2024, 12, 31), D(2025, 12, 31)], D(2026, 12, 31), "um 12 Monate")
    assert "31.12.2024 → 31.12.2025 → 31.12.2026" in text and "Bisheriges Laufzeitende: 31.12.2024" in text


def test_job_scripts_compile():
    for name in ("contracts_job.py", "paperless_setup.py", "havora_contracts.py"):
        compile((MODULE / "lib" / name).read_text(), name, "exec")
    job = (MODULE / "lib/contracts_job.py").read_text()
    assert "keine Rechtsberatung" in job and "root_document__isnull=True" in job


# --- bin/contracts ----------------------------------------------------------
FAKE_EXEC = """#!/bin/sh
echo "exec $*" >>"$LOG"
cat >"$SPEC"
echo "12 objects imported automatically"
cat "$RESULT"
"""


@pytest.fixture
def job(tmp_path):
    fake = tmp_path / "exec"
    fake.write_text(FAKE_EXEC)
    fake.chmod(0o755)
    env = dict(os.environ, HAVORA_DMS_EXEC=str(fake), HAVORA_DMS_STATE=str(tmp_path / "state"),
               LOG=str(tmp_path / "log"), SPEC=str(tmp_path / "spec.json"), RESULT=str(tmp_path / "result.json"))
    conf = tmp_path / "sync.json"
    conf.write_text(json.dumps({"admin_group": "havora-dms-admins", "url": "https://dms.muster.de",
                                "contracts": {"enabled": True, "reminder_days": [60, 30, 7], "notify_owner": True,
                                              "notify_groups": ["buchhaltung"], "notify_addresses": []}}))
    return env, conf, tmp_path


def run_job(job, *extra):
    env, conf, _ = job
    return subprocess.run([sys.executable, str(MODULE / "bin/contracts"), "--config", str(conf), *extra],
                          capture_output=True, text=True, env=env)


def test_contracts_run(job):
    env, conf, tmp = job
    result = {"contracts": 2, "updated": [{"document": 4, "cancel_by": "2026-09-30"}], "rolled": [],
              "open_ended": [], "problems": [], "reminders": [{"document": 4, "deadline": "2026-12-31", "days": 50}],
              "mail_errors": [], "upcoming": 1, "sent": ["4:2026-12-31:60"]}
    (tmp / "result.json").write_text(json.dumps(result))
    (tmp / "state").mkdir()
    (tmp / "state/contracts-sent.json").write_text(json.dumps(["9:2020-01-01:7", "5:2026-11-30:30"]))
    done = run_job(job, "--today", "2026-11-11")
    assert done.returncode == 0, done.stderr
    assert "Erinnerungen: 1" in done.stdout
    spec = json.loads((tmp / "spec.json").read_text())
    assert spec["today"] == "2026-11-11" and spec["reminder_days"] == [60, 30, 7]
    assert spec["notify_groups"] == ["buchhaltung"] and spec["fallback_group"] == "havora-dms-admins"
    assert spec["url"] == "https://dms.muster.de" and "5:2026-11-30:30" in spec["sent"]
    assert "manage.py shell" in (tmp / "log").read_text() and "/havora/contracts_job.py" in (tmp / "log").read_text()
    # alte Frist verworfen, neue gemerkt
    assert json.loads((tmp / "state/contracts-sent.json").read_text()) == ["4:2026-12-31:60", "5:2026-11-30:30"]
    state = json.loads((tmp / "state/contracts.json").read_text())
    assert state["ok"] and state["enabled"] and state["contracts"] == 2 and "sent" not in state


def test_contracts_disabled_and_failure(job):
    env, conf, tmp = job
    data = json.loads(conf.read_text())
    data["contracts"]["enabled"] = False
    conf.write_text(json.dumps(data))
    done = run_job(job)
    assert done.returncode == 0 and not (tmp / "log").exists()
    assert json.loads((tmp / "state/contracts.json").read_text())["enabled"] is False
    data["contracts"]["enabled"] = True
    conf.write_text(json.dumps(data))
    (tmp / "result.json").write_text("Traceback: kaputt\n")
    done = run_job(job)
    assert done.returncode == 1
    state = json.loads((tmp / "state/contracts.json").read_text())
    assert not state["ok"] and "unerwartete Ausgabe" in state["error"]
    (tmp / "result.json").write_text(json.dumps({"error": "Vertragsablage fehlt (Dokumenttyp/Felder: Vertrag)"}))
    assert run_job(job).returncode == 1
    assert "Vertragsablage fehlt" in json.loads((tmp / "state/contracts.json").read_text())["error"]


# --- bin/status -------------------------------------------------------------
def status_line(tmp_path, state=None, now=None):
    (tmp_path / "consume").mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    if state is not None:
        (tmp_path / "state/contracts.json").write_text(json.dumps(state))
    env = dict(os.environ, HAVORA_HOME=str(tmp_path), HAVORA_DMS_SOCKET=str(tmp_path / "kein.sock"),
               HAVORA_DMS_UNIT_STATE="active", HAVORA_DMS_SYNC_CONFIG=str(tmp_path / "keine.json"),
               HAVORA_DMS_STATE=str(tmp_path / "state"))
    if now:
        env["HAVORA_DMS_NOW"] = str(now)
    out = subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True, env=env, check=True).stdout
    return out.splitlines()[2]


def test_status_contracts(tmp_path):
    assert status_line(tmp_path).startswith('0 "Dokumentenarchiv Verträge" - noch kein Lauf')
    stamp = "2026-11-11T05:40:00+00:00"
    t = datetime.datetime.fromisoformat(stamp).timestamp()
    ok = {"time": stamp, "ok": True, "enabled": True, "contracts": 3, "upcoming": 1, "reminders": [{}],
          "mail_errors": [], "problems": []}
    line = status_line(tmp_path, ok, now=t + 3600)
    assert line.startswith('0 "Dokumentenarchiv Verträge" contracts=3|upcoming=1 ') and "Erinnerungen heute: 1" in line
    assert status_line(tmp_path, ok, now=t + 27 * 3600).startswith('1 "Dokumentenarchiv Verträge"')
    bad = dict(ok, mail_errors=[{"document": 4, "error": "kein Empfänger mit Mailadresse"}])
    line = status_line(tmp_path, bad, now=t + 60)
    assert line.startswith("1 ") and "kein Empfänger" in line
    off = dict(ok, mail_off=2)
    line = status_line(tmp_path, off, now=t + 60)
    assert line.startswith("0 ") and "Mail aus: 2 Erinnerung(en) nur im Kalender" in line
    line = status_line(tmp_path, {"time": stamp, "ok": False, "enabled": True, "error": "Container aus"}, now=t)
    assert line.startswith("1 ") and "Container aus" in line
    assert status_line(tmp_path, {"time": stamp, "ok": True, "enabled": False}, now=t).startswith("0 ")
    assert "abgeschaltet" in status_line(tmp_path, {"time": stamp, "ok": True, "enabled": False}, now=t)


def test_units():
    import configparser
    timer = configparser.ConfigParser(strict=False, interpolation=None)
    timer.optionxform = str
    timer.read_string((ROOT / "debian/havora-dms.havora-dms-contracts.timer").read_text())
    assert timer["Timer"]["OnCalendar"] == "*-*-* 06:30" and timer["Timer"]["Persistent"] == "true"
    svc = configparser.ConfigParser(strict=False, interpolation=None)
    svc.optionxform = str
    svc.read_string((ROOT / "debian/havora-dms.havora-dms-contracts.service").read_text())
    assert svc["Service"]["ExecStart"] == "/usr/share/havora/modules/dms/bin/contracts"
    assert svc["Service"]["StateDirectory"] == "havora-dms" and svc["Unit"]["ConditionPathIsMountPoint"] == "/srv/hv/dms"
    assert "havora-dms-contracts" in (ROOT / "debian/rules").read_text()
