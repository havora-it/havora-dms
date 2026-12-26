"""Modul dms: Vertrag, Schema, Templates, Quadlets, Status und Abgleich.

Rendert wie havora-core (Jinja2, StrictUndefined, gleiche Globals und
Filter), aber ohne dessen Paket: Die CI darf das private freehold-core nicht
lesen. Gegen das echte havora-core rendert tests/render.py (lokal).
"""
import configparser
import copy
import ipaddress
import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
SMTP = {"host": "smtp.example.net", "encryption": "starttls", "username": "sso@muster.de",
        "password": "secret:smtp_password", "sender": "Kanzlei <sso@muster.de>"}


def defaults(schema, value=None):
    """Standardwerte des Abschnitts dms wie havora-core (apply_defaults, vereinfacht)."""
    value = {} if value is None else copy.deepcopy(value)
    for key, sub in schema.get("properties", {}).items():
        if key not in value and "default" in sub:
            value[key] = copy.deepcopy(sub["default"])
        if isinstance(value.get(key), dict) and "properties" in sub:
            value[key] = defaults(sub, value[key])
    return value


def config(dms=None, mail=True, crowdsec=True):
    c = {
        "customer": {"id": "muster", "name": "Muster & Söhne", "timezone": "Europe/Berlin"},
        "domain": {"primary": "muster.de", "hostnames": {}},
        "access": {"wireguard": {"address": "10.77.0.1/24"}, "internal_networks": ["192.168.10.0/24"]},
        "identity": {"realm": "ad.muster.de"},
        "smtp": SMTP,
        "dms": defaults(SCHEMA["properties"]["dms"], dms or {}),
    }
    if mail:
        c["mail"] = {}
    if crowdsec:
        c["crowdsec"] = {}
    return c


def smtp_helper(cfg):
    """Wie smtp() aus havora-core 0.13.2: mit havora-mail über Stalwart."""
    def smtp(name=None):
        primary = cfg["domain"]["primary"]
        if "mail" in cfg:
            return {"local": True, "host": f"mail.{primary}", "port": 4587, "encryption": "starttls",
                    "username": f"havora-smtp-dms@{primary}", "password": "geheim-smtp",
                    "sender": f"Dokumentenarchiv <noreply@{primary}>"}
        if not cfg.get("smtp"):
            return None  # Mail aus: weder havora-mail noch Smarthost
        return {"local": False, "host": SMTP["host"], "port": 587, "encryption": SMTP["encryption"],
                "username": SMTP["username"], "password": "geheim-relay", "sender": SMTP["sender"]}
    return smtp


# OU-Pfade wie havora-core directory.OUS (ab 0.165.0), relativ zur Domäne
OUS = {"legacy": {"service_accounts": "OU=Havora-System", "groups": "CN=Users"},
       "havora": {"service_accounts": "OU=Service Accounts,OU=System,OU=Havora", "groups": "OU=Groups,OU=Havora"}}


def render(name, quadlet=False, cfg=None, layout="legacy"):
    cfg = cfg or config()
    domain_dn = "DC=" + ",DC=".join(cfg["identity"]["realm"].lower().split("."))
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(MODULE / ("quadlet" if quadlet else "templates"))),
                             undefined=jinja2.StrictUndefined, keep_trailing_newline=True, autoescape=False)
    env.filters["network"] = lambda v: str(ipaddress.ip_interface(v).network)
    env.globals.update(
        config=cfg, module=META, home="/srv/hv/dms", secret=lambda n: f"geheim-{n}",
        hostname=lambda n: cfg["domain"]["hostnames"].get(n, f"{n}.{cfg['domain']['primary']}"),
        database=lambda name=None: {"name": "paperless", "user": "paperless", "password": "geheim-db_paperless",
                                    "host": "127.0.0.1", "port": 5432},
        valkey=lambda: {"user": "dms", "password": "geheim-valkey_dms", "prefix": "dms:", "host": "127.0.0.1",
                        "port": 6379, "patterns": ["/0.celery.pidbox"],
                        "url": "redis://dms:geheim-valkey_dms@127.0.0.1:6379/0"},
        smtp=smtp_helper(cfg),
        # Nachbau von directory_ou() (havora-core >= 0.165.0)
        directory_ou=lambda role, lay=None: f"{OUS[lay or layout][role]},{domain_dn}",
        # Nachbau von visibility() (havora-core >= 0.109.0): dms.web, Standard intern
        visibility=lambda label: {"dms": ((cfg.get("access") or {}).get("exposure") or {}).get("dms.web", "internal")}[label])
    return env.get_template(name).render()


def parse(text):
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str
    p.read_string(text)
    return p


def env_lines(text):
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


RULES = ("Notify=healthy", "HealthOnFailure=kill", "Restart=on-failure", "RestartSec=10s", "MemoryHigh=",
         "MemoryMax=", "HealthCmd=", "AutoUpdate=registry", "LogDriver=journald")


# --- Vertrag und Schema -----------------------------------------------------
def test_module_contract():
    assert META["name"] == "dms" and META["package"] == "havora-dms" and META["tier"] == "standard"
    assert META["user"] == "hv-dms" and META["requires"] == ["host", "identity", "proxy", "db", "valkey"]
    datasets = {d["name"]: d.get("properties", {}) for d in META["datasets"]}
    assert datasets == {"dms": {}, "dms/data": {}, "dms/media": {"recordsize": "1M"}, "dms/consume": {}}
    assert META["databases"] == ["paperless"] and META["valkey"] == {"patterns": ["/0.celery.pidbox"]}
    # Namen nur unter exposure (ADR 0042)
    assert "hostnames" not in META and "internal_hostnames" not in META
    assert [(e["id"], e["class"], e["hostnames"]) for e in META["exposure"]] == [("web", "optional", ["dms"])]
    # Geräte-Passwort (bin/sync: dms_mailbox.json) gehört dem Modul, purge räumt es weg
    assert META["runtime_secrets"] == ["dms_mailbox"]
    (client,) = META["oidc_clients"]
    assert client["id"] == "dms" and client["scopes"] == ["openid", "profile", "email", "groups"]
    assert client["redirect_uris"] == ["https://{{ hostname('dms') }}/accounts/oidc/authelia/login/callback/"]
    assert "user_groups" in client["allowed_groups"] and "admin_group" in client["allowed_groups"]
    assert {e["template"] for e in META["files"]} == {p.name for p in (MODULE / "templates").iterdir()}
    assert {q["file"] for q in META["quadlets"]} == {p.name for p in (MODULE / "quadlet").iterdir()}
    assert META["enable"] == ["havora-dms-rundir.service", "havora-dms-sync.timer", "havora-dms-contracts.timer",
                              "havora-dms-calendar.timer"]
    for name in ("bin/status", "bin/sync", "bin/branding", "bin/contracts", "bin/calendar"):
        assert os.access(MODULE / name, os.X_OK), name
    files = {e["template"]: e for e in META["files"]}
    assert files["paperless.env.j2"]["mode"] == "0600" and files["paperless.env.j2"]["owner"] == "hv-dms"
    assert files["paperless.env.j2"]["restart"] is True
    assert files["sync.json.j2"]["dest"] == "/etc/havora/dms-sync.json"


def test_mailbox_account_declared():
    """Das Dienstkonto des Belegpostfachs (havora-<address>, legt bin/sync im AD an) hat
    einen reservierten Namen: Ohne Eintrag in ad_accounts blendet ldap_user_filter() es in
    havora-mail aus (filterRecipient/filterLogin), Stalwart antwortet „550 Mailbox does not
    exist“ und havora-mail device-password scheitert (E2E sync-varlib, 2026-11-08)."""
    schema = json.loads((MODULE / "schema.json").read_text())
    address = schema["properties"]["dms"]["properties"]["mail_import"]["properties"]["address"]["default"]
    assert '"account": "havora-" ~ dms.mail_import.address' in (MODULE / "templates" / "sync.json.j2").read_text()
    assert f"havora-{address}" in META.get("ad_accounts", [])


def test_requires_shared_services():
    """Genutzte gemeinsame Dienste stehen in requires (wie validate in
    havora-core >= 0.33.0): sonst richtet apply PostgreSQL bzw. Valkey evtl.
    erst nach dms ein und Paperless startet ohne Broker."""
    engines = {"postgres": "db", "mariadb": "mariadb"}
    for entry in META.get("databases", []):
        engine = entry.get("engine", "postgres") if isinstance(entry, dict) else "postgres"
        assert engines[engine] in META["requires"], entry
    if "valkey" in META:
        assert "valkey" in META["requires"]


def test_debian_depends_shared_services():
    """Pakete der Module aus requires (Modul db = Paket havora-postgres) und
    havora-core mit runtime_secrets (0.89.0)."""
    control = (ROOT / "debian" / "control").read_text()
    depends = re.search(r"^Depends:(.*(?:\n .*)*)", control, re.M).group(1)
    assert "havora-postgres (>= 0.4.0)" in depends and "havora-valkey (>= 0.1.0)" in depends
    # runtime_secrets (0.89.0), exposure (0.120.0), tier (0.138.0), directory (0.165.0), directory.refresh (0.167.0),
    # Units nach Updates neu einlesen (0.185.1, core#225)
    assert "havora-core (>= 0.185.1)" in depends
    assert "havora-identity (>= 0.55.0)" in depends     # legt die Gruppen aus directory an
    assert "havora-proxy (>= 0.40.0)" in depends   # havora-only-admin für /admin (ADR 0056)
    assert "havora-db" not in depends


def test_schema_defaults():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    dms = defaults(SCHEMA["properties"]["dms"])
    assert dms["access"] == {"user_groups": ["havora-dms-users"], "admin_group": "havora-dms-admins"}
    assert dms["ocr"]["languages"] == ["deu", "eng"]
    assert dms["mail_import"] == {"enabled": True, "address": "belege", "reviewers_group": "havora-dms-belege",
                                  "spam_review_days": 7}
    assert dms["office"]["enabled"] is False and dms["trash_days"] == 30
    assert dms["contracts"] == {"enabled": True, "reminder_days": [60, 30, 7], "notify_owner": True,
                                "notify_groups": [], "notify_addresses": [], "ics": True, "ics_term_end": False}
    v = jsonschema.Draft202012Validator(SCHEMA)
    assert not list(v.iter_errors({"dms": {"ocr": {"languages": ["deu", "fra"]}, "access": {"admin_group": "IT"}}}))
    for bad in ({"ocr": {"languages": ["tlh"]}}, {"access": {"user_groups": []}},
                {"access": {"admin_group": "a,b"}}, {"mail_import": {"address": "Belege@x"}}, {"foo": 1},
                {"title": "a\nb"}, {"workers": {"tasks": 9}}, {"contracts": {"reminder_days": [400]}},
                {"contracts": {"notify_addresses": ["a,b@x.de"]}}, {"contracts": {"foo": 1}}):
        assert list(v.iter_errors({"dms": bad})), bad


# --- Umgebung ---------------------------------------------------------------
def test_env_kein_remote_user():
    """Paperless glaubt keinem Kopf von Caddy für die Anmeldung (ADR 0037): nur OIDC, nie
    Remote-User. Ab 0.6.0 erreicht Paperless ohnehin nur Caddy (Unix-Socket); allauth nimmt die
    Adresse des Clients aus dem letzten Eintrag von X-Forwarded-For, den Caddy setzt."""
    env = env_lines(render("paperless.env.j2"))
    for key in env:
        assert "REMOTE_USER" not in key and "TRUSTED_PROXIES" not in key and "X_FORWARDED" not in key, key
    assert env["PAPERLESS_APPS"] == "allauth.socialaccount.providers.openid_connect"


def test_env_database_valkey_sso():
    env = env_lines(render("paperless.env.j2"))
    assert env["PAPERLESS_URL"] == "https://dms.muster.de" and env["PAPERLESS_ALLOWED_HOSTS"] == "dms.muster.de"
    assert env["PAPERLESS_DBHOST"] == "169.254.1.3" and env["PAPERLESS_DBPASS"] == "geheim-db_paperless"
    assert env["PAPERLESS_REDIS"] == "redis://dms:geheim-valkey_dms@169.254.1.3:6379/0"
    assert env["PAPERLESS_REDIS_PREFIX"] == "dms:"
    assert env["USER_IS_NON_ROOT"] == "true" and "USERMAP_UID" not in env
    assert env["PAPERLESS_SCRATCH_DIR"] == "/scratch"
    assert env["PAPERLESS_OCR_LANGUAGE"] == "deu+eng"
    assert env["PAPERLESS_ENABLE_UPDATE_CHECK"] == "false" and env["PAPERLESS_AUDIT_LOG_ENABLED"] == "true"
    assert env["PAPERLESS_FILENAME_FORMAT"] == "{{ created_year }}/{{ correspondent }}/{{ title }}"
    assert env["PAPERLESS_DISABLE_REGULAR_LOGIN"] == "true" and env["PAPERLESS_REDIRECT_LOGIN_TO_SSO"] == "true"
    assert env["PAPERLESS_ACCOUNT_ALLOW_SIGNUPS"] == "false" and env["PAPERLESS_SOCIAL_AUTO_SIGNUP"] == "true"
    assert env["PAPERLESS_SOCIAL_ACCOUNT_SYNC_GROUPS"] == "true"
    assert env["PAPERLESS_SOCIAL_ACCOUNT_SYNC_SUPERUSER_GROUP"] == "havora-dms-admins"
    providers = json.loads(env["PAPERLESS_SOCIALACCOUNT_PROVIDERS"])
    (app,) = providers["openid_connect"]["APPS"]
    assert providers["openid_connect"]["OAUTH_PKCE_ENABLED"] is True
    assert "groups" in providers["openid_connect"]["SCOPE"]
    assert app == {"provider_id": "authelia", "name": "Havora-Anmeldung", "client_id": "dms",
                   "secret": "geheim-oidc_dms",
                   "settings": {"server_url": "https://sso.muster.de", "token_auth_method": "client_secret_basic"}}
    assert env["PAPERLESS_LOGOUT_REDIRECT_URL"] == "https://sso.muster.de/logout?rd=https%3A//dms.muster.de%2F"
    # Sitzung 8 h (Paperless 3.4: settings SESSION_COOKIE_AGE); mit
    # SESSION_REMEMBER=false würde das Cookie zum Browser-Sitzungscookie
    assert env["PAPERLESS_SESSION_COOKIE_AGE"] == "28800"
    assert env["PAPERLESS_ACCOUNT_SESSION_REMEMBER"] == "true"
    assert env["REQUESTS_CA_BUNDLE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert "PAPERLESS_TIKA_ENABLED" not in env


@pytest.mark.parametrize("locale, order", [(None, "DMY"), ("de_DE", "DMY"), ("de_AT", "DMY"), ("en_GB", "DMY"),
                                           ("fr_FR", "DMY"), ("en_US", "MDY"), ("ja_JP", "YMD")])
def test_env_date_order_from_locale(locale, order):
    """Datumsreihenfolge beim Einlesen nach customer.locale (Standard de_DE): Ohne Angabe las Paperless
    „05.12.2026“ als 12. Mai (havora-ws 2026-12-05)."""
    cfg = config()
    if locale:
        cfg["customer"]["locale"] = locale
    assert env_lines(render("paperless.env.j2", cfg=cfg))["PAPERLESS_DATE_ORDER"] == order


def test_env_smtp_and_office():
    env = env_lines(render("paperless.env.j2"))
    assert env["PAPERLESS_EMAIL_HOST"] == "mail.muster.de" and env["PAPERLESS_EMAIL_PORT"] == "4587"
    assert env["PAPERLESS_EMAIL_USE_TLS"] == "true" and env["PAPERLESS_EMAIL_USE_SSL"] == "false"
    assert env["PAPERLESS_EMAIL_HOST_USER"] == "havora-smtp-dms@muster.de"
    env = env_lines(render("paperless.env.j2", cfg=config({"office": {"enabled": True}}, mail=False)))
    assert env["PAPERLESS_EMAIL_HOST"] == "smtp.example.net"
    assert env["PAPERLESS_TIKA_ENABLED"] == "true"
    # Tika und Gotenberg im Pod havora-dms (gemeinsames Netz), nicht mehr über den Host (ab 0.11.0)
    assert env["PAPERLESS_TIKA_ENDPOINT"] == "http://127.0.0.1:9998"
    assert env["PAPERLESS_TIKA_GOTENBERG_ENDPOINT"] == "http://127.0.0.1:3000"


def test_env_mail_off():
    """Mail aus (Entscheidung 2026-12-05): kein PAPERLESS_EMAIL_*, Paperless setzt EMAIL_ENABLED dann falsch."""
    cfg = config(mail=False)
    del cfg["smtp"]
    env = env_lines(render("paperless.env.j2", cfg=cfg))
    assert not [k for k in env if k.startswith("PAPERLESS_EMAIL_")]
    notice = [n for n in META["notices"] if n["when"] == "smtp() is none"]
    assert notice and "Mail aus" in notice[0]["message"]


def test_env_rejects_newline():
    with pytest.raises(jinja2.UndefinedError, match="Zeilenumbruch"):
        render("paperless.env.j2", cfg=config({"title": "a\nb"}))


# --- Quadlets ---------------------------------------------------------------
def test_quadlet_paperless():
    text = render("havora-dms-paperless.container", quadlet=True)
    q = parse(text)
    c, s = q["Container"], q["Service"]
    for rule in RULES:
        assert rule in text, rule
    assert c["Image"] == "registry.havora-it.de/havora-dms/paperless:3.6"
    assert c["ContainerName"] == "havora-dms-paperless"
    # Kein Port auf dem Host, nur der Unix-Socket für Caddy (ab 0.6.0, ADR 0037)
    assert re.findall(r"^PublishPort=(.*)$", text, re.M) == []
    # Netz und Namen kommen vom Pod havora-dms (ab 0.11.0)
    assert c["Pod"] == "havora-dms.pod"
    assert "Network" not in c and "AddHost" not in c and "DNS" not in c
    assert c["DropCapability"] == "all" and "AddCapability" not in c and c["ReadOnly"] == "true"
    assert "Volume=%h/scratch:/scratch" in text
    assert c["NoNewPrivileges"] == "true" and c["LogOpt"] == "tag=paperless-ngx"
    assert "Volume=/usr/share/havora/modules/dms/lib:/havora:ro" in text
    assert "EnvironmentFile=%h/branding.env" in text
    assert "/usr/share/havora/modules/dms/bin/branding %h" in text
    assert q["Unit"]["ConditionPathIsMountPoint"]  # data, media, consume
    assert text.count("ConditionPathIsMountPoint=") == 3
    assert s["MemoryMax"] == "1536M" and "geheim-" not in text


def test_pod():
    """Gemeinsames Netz von Paperless, Tika und Gotenberg (ab 0.11.0, ADR 0037): pasta mit
    Loopback des Hosts unter 169.254.1.3, kein Port auf dem Host."""
    text = render("havora-dms.pod", quadlet=True)
    p = parse(text)["Pod"]
    assert p["PodName"] == "havora-dms"
    assert p["Network"] == "pasta:--map-host-loopback,169.254.1.3"
    # Pod bleibt, wenn Paperless (ohne office der einzige Container) neu startet
    assert p["PodmanArgs"] == "--share=net --exit-policy=continue"
    assert re.findall(r"^AddHost=(.*)$", text, re.M) == ["sso.muster.de:169.254.1.3", "mail.muster.de:169.254.1.3"]
    assert not re.search(r"^PublishPort=", text, re.M)
    without_mail = render("havora-dms.pod", quadlet=True, cfg=config(mail=False))
    assert "mail.muster.de" not in without_mail
    # Pod immer (auch ohne office), vor den Containern
    entries = [q["file"] for q in META["quadlets"]]
    assert entries[0] == "havora-dms.pod" and "when" not in META["quadlets"][0]


@pytest.mark.parametrize("name", ["tika", "gotenberg"])
def test_quadlet_office(name):
    text = render(f"havora-dms-{name}.container", quadlet=True)
    for rule in RULES:
        assert rule in text, rule
    # Nur im Pod havora-dms, kein Port auf dem Host (bis 0.10 127.0.0.1:8011 bzw. 8012)
    c = parse(text)["Container"]
    assert c["Pod"] == "havora-dms.pod"
    assert not re.search(r"^PublishPort=", text, re.M) and "Network" not in c
    assert c["DropCapability"] == "all"
    when = {q["file"]: q.get("when") for q in META["quadlets"]}
    assert when[f"havora-dms-{name}.container"] == "config.dms.office.enabled"


def test_gotenberg_restricted():
    c = parse(render("havora-dms-gotenberg.container", quadlet=True))["Container"]
    assert "--chromium-disable-javascript=true" in c["Exec"]
    # verankert: unverankert ließe Chromium jede URL abrufen, die file:///tmp/ enthält
    assert "--chromium-allow-list=^file:///tmp/.*" in c["Exec"].split()


# --- Proxy, CrowdSec, Abgleich ---------------------------------------------
@pytest.mark.parametrize("visibility", ["internal", "public"])
def test_proxy_admin_internal(visibility):
    cfg = config()
    if visibility == "public":
        cfg["access"]["exposure"] = {"dms.web": "public"}
    text = render("proxy.caddy.j2", cfg=cfg)
    assert text.count("dms.muster.de {") == 1 and f"dms.muster.de {{\n\timport havora-{visibility}\n" in text
    # /admin immer intern, auch wenn der Dienst öffentlich ist (havora-proxy >= 0.24.0)
    assert "@dms_admin path /admin /admin/*" in text
    admin = text[text.index("handle @dms_admin {"):]
    assert admin.index("import havora-only-admin") < admin.index("reverse_proxy")
    assert "remote_ip" not in text
    assert text.count("reverse_proxy unix//run/havora-proxy/dms/paperless.sock") == 2
    assert "8010" not in text


def test_exposure_declaration():
    (web,) = META["exposure"]
    assert web.get("default", "internal") == "internal" and web["needs"] == ["identity.sso"]
    for key in ("label", "reason", "if_internal"):
        assert web[key]["de"] and web[key]["en"]
    assert web["paths"] == [{"path": "/admin", "zone": "internal", "reason": web["paths"][0]["reason"]}]


def test_module_lint_with_core():
    modules = pytest.importorskip("havora.modules")
    assert modules.lint_module(MODULE) == []


def test_proxy_access_denied_page():
    """Authelia weist Nicht-Mitglieder mit access_denied ab: Hinweisseite statt „Login cancelled“."""
    text = render("proxy.caddy.j2")
    assert "path /accounts/oidc/authelia/login/callback/" in text and "query error=access_denied" in text
    assert META["oidc_clients"][0]["redirect_uris"][0].endswith("/accounts/oidc/authelia/login/callback/")
    page = text.split("body `", 1)[1].split("`", 1)[0]
    assert "havora-dms-users, havora-dms-admins" in page
    assert 'href="https://sso.muster.de/logout?rd=https://dms.muster.de/"' in page
    # Kein Platzhalter von Caddy im Text
    assert "{" not in page and "}" not in page
    # Hinweisseite vor dem allgemeinen handle
    assert text.index("handle @dms_denied") < text.index("handle {")


def test_crowdsec():
    acquis = yaml.safe_load(render("acquis.yaml.j2"))
    assert acquis == {"source": "journalctl", "journalctl_filter": ["CONTAINER_NAME=havora-dms-paperless"],
                      "labels": {"type": "syslog"}}
    hub = [line.split() for line in (MODULE / "crowdsec/hub.txt").read_text().splitlines()
           if line and not line.startswith("#")]
    assert hub == [["parsers", "andreasbrett/paperless-ngx-logs"], ["scenarios", "andreasbrett/paperless-ngx-bf"]]
    files = {e["template"]: e for e in META["files"]}
    assert files["acquis.yaml.j2"]["when"] == "config.crowdsec is defined"


def test_sync_json():
    data = json.loads(render("sync.json.j2"))
    assert data == {"user_groups": ["havora-dms-users"], "admin_group": "havora-dms-admins",
                    "url": "https://dms.muster.de",
                    "mailbox": {"address": "belege@muster.de", "account": "havora-belege",
                                "account_ou": "OU=Havora-System", "imap_host": "mail.muster.de", "imap_port": 4993, "keyword": "havora-dms",
                                "junk_folder": "Junk Mail", "reviewers_group": "havora-dms-belege",
                                "spam_review_days": 7},
                    "contracts": {"enabled": True, "reminder_days": [60, 30, 7], "notify_owner": True,
                                  "notify_groups": [], "notify_addresses": [], "ics": True, "ics_term_end": False}}
    assert json.loads(render("sync.json.j2", cfg=config(mail=False)))["mailbox"] is None
    off = config({"mail_import": {"enabled": False}})
    assert json.loads(render("sync.json.j2", cfg=off))["mailbox"] is None
    other = json.loads(render("sync.json.j2", cfg=config({"mail_import": {"address": "eingang"}})))
    assert other["mailbox"]["address"] == "eingang@muster.de" and other["mailbox"]["account"] == "havora-eingang"


# --- bin/branding -----------------------------------------------------------
def test_branding(tmp_path):
    web = tmp_path / "web"
    home = tmp_path / "home"
    (home / "media").mkdir(parents=True)
    env = dict(os.environ, HAVORA_BRANDING_WEB=str(web))
    subprocess.run([str(MODULE / "bin/branding"), str(home)], check=True, env=env)
    assert "PAPERLESS_APP_LOGO" not in (home / "branding.env").read_text()
    web.mkdir()
    (web / "logo-hell.svg").write_text("<svg/>")
    subprocess.run([str(MODULE / "bin/branding"), str(home)], check=True, env=env)
    assert "PAPERLESS_APP_LOGO=/logo/havora.svg" in (home / "branding.env").read_text()
    assert (home / "media/logo/havora.svg").read_text() == "<svg/>"
    (web / "logo-hell.svg").unlink()
    subprocess.run([str(MODULE / "bin/branding"), str(home)], check=True, env=env)
    assert not (home / "media/logo/havora.svg").exists()


# --- bin/status -------------------------------------------------------------
class Login(BaseHTTPRequestHandler):
    body = b'<form id="social-login" method="POST" action="/accounts/oidc/authelia/login/?process=login">'

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


def serve(handler):
    """HTTP auf einem Unix-Socket wie Paperless ab 0.6.0 (granian --uds)."""
    path = os.path.join(tempfile.mkdtemp(prefix="dms-", dir="/tmp"), "paperless.sock")
    srv = socketserver.ThreadingUnixStreamServer(path, handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stop(srv):
    srv.shutdown()
    srv.server_close()


def run_status(home, sock, state="active", now=None, conf=None, spam=None):
    env = dict(os.environ, HAVORA_HOME=str(home), HAVORA_DMS_SOCKET=sock,
               HAVORA_DMS_UNIT_STATE=state, HAVORA_DMS_SYNC_CONFIG=str(home / "keine-sync.json"),
               HAVORA_DMS_STATE=str(home / "state"), HAVORA_DMS_MAILBOX=str(home / "secrets" / "dms_mailbox.json"))
    if conf is not None:
        (home / "sync.json").write_text(json.dumps(conf))
        env["HAVORA_DMS_SYNC_CONFIG"] = str(home / "sync.json")
    if spam is not None:
        env["HAVORA_DMS_SPAM_RESULT"] = spam
    if now:
        env["HAVORA_DMS_NOW"] = str(now)
    out = subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True, env=env, check=True).stdout
    return out.splitlines()


def write_state(home, **state):
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state/state.json").write_text(json.dumps(state))


def test_status_ok_and_stuck(tmp_path):
    srv = serve(Login)
    (tmp_path / "consume").mkdir()
    import datetime
    write_state(tmp_path, time=datetime.datetime.now(datetime.timezone.utc).isoformat(), ok=True,
                mailbox={"address": "belege@muster.de", "note": "Geräte-Passwort vorhanden"})
    lines = run_status(tmp_path, srv.server_address)
    assert lines[0].startswith('0 "Dokumentenarchiv" - aktiv'), lines
    assert lines[1].startswith('0 "Dokumentenarchiv Eingang" waiting=0|stuck=0 ') and "belege@muster.de" in lines[1]
    old = tmp_path / "consume" / "alt.xyz"
    old.write_text("x")
    os.utime(old, (1, 1))
    lines = run_status(tmp_path, srv.server_address)
    assert lines[1].startswith('1 "Dokumentenarchiv Eingang" waiting=1|stuck=1 ') and "alt.xyz" in lines[1]
    srv.shutdown()


def test_status_problems(tmp_path):
    srv = serve(Login)
    (tmp_path / "consume").mkdir()
    lines = run_status(tmp_path, srv.server_address)
    assert lines[0].startswith('1 "Dokumentenarchiv"') and "noch kein Abgleich" in lines[0]
    write_state(tmp_path, time="2026-01-01T00:00:00+00:00", ok=False, error="AD nicht erreichbar")
    assert "Abgleich gescheitert: AD nicht erreichbar" in run_status(tmp_path, srv.server_address)[0]
    # Scheitert seit weniger als einer Stunde: WARN, danach CRIT (Ticket identity#102)
    t0 = 1767225600  # 2026-01-01T00:00:00+00:00
    write_state(tmp_path, time="2026-01-01T00:30:00+00:00", ok=False, error="Paperless startet",
                error_since="2026-01-01T00:00:00+00:00", last_ok="2025-12-31T23:45:00+00:00")
    line = run_status(tmp_path, srv.server_address, now=t0 + 1800)[0]
    assert line.startswith('1 "Dokumentenarchiv"') and "zuletzt erfolgreich 2025-12-31T23:45:00+00:00" in line
    line = run_status(tmp_path, srv.server_address, now=t0 + 3600)[0]
    assert line.startswith('2 "Dokumentenarchiv"') and "Paperless startet" in line
    write_state(tmp_path, time="2026-01-01T00:30:00+00:00", ok=False, error="x")
    assert "noch nie erfolgreich" in run_status(tmp_path, srv.server_address, now=t0 + 1800)[0]
    write_state(tmp_path, time="2026-01-01T00:00:00+00:00", ok=True)
    assert "älter als 2 h" in run_status(tmp_path, srv.server_address)[0]
    Login.body = b'<input name="password">' + Login.body
    assert "Passwort-Anmeldung" in run_status(tmp_path, srv.server_address)[0]
    Login.body = b"<html></html>"
    assert "ohne Anmeldung über Authelia" in run_status(tmp_path, srv.server_address)[0]
    lines = run_status(tmp_path, srv.server_address, state="failed")
    assert lines[0].startswith('2 "Dokumentenarchiv"') and "Container failed" in lines[0]
    stop(srv)
    lines = run_status(tmp_path, srv.server_address)
    assert lines[0].startswith('2 "Dokumentenarchiv"') and "nicht erreichbar" in lines[0]


# --- bin/sync ---------------------------------------------------------------
FAKE_SAMBA = """#!/bin/sh
echo "$*" >>"$LOG"
if [ "$1" = ldbsearch ]; then
	cat "$LDIF" 2>/dev/null
	exit 0
fi
case "$1 $2 $3" in
"samba-tool group show") grep -qx "group $4" "$STATE" 2>/dev/null ;;
"samba-tool user show") grep -qx "user $4" "$STATE" 2>/dev/null ;;
"samba-tool group add") echo "group $4" >>"$STATE" ;;
"samba-tool user add") echo "user $4" >>"$STATE" ;;
*) exit 0 ;;
esac
"""
FAKE_MAIL = """#!/bin/sh
echo "mail $*" >>"$LOG"
printf 'Geräte-Passwort „x“ für %s (IMAP, SMTP, CalDAV, CardDAV):\\n  Benutzername: %s\\n  Passwort:     geraet-%s\\n' "$2" "$2" "$(wc -l <"$LOG")"
"""
FAKE_EXEC = """#!/bin/sh
echo "exec $*" >>"$LOG"
cat >"$SPEC"
echo "41 objects imported automatically"
if [ -s "$RESULT" ]; then
	cat "$RESULT"
else
	echo '{"groups": {"havora-dms-users": "neu"}, "mailbox": ["Mailkonto neu"], "missing_permissions": []}'
fi
"""


@pytest.fixture
def fakes(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, text in (("samba", FAKE_SAMBA), ("mail", FAKE_MAIL), ("exec", FAKE_EXEC)):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HAVORA_SAMBA_EXEC=str(bindir / "samba"), HAVORA_MAIL_CLI=str(bindir / "mail"),
               HAVORA_DMS_EXEC=str(bindir / "exec"), HAVORA_DMS_HOME=str(home), HAVORA_DMS_STATE=str(tmp_path / "state"),
               HAVORA_DMS_MAILBOX=str(tmp_path / "secrets" / "dms_mailbox.json"), LOG=str(tmp_path / "log"),
               STATE=str(tmp_path / "ad"), SPEC=str(tmp_path / "spec.json"), LDIF=str(tmp_path / "ldif"),
               RESULT=str(tmp_path / "result.json"))
    conf = tmp_path / "sync.json"
    conf.write_text(render("sync.json.j2").replace("mail.muster.de", "localhost"))
    return env, conf, home, tmp_path


def run_sync(fakes):
    env, conf, home, tmp = fakes
    return subprocess.run([sys.executable, str(MODULE / "bin/sync"), "--config", str(conf)],
                          capture_output=True, text=True, env=env)


def test_sync_creates_and_reuses(fakes):
    env, conf, home, tmp = fakes
    done = run_sync(fakes)
    assert done.returncode == 0, done.stderr
    log = (tmp / "log").read_text()
    # Gruppen legt havora-identity an (directory), nicht der Abgleich
    assert "group add" not in log and "addmembers" not in log
    assert ("samba-tool user add havora-belege --random-password --mail-address belege@muster.de "
            "--given-name Belegpostfach --userou=OU=Havora-System --description") in log
    assert "samba-tool user setexpiry havora-belege --noexpiry" in log
    assert "mail device-password belege@muster.de --name Dokumentenarchiv (Belegabruf)" in log
    spec = json.loads((tmp / "spec.json").read_text())
    assert spec["mailbox"]["password"].startswith("geraet-") and spec["mailbox"]["imap_port"] == 4993
    assert "junk_folder" not in spec["mailbox"]
    assert spec["user_groups"] == ["havora-dms-users"] and spec["admin_group"] == "havora-dms-admins"
    stored = json.loads((home.parent / "secrets/dms_mailbox.json").read_text())
    assert stored["password"] == spec["mailbox"]["password"]
    assert oct((home.parent / "secrets/dms_mailbox.json").stat().st_mode & 0o777) == "0o600"
    assert oct((home.parent / "state").stat().st_mode & 0o777) == "0o700"
    assert oct((home.parent / "secrets").stat().st_mode & 0o777) == "0o700"
    state = json.loads((home.parent / "state/state.json").read_text())
    assert state["ok"] and state["mailbox"]["account_created"] is True
    # Zweiter Lauf: nichts neu im AD; Passwort nicht prüfbar (kein IMAP) → bleibt
    (tmp / "log").write_text("")
    done = run_sync(fakes)
    assert done.returncode == 0, done.stderr
    log = (tmp / "log").read_text()
    assert " add " not in log and "device-password" not in log
    assert json.loads((tmp / "spec.json").read_text())["mailbox"]["password"] == stored["password"]
    assert "nicht prüfbar" in json.loads((home.parent / "state/state.json").read_text())["mailbox"]["note"]


def _resolve(cfg, path):
    value = cfg
    for part in path.split("."):
        value = value[part]
    return value


def test_directory_groups():
    """AD-Gruppen nur deklariert (ADR 0052), havora-identity legt sie an."""
    groups = META["directory"]["groups"]
    assert [g["name"]["config"] for g in groups] == [
        "dms.access.admin_group", "dms.access.user_groups", "dms.mail_import.reviewers_group"]
    assert [g["initial_members"] for g in groups] == ["admins", "none", "none"]
    cfg = config()
    for g in groups:
        assert g["kind"] == "access" and g["description"].startswith("Havora: ")
        assert _resolve(cfg, g["name"]["config"])        # Vorgabe aus dem Schema
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    when = env.compile_expression(groups[2]["when"])
    assert when(config=cfg) is True
    assert when(config=config(mail=False)) is False
    assert when(config=config({"mail_import": {"enabled": False}})) is False
    # Authelia lässt genau die Zugangsgruppen herein
    assert META["oidc_clients"][0]["allowed_groups"] == "config.dms.access.user_groups + [config.dms.access.admin_group]"
    # Kein eigener Gruppen-Code mehr
    sync = (MODULE / "bin/sync").read_text()
    assert "group add" not in sync and "addmembers" not in sync
    assert "admins" not in json.loads(render("sync.json.j2"))


@pytest.mark.parametrize("layout,ou", [("legacy", "OU=Havora-System"),
                                       ("havora", "OU=Service Accounts,OU=System,OU=Havora")])
def test_sync_json_account_ou(layout, ou):
    """Dienstkonto in der OU der Dienstkonten, relativ zur Domäne (samba-tool --userou)."""
    data = json.loads(render("sync.json.j2", layout=layout))
    assert data["mailbox"]["account_ou"] == ou


def test_sync_without_mailbox(fakes):
    env, conf, home, tmp = fakes
    data = json.loads(conf.read_text())
    data["mailbox"] = None
    conf.write_text(json.dumps(data))
    assert run_sync(fakes).returncode == 0
    log = (tmp / "log").read_text()
    assert "user add" not in log and "device-password" not in log
    assert json.loads((tmp / "spec.json").read_text())["mailbox"] is None


def test_sync_failure_state(fakes):
    env, conf, home, tmp = fakes
    (tmp / "bin" / "exec").write_text("#!/bin/sh\necho kaputt >&2\nexit 1\n")
    done = run_sync(fakes)
    assert done.returncode == 1 and "Einrichtung in Paperless gescheitert" in done.stderr
    state = json.loads((home.parent / "state/state.json").read_text())
    assert state["ok"] is False and "kaputt" in state["error"]
    assert state["error_since"] == state["time"] and "last_ok" not in state


def test_sync_failure_remembers_since_and_last_ok(fakes):
    """Ticket identity#102: seit wann es scheitert und der letzte Erfolg (für CRIT nach einer Stunde)."""
    env, conf, home, tmp = fakes
    path = home.parent / "state/state.json"
    assert run_sync(fakes).returncode == 0
    ok_time = json.loads(path.read_text())["time"]
    (tmp / "bin" / "exec").write_text("#!/bin/sh\necho kaputt >&2\nexit 1\n")
    assert run_sync(fakes).returncode == 1
    first = json.loads(path.read_text())
    assert first["last_ok"] == ok_time and first["error_since"] == first["time"]
    # Zweiter Fehlschlag: error_since bleibt
    data = dict(first, error_since="2026-01-01T00:00:00+00:00")
    path.write_text(json.dumps(data))
    assert run_sync(fakes).returncode == 1
    second = json.loads(path.read_text())
    assert second["error_since"] == "2026-01-01T00:00:00+00:00" and second["last_ok"] == ok_time


LDIF_USERS = """# record 1
dn: CN=Anna Alt,CN=Users,DC=ad,DC=muster,DC=de
sAMAccountName: anna.alt
mail: anna.alt@muster.de
userAccountControl: 514

# record 2
dn: CN=Ben Bleibt,CN=Users,DC=ad,DC=muster,DC=de
sAMAccountName: ben
mail: ben@muster.de
userAccountControl: 512

# record 3
dn: CN=Carla,CN=Users,DC=ad,DC=muster,DC=de
sAMAccountName:: Y2FybGEuw7Zk
userAccountControl: 66050
"""


def test_sync_locks_disabled_accounts(fakes):
    """Gesperrte AD-Konten gehen an Paperless; gemerkt wird, wen der Lauf gesperrt hat."""
    env, conf, home, tmp = fakes
    (tmp / "ldif").write_text(LDIF_USERS)
    (tmp / "result.json").write_text(json.dumps({
        "groups": {}, "mailbox": [], "missing_permissions": [],
        "locked": [{"user": "anna.alt", "ad": "anna.alt"}], "revoked": {"anna.alt": {"tokens": 1, "sessions": 2}},
        "reactivated": []}))
    done = run_sync(fakes)
    assert done.returncode == 0, done.stderr
    assert "ldbsearch -H /var/lib/samba/private/sam.ldb (sAMAccountType=805306368)" in (tmp / "log").read_text()
    spec = json.loads((tmp / "spec.json").read_text())
    assert spec["disabled_accounts"] == [{"username": "anna.alt", "email": "anna.alt@muster.de"},
                                         {"username": "carla.öd", "email": ""}]
    assert spec["reactivate"] == []
    assert json.loads((home.parent / "state/locked.json").read_text()) == [{"user": "anna.alt", "ad": "anna.alt"}]
    # Konto wieder frei: Paperless-Nutzer zurück, locked.json leer
    (tmp / "ldif").write_text(LDIF_USERS.replace("userAccountControl: 514", "userAccountControl: 512"))
    (tmp / "result.json").write_text(json.dumps({
        "groups": {}, "mailbox": [], "missing_permissions": [], "locked": [], "revoked": {},
        "reactivated": [{"user": "anna.alt", "ad": "anna.alt"}]}))
    assert run_sync(fakes).returncode == 0
    spec = json.loads((tmp / "spec.json").read_text())
    assert spec["reactivate"] == [{"user": "anna.alt", "ad": "anna.alt"}]
    assert [a["username"] for a in spec["disabled_accounts"]] == ["carla.öd"]
    assert json.loads((home.parent / "state/locked.json").read_text()) == []


def test_sync_keeps_lock_when_ad_account_gone(fakes):
    """Gelöschtes AD-Konto: Paperless-Nutzer bleibt inaktiv."""
    env, conf, home, tmp = fakes
    (home.parent / "state").mkdir(mode=0o700)
    (home.parent / "state/locked.json").write_text(json.dumps([{"user": "weg", "ad": "weg"}]))
    (tmp / "ldif").write_text(LDIF_USERS)
    assert run_sync(fakes).returncode == 0
    assert json.loads((tmp / "spec.json").read_text())["reactivate"] == []
    assert json.loads((home.parent / "state/locked.json").read_text()) == [{"user": "weg", "ad": "weg"}]


def test_sync_ad_unreachable_changes_nothing(fakes):
    env, conf, home, tmp = fakes
    (tmp / "bin" / "samba").write_text("#!/bin/sh\necho 'ldb: kein DC' >&2\nexit 1\n")
    done = run_sync(fakes)
    assert done.returncode == 1
    assert not (tmp / "spec.json").exists()


def test_setup_script_syntax():
    compile((MODULE / "lib/paperless_setup.py").read_text(), "paperless_setup.py", "exec")
    text = (MODULE / "lib/paperless_setup.py").read_text()
    # Nutzergruppen dürfen keine Dokumente löschen
    assert '"delete"' not in text.split("OWN_OBJECTS")[0]
    assert "MailRule.MailAction.TAG" in text
    # Spamordner wird nicht übernommen, die Regel früherer Fassungen entfernt
    assert "Spamverdacht" not in text and "filter(account=account, name=RULE_SPAM_NAME).delete()" in text
    assert 'rules = [(RULE_NAME, "INBOX", 0, None)]' in text


def test_status_spam_folder(tmp_path):
    import datetime
    srv = serve(Login)
    (tmp_path / "consume").mkdir()
    write_state(tmp_path, time=datetime.datetime.now(datetime.timezone.utc).isoformat(), ok=True,
                mailbox={"address": "belege@muster.de", "note": "Geräte-Passwort vorhanden"})
    conf = json.loads(render("sync.json.j2"))
    lines = run_status(tmp_path, srv.server_address, conf=conf, spam="0")
    assert lines[1].startswith('0 "Dokumentenarchiv Eingang" waiting=0|stuck=0|spam_unseen=0 '), lines
    lines = run_status(tmp_path, srv.server_address, conf=conf, spam="3")
    assert lines[1].startswith('1 "Dokumentenarchiv Eingang" waiting=0|stuck=0|spam_unseen=3 '), lines
    assert "3 ungelesene Mail(s) älter als 7 Tage im Spamordner von belege@muster.de" in lines[1]
    assert "havora-dms-belege" in lines[1]
    lines = run_status(tmp_path, srv.server_address, conf=conf, spam="fehler:keine Verbindung")
    assert lines[1].startswith('0 "Dokumentenarchiv Eingang"') and "nicht prüfbar (keine Verbindung)" in lines[1]
    # ohne Belegpostfach keine Prüfung
    lines = run_status(tmp_path, srv.server_address, conf=dict(conf, mailbox=None), spam="3")
    assert "Spamordner" not in lines[1]
    srv.shutdown()


def test_schema_mail_import():
    dms = defaults(SCHEMA["properties"]["dms"])
    assert dms["mail_import"]["reviewers_group"] == "havora-dms-belege"
    assert dms["mail_import"]["spam_review_days"] == 7


# --- Unix-Socket (ab 0.6.0, ADR 0037) ----------------------------------------
def test_paperless_unix_socket():
    """Paperless nur über /run/havora-proxy/dms/paperless.sock: kein lokaler Weg an der Sperre
    von /admin, an CrowdSec und AppSec von Caddy vorbei (vorher 127.0.0.1:8010 für alle)."""
    tmpfiles = (ROOT / "share" / "tmpfiles" / "havora-dms.conf").read_text()
    assert [l for l in tmpfiles.splitlines() if l and not l.startswith("#")] == [
        "d /run/havora-proxy/dms 0750 hv-dms hv-proxy -", "d /run/havora-proxy/dms-calendar 0710 root hv-proxy -"]
    assert "share/tmpfiles/havora-dms.conf usr/lib/tmpfiles.d" in (ROOT / "debian" / "havora-dms.install").read_text()
    rundir = parse((ROOT / "debian" / "havora-dms.havora-dms-rundir.service").read_text())
    assert rundir["Service"]["Type"] == "oneshot" and rundir["Service"]["RemainAfterExit"] == "yes"
    assert rundir["Service"]["ExecStart"] == "/usr/bin/systemd-tmpfiles --create havora-dms.conf"
    assert "--name=havora-dms-rundir --no-enable" in (ROOT / "debian" / "rules").read_text()
    # Caddy hängt /run/havora-proxy ab havora-proxy 0.20.0 ein
    assert "Breaks: havora-proxy (<< 0.20.0)" in (ROOT / "debian" / "control").read_text()
    text = render("havora-dms-paperless.container", quadlet=True)
    assert "Volume=/run/havora-proxy/dms:/run/havora-dms-web" in text
    # Ein übrig gebliebener Socket (Container hart beendet) ließe granian nicht binden
    assert "ExecStartPre=rm -f /run/havora-proxy/dms/paperless.sock" in text
    health = parse(text)["Container"]["HealthCmd"]
    assert "--unix-socket /run/havora-dms-web/paperless.sock http://localhost/accounts/login/" in health
    assert "8000" not in health
    env = env_lines(render("paperless.env.j2"))
    assert env["GRANIAN_UDS"] == "/run/havora-dms-web/paperless.sock"
    # granian legt den Socket sonst 0755 an: Caddy (andere Gruppe) könnte nicht verbinden
    assert env["GRANIAN_UDS_PERMISSIONS"] == "0666"
    assert "GRANIAN_HOST" not in env and "GRANIAN_PORT" not in env and "PAPERLESS_PORT" not in env
    # Über den Socket gibt es keine Adresse des Clients (REMOTE_ADDR leer): allauth nimmt den
    # letzten Eintrag von X-Forwarded-For (setzt Caddy), sonst „Unable to determine client IP“
    assert env["PAPERLESS_ALLAUTH_TRUSTED_PROXY_COUNT"] == "1"
    status = (MODULE / "bin" / "status").read_text()
    assert 'HAVORA_DMS_SOCKET", "/run/havora-proxy/dms/paperless.sock"' in status
    for item in (text, render("proxy.caddy.j2"), status):
        assert "8010" not in item


def test_sync_unit_start_limit():
    """Wiederholungen mit Rückzug ohne Startlimit (Ticket identity#102, wie chat/cloud/mail): nie failed."""
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read_string((ROOT / "debian" / "havora-dms.havora-dms-sync.service").read_text())
    svc = unit["Service"]
    assert svc["Restart"] == "on-failure" and svc["RestartSec"] == "30s"
    assert svc["RestartSteps"] == "6" and svc["RestartMaxDelaySec"] == "15min"
    assert unit["Unit"]["StartLimitIntervalSec"] == "0" and "StartLimitBurst" not in unit["Unit"]

def test_units_reloaded_by_core():
    """E2E id102, core#225: geänderte Units liest der dpkg-Trigger von havora-host (ab 0.185.1)
    neu ein; der eigene daemon-reload im postinst entfällt."""
    import re
    control = (ROOT / "debian" / "control").read_text()
    for package in ("havora-core", "havora-host"):
        version = re.search(rf"{package} \(>= ([0-9.]+)\)", control).group(1)
        assert tuple(map(int, version.split("."))) >= (0, 185, 1), package
    postinst = ROOT / "debian" / "havora-dms.postinst"
    assert not postinst.exists() or "daemon-reload" not in postinst.read_text()
