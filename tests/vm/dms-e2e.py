#!/usr/bin/python3
"""E2E-Prüfungen für havora-dms auf dem Testserver (als root).

Spricht das Dokumentenarchiv und Authelia über havora-proxy (HTTPS) an wie
ein Browser: DMS_ADDR ist die Adresse, mit der verbunden wird (192.0.2.1
aus dem Namespace "extern", 127.0.0.1 vom Server selbst), Name und SNI
bleiben dms.<domain> bzw. sso.<domain>. TOTP-Secrets und AD-Passwörter in
/root/identity-e2e.json (identity-e2e.py aus freehold-identity).

Aufruf: dms-e2e.py <schritt> [optionen], Schritte siehe main().
Ausgaben ohne Passwörter und Tokens. Messwerte als Zeilen „MESSUNG …“.
"""
import email.message
import email.utils
import http.client
import imaplib
import importlib.util
import json
import os
import re
import secrets
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
import zipfile
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

ROOT_PEM = "/root/e2e-acme-root.pem"
ADDR = os.environ.get("DMS_ADDR", "192.0.2.1")
CONSUME = Path("/srv/hv/dms/consume")

spec = importlib.util.spec_from_file_location("identity_e2e", "/root/identity-e2e.py")
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)

# Bild-PDF ohne Textebene: Nur die Texterkennung findet das Kennwort
MKPDF = r'''
import glob, io, sys
from PIL import Image, ImageDraw, ImageFont
import img2pdf
word = sys.argv[1]
img = Image.new("L", (2480, 3508), 255)
font = ImageFont.truetype(sorted(glob.glob("/usr/share/fonts/**/*.ttf", recursive=True))[0], 72)
d = ImageDraw.Draw(img)
for i, text in enumerate(["Rechnung Nr. 4711", f"Kennwort {word}", "Gesamtbetrag 119,00 EUR"]):
    d.text((200, 300 + i * 160), text, fill=0, font=font)
buf = io.BytesIO()
img.save(buf, format="PNG")
sys.stdout.buffer.write(img2pdf.convert(buf.getvalue()))
'''


def domain():
    return identity.domain()


def host(name):
    return f"{name}.{domain()}"


def fail(text):
    print(f"FEHLER {text}")
    sys.exit(1)


def paperless(*args, data=None, timeout=600):
    """Befehl im Container havora-dms-paperless (als hv-dms)."""
    uid = subprocess.run(["id", "-u", "hv-dms"], capture_output=True, text=True, check=True).stdout.strip()
    cmd = ["runuser", "-u", "hv-dms", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
           f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", "podman", "exec", "-i",
           "-w", "/usr/src/paperless/src", "havora-dms-paperless", *args]
    return subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, cwd="/")


def make_pdf(word):
    done = paperless("python3", "-", word, data=MKPDF.encode())
    if done.returncode != 0 or not done.stdout.startswith(b"%PDF"):
        fail(f"Test-PDF nicht erzeugt: {done.stderr.decode()[-300:]}")
    return done.stdout


class Connection(http.client.HTTPSConnection):
    """HTTPS zu ADDR mit SNI und Zertifikatsprüfung für den Namen (Wurzel der Test-CA)."""

    def connect(self):
        sock = socket.create_connection((ADDR, 443), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Browser:
    """Cookies wie ein Browser (vereinfacht: je Name, für alle Adressen der Domain)."""

    def __init__(self):
        self.cookies = {}
        self.context = ssl.create_default_context(cafile=ROOT_PEM)

    def request(self, method, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        conn = Connection(u.hostname, 443, timeout=60, context=self.context)
        h = {"Accept": "application/json, text/html", "User-Agent": "havora-e2e"}
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, u.path + (("?" + u.query) if u.query else ""), body=body, headers=h)
        response = conn.getresponse()
        data = response.read()
        for name, value in response.getheaders():
            if name.lower() == "set-cookie":
                key, _, rest = value.partition("=")
                self.cookies[key] = rest.split(";", 1)[0]
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data

    def json(self, method, url, body=None, expect=200, headers=None):
        status, _, data = self.request(method, url, body, headers)
        if status != expect:
            fail(f"{method} {url.split('?')[0]}: HTTP {status} {data[:300]!r}")
        return json.loads(data or b"{}")


def authelia_login(browser, user):
    """Passwort und TOTP an sso.<domain> (Code aus dem TOTP-Secret von identity-e2e.py)."""
    sso = f"https://{host('sso')}"
    password = identity.state()["users"][user]
    answer = browser.json("POST", f"{sso}/api/firstfactor",
                          {"username": user, "password": password, "keepMeLoggedIn": False})
    if answer.get("status") != "OK":
        fail(f"Authelia, erster Faktor: {answer}")
    answer = browser.json("POST", f"{sso}/api/secondfactor/totp",
                          {"token": identity.fresh_totp(identity.state()[f"totp_{user}"])})
    if answer.get("status") != "OK":
        fail(f"Authelia, TOTP: {answer}")


def start_sso(browser):
    """Anmeldeseite von Paperless: nur das Formular für Authelia; Absenden → Autorisierung."""
    dms = f"https://{host('dms')}"
    status, _, page = browser.request("GET", f"{dms}/accounts/login/?next=/")
    page = page.decode("utf-8", "replace")
    if status != 200:
        fail(f"/accounts/login/: HTTP {status}")
    if 'name="password"' in page:
        fail("Anmeldeseite bietet Passwort-Anmeldung an")
    action = re.search(r'<form id="social-login"[^>]*action="([^"]+)"', page)
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page)
    if not action or not token:
        fail("Anmeldeseite ohne Formular für die Anmeldung über Authelia")
    status, headers, data = browser.request(
        "POST", dms + action.group(1).replace("&amp;", "&"),
        urllib.parse.urlencode({"csrfmiddlewaretoken": token.group(1)}),
        {"Content-Type": "application/x-www-form-urlencoded", "Origin": dms, "Referer": f"{dms}/accounts/login/"})
    if status not in (302, 303) or not headers.get("location", "").startswith(f"https://{host('sso')}"):
        fail(f"Absenden der Anmeldung: HTTP {status} {headers.get('location', '')[:120]} {data[:200]!r}")
    return headers["location"]


def follow_authelia(browser, location):
    """Autorisierung bei Authelia bis zur Rückleitung an das Archiv; Zustimmung beim ersten Mal."""
    sso = f"https://{host('sso')}"
    for _ in range(6):
        if not location.startswith(sso):
            return location
        u = urllib.parse.urlsplit(location)
        if "/consent" in u.path:
            flow = urllib.parse.parse_qs(u.query)["flow_id"][0]
            browser.json("GET", f"{sso}/api/oidc/consent?flow_id={flow}")
            answer = browser.json("POST", f"{sso}/api/oidc/consent",
                                  {"flow_id": flow, "client_id": "dms", "consent": True, "pre_configure": True})
            location = answer["data"]["redirect_uri"]
            continue
        status, headers, data = browser.request("GET", location)
        if status not in (302, 303):
            fail(f"Authelia {u.path}: HTTP {status} {data[:200]!r}")
        location = headers["location"]
        if location.startswith("/"):
            location = sso + location
    fail(f"keine Rückleitung von Authelia: {location[:200]}")


def login(user):
    """Anmeldung per SSO; Browser mit Sitzung von Paperless."""
    browser = Browser()
    location = start_sso(browser)
    authelia_login(browser, user)
    location = follow_authelia(browser, location)
    if "error=" in location:
        fail(f"Authelia lehnt ab: {location[:200]}")
    dms = f"https://{host('dms')}"
    for _ in range(4):
        status, headers, data = browser.request("GET", location)
        if status in (302, 303):
            location = headers["location"]
            if location.startswith("/"):
                location = dms + location
            continue
        break
    if status != 200:
        fail(f"Rückleitung {urllib.parse.urlsplit(location).path}: HTTP {status} {data[:200]!r}")
    return browser


def api(browser, path, expect=200):
    return browser.json("GET", f"https://{host('dms')}{path}", expect=expect,
                        headers={"Accept": "application/json; version=9"})


def step_sso(user, role="user"):
    """Erste bzw. erneute Anmeldung per SSO mit TOTP; Konto, Gruppen, Superuser nach dem AD."""
    t0 = time.time()
    browser = login(user)
    settings = api(browser, "/api/ui_settings/")
    me = settings.get("user") or {}
    if me.get("username") != user:
        fail(f"angemeldet als {me.get('username')!r}, erwartet {user}")
    superuser = bool(me.get("is_superuser"))
    if superuser != (role == "admin"):
        fail(f"{user}: Superuser {superuser}, erwartet Rolle {role}")
    print(f"OK {user} per SSO angemeldet ({ADDR}), Superuser {superuser}, "
          f"{time.time() - t0:.1f} s")
    # Rechte der Nutzergruppe: Dokumente sehen ja
    docs = api(browser, "/api/documents/?page_size=1")
    print(f"OK {user} sieht {docs.get('count')} Dokument(e)")


def step_denied(user):
    """Nicht in den Gruppen: Authelia lehnt ab (access_denied), Paperless legt kein Konto an."""
    browser = Browser()
    location = start_sso(browser)
    authelia_login(browser, user)
    location = follow_authelia(browser, location)
    if "error=access_denied" not in location:
        fail(f"{user} nicht abgewiesen: {location[:200]}")
    status, _, _ = browser.request("GET", location)
    status_api, _, _ = browser.request("GET", f"https://{host('dms')}/api/ui_settings/")
    if status_api not in (401, 403):
        fail(f"nach der Ablehnung trotzdem Zugriff auf die API (HTTP {status_api})")
    found = paperless("python3", "manage.py", "shell", "-v", "0", "-c",
                      f"from django.contrib.auth.models import User; print(User.objects.filter(username={user!r}).exists())")
    if found.stdout.decode().strip().splitlines()[-1:] != ["False"]:
        fail(f"Konto {user} in Paperless angelegt")
    print(f"OK {user} abgewiesen (access_denied von Authelia, Rückleitung HTTP {status}), kein Konto in Paperless")


def step_password_login():
    """Keine Anmeldung mit Passwort: Oberfläche und Token-API."""
    browser = Browser()
    dms = f"https://{host('dms')}"
    status, _, page = browser.request("GET", f"{dms}/accounts/login/")
    if 'name="password"' in page.decode("utf-8", "replace"):
        fail("Passwortfeld auf der Anmeldeseite")
    user = "e2e-anna"
    status, _, data = browser.request("POST", f"{dms}/api/token/",
                                      urllib.parse.urlencode({"username": user,
                                                              "password": identity.state()["users"][user]}),
                                      {"Content-Type": "application/x-www-form-urlencoded"})
    if status == 200:
        fail("Token mit AD-Passwort ausgestellt")
    print(f"OK keine Passwort-Anmeldung (Anmeldeseite ohne Passwortfeld, /api/token/ HTTP {status})")


def wait_document(word, timeout=420):
    """Wartet, bis ein Dokument mit dem Wort im erkannten Text existiert; Sekunden."""
    t0 = time.time()
    code = ("from documents.models import Document; "
            f"print(Document.objects.filter(content__icontains={word!r}).count())")
    while time.time() - t0 < timeout:
        done = paperless("python3", "manage.py", "shell", "-v", "0", "-c", code)
        lines = done.stdout.decode().split()
        if lines and lines[-1].isdigit() and int(lines[-1]) > 0:
            return time.time() - t0
        time.sleep(5)
    fail(f"kein Dokument mit {word!r} nach {timeout} s")


def step_consume(word):
    """Bild-PDF in den Eingangsordner (wie ein Scanner); OCR erkennt das Kennwort."""
    pdf = make_pdf(word)
    target = CONSUME / f"scan-{word}.pdf"
    tmp = CONSUME / f".scan-{word}.part"
    tmp.write_bytes(pdf)
    tmp.chmod(0o644)
    tmp.rename(target)
    seconds = wait_document(word)
    if target.exists():
        fail(f"{target} liegt noch im Eingangsordner")
    print(f"OK PDF aus dem Eingangsordner übernommen, OCR-Text enthält {word!r}")
    print(f"MESSUNG Eingangsordner bis durchsuchbar: {seconds:.0f} s")


def step_search(user, *words):
    """Volltextsuche als angemeldeter Nutzer findet die Kennwörter (eine Anmeldung für alle:
    mehrere Anmeldungen kurz hintereinander verwenden denselben TOTP-Code, Authelia sperrt)."""
    browser = login(user)
    for word in words:
        for _ in range(24):
            result = api(browser, f"/api/documents/?query={urllib.parse.quote(word)}")
            if result.get("count", 0) > 0:
                title = result["results"][0].get("title")
                print(f"OK Volltextsuche nach {word!r} als {user}: {result['count']} Treffer ({title})")
                break
            time.sleep(5)
        else:
            fail(f"Volltextsuche nach {word!r} ohne Treffer")


def make_docx(lines):
    """Kleinstes Word-Dokument (OOXML): [Content_Types].xml zuerst, danach word/ (Kennung für libmagic)."""
    xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    parts = {
        "[Content_Types].xml": xml + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
        'wordprocessingml.document.main+xml"/></Types>',
        "word/document.xml": xml + '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/'
        'main"><w:body>' + "".join(f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>" for line in lines)
        + "</w:body></w:document>",
        "_rels/.rels": xml + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
        'officeDocument" Target="word/document.xml"/></Relationships>',
    }
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return buf.getvalue()


def make_odt(lines):
    """Kleinstes ODF-Textdokument: mimetype zuerst und unkomprimiert (Kennung für libmagic)."""
    xml = '<?xml version="1.0" encoding="UTF-8"?>'
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text",
                   compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/manifest.xml", xml + '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:'
                   'opendocument:xmlns:manifest:1.0" manifest:version="1.2"><manifest:file-entry '
                   'manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
                   '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                   '</manifest:manifest>', compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("content.xml", xml + '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:'
                   'xmlns:office:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
                   'office:version="1.2"><office:body><office:text>'
                   + "".join(f"<text:p>{escape(line)}</text:p>" for line in lines)
                   + "</office:text></office:body></office:document-content>", compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def make_eml(word):
    """Mail nur mit HTML-Teil: Text liefert Tika, das PDF rendert Chromium in Gotenberg."""
    m = email.message.EmailMessage()
    m["From"] = "lieferant@e2e-extern.example.net"
    m["To"] = f"belege@{domain()}"
    m["Subject"] = f"Auftragsbestätigung {word}"
    m["Message-ID"] = f"<{secrets.token_hex(8)}@e2e-extern.example.net>"
    m["Date"] = email.utils.formatdate(localtime=True)
    m.set_content(f"<html><body><h1>Auftragsbestätigung</h1><p>Kennwort <b>{escape(word)}</b></p>"
                  "<p>Summe 42,00 EUR</p></body></html>", subtype="html")
    # Return-Path vorneweg: daran erkennt libmagic message/rfc822
    return b"Return-Path: <lieferant@e2e-extern.example.net>\n" + m.as_bytes()


OFFICE_DOCS = ("from documents.models import Document; import json; "
               "print(json.dumps([[d.mime_type, bool(d.archive_filename), d.page_count] "
               "for d in Document.objects.filter(content__icontains={!r})]))")


def step_office(word):
    """dms.office.enabled: .docx, .odt und .eml (nur HTML) über den Eingangsordner. Tika liefert
    den Text (durchsuchbar), Gotenberg das Archiv-PDF (LibreOffice bzw. Chromium)."""
    files = {
        "docx": (f"{word}Docx", make_docx(["Angebot Nr. 815", f"Kennwort {word}Docx", "Gesamtbetrag 99,00 EUR"]),
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "odt": (f"{word}Odt", make_odt(["Vertrag Nr. 1234", f"Kennwort {word}Odt", "Laufzeit 12 Monate"]),
                "application/vnd.oasis.opendocument.text"),
        "eml": (f"{word}Mail", make_eml(f"{word}Mail"), "message/rfc822"),
    }
    t0 = time.time()
    for ext, (key, data, _) in files.items():
        tmp = CONSUME / f".office-{key}.part"
        tmp.write_bytes(data)
        tmp.chmod(0o644)
        tmp.rename(CONSUME / f"office-{key}.{ext}")
    for ext, (key, _, mime) in files.items():
        try:
            wait_document(key)
        except SystemExit:
            log = subprocess.run(["journalctl", "-q", "-o", "cat", "--since", "-15min",
                                  "CONTAINER_NAME=havora-dms-paperless"], capture_output=True, text=True).stdout
            for line in [l for l in log.splitlines() if re.search(r"error|tika|gotenberg|office-", l, re.I)][-6:]:
                print(f"       Log: {line[:240]}")
            raise
        out = paperless("python3", "manage.py", "shell", "-v", "0", "-c", OFFICE_DOCS.format(key)).stdout.decode()
        docs = json.loads(out.strip().splitlines()[-1])
        if not docs:
            fail(f"{ext}: kein Dokument mit {key!r}")
        got, archived, pages = docs[0]
        if got != mime:
            fail(f"{ext}: MIME-Typ {got}, erwartet {mime}")
        if not archived:
            fail(f"{ext}: kein Archiv-PDF (Gotenberg)")
        if (CONSUME / f"office-{key}.{ext}").exists():
            fail(f"office-{key}.{ext} liegt noch im Eingangsordner")
        print(f"OK .{ext}: Text mit {key!r} (Tika), Archiv-PDF mit {pages} Seite(n) (Gotenberg)")
    print(f"MESSUNG Office (docx, odt, eml) bis durchsuchbar: {time.time() - t0:.0f} s")


def step_mail(word):
    """Mail mit PDF-Anhang von außen (Port 25) an das Belegpostfach; Abruf übernimmt den Anhang."""
    box = json.loads(Path("/etc/havora/dms-sync.json").read_text())["mailbox"]
    if not box:
        fail("kein Belegpostfach in /etc/havora/dms-sync.json")
    m = email.message.EmailMessage()
    m["From"] = "lieferant@e2e-extern.example.net"
    m["To"] = box["address"]
    m["Subject"] = f"Rechnung {word}"
    m["Message-ID"] = f"<{secrets.token_hex(8)}@e2e-extern.example.net>"
    m["Date"] = email.utils.formatdate(localtime=True)
    m.set_content("Anbei die Rechnung.\n")
    m.add_attachment(make_pdf(word), maintype="application", subtype="pdf", filename=f"rechnung-{word}.pdf")
    s = smtplib.SMTP(ADDR, 25, local_hostname="mx.e2e-extern.example.net", timeout=60)
    s._host = host("mail")
    s.starttls(context=ssl.create_default_context(cafile=ROOT_PEM))
    s.send_message(m)
    s.quit()
    print(f"OK Mail mit Anhang an {box['address']} eingeliefert (Port 25, {ADDR})")
    t0 = time.time()
    # Der Spamordner wird nicht übernommen (Entscheidung 2026-11-02). Im
    # Testnetz stuft Stalwart den fremden Absender oft als Spam ein: dann
    # verschiebt der Test die Mail wie ein Verantwortlicher in den Posteingang
    where = triage_spam(box, m["Subject"])
    print(f"OK Mail gefunden ({where})")
    # Nicht auf den Zeitplan (alle 10 min) warten
    for _ in range(12):
        done = paperless("python3", "manage.py", "mail_fetcher")
        if done.returncode != 0:
            fail(f"mail_fetcher: {done.stderr.decode()[-300:]}")
        code = ("from paperless_mail.models import ProcessedMail; "
                f"print(ProcessedMail.objects.filter(subject__contains={word!r}).count())")
        out = paperless("python3", "manage.py", "shell", "-v", "0", "-c", code).stdout.decode().split()
        if out and out[-1].isdigit() and int(out[-1]) > 0:
            break
        time.sleep(10)
    else:
        fail("Mail nicht abgerufen (ProcessedMail fehlt)")
    seconds = wait_document(word)
    print(f"OK Anhang der Mail in Paperless, OCR-Text enthält {word!r}")
    print(f"MESSUNG Mail bis durchsuchbar: {time.time() - t0:.0f} s (davon OCR {seconds:.0f} s)")


def imap_box(box):
    """IMAPS-Verbindung zum Belegpostfach.

    Vom Server selbst wie Paperless über 127.0.0.1 und den Port aus
    dms-sync.json (4993). Aus dem Namespace "extern" ist 127.0.0.1 dessen
    eigenes Loopback (dort lauscht nichts): dann über ADDR und den
    öffentlichen Port 993, den nftables auf 4993 umleitet.
    """
    password = json.loads(Path("/var/lib/havora/secrets/dms_mailbox.json").read_text())["password"]
    if ADDR != "127.0.0.1":
        # IMAP 993 ist seit havora-mail 0.36.0 standardmäßig nur intern
        # (exposure mail.clients): wie Paperless vom Server selbst abrufen,
        # dafür ins Netz des Hosts wechseln (root, PID 1)
        with open("/proc/1/ns/net") as ns:
            os.setns(ns.fileno(), os.CLONE_NEWNET)
    addr, port = "127.0.0.1", box["imap_port"]

    class Imap(imaplib.IMAP4_SSL):
        def _create_socket(self, timeout):
            return self.ssl_context.wrap_socket(imaplib.IMAP4._create_socket(self, timeout),
                                                server_hostname=box["imap_host"])
    conn = Imap(addr, port, ssl_context=ssl.create_default_context(cafile=ROOT_PEM))
    conn.login(box["address"], password)
    return conn


def triage_spam(box, subject, timeout=120):
    """Wartet auf die Mail; liegt sie im Spamordner, wird sie in den Posteingang verschoben.

    Gesucht wird nach dem Betreff wie in mail-e2e.py (freehold-mail); mit
    der Suche nach dem Kopf Message-ID fand der Test die Mail nicht.
    """
    t0 = time.time()
    while time.time() - t0 < timeout:
        conn = imap_box(box)
        try:
            for folder in ("INBOX", box["junk_folder"]):
                conn.select(f'"{folder}"')
                typ, data = conn.search(None, "SUBJECT", f'"{subject}"')
                ids = data[0].split() if typ == "OK" and data and data[0] else []
                if ids and folder == "INBOX":
                    return "im Posteingang"
                if ids:
                    for i in ids:
                        conn.copy(i, "INBOX")
                        conn.store(i, "+FLAGS", "\\Deleted")
                    conn.expunge()
                    return "im Spamordner, in den Posteingang verschoben wie ein Verantwortlicher"
        finally:
            conn.logout()
        time.sleep(5)
    conn = imap_box(box)
    try:
        found = []
        for folder in ("INBOX", box["junk_folder"]):
            typ, data = conn.select(f'"{folder}"')
            found.append(f"{folder}: {data[0].decode() if typ == 'OK' else typ}")
        typ, folders = conn.list()
    finally:
        conn.logout()
    fail(f"Mail {subject!r} nach {timeout} s nicht im Belegpostfach ({'; '.join(found)}; "
         f"Ordner: {[f.decode() for f in folders or []]})")


def step_spam_left(word):
    """Mail an das Belegpostfach, die im Spamordner bleibt, wird nicht übernommen."""
    box = json.loads(Path("/etc/havora/dms-sync.json").read_text())["mailbox"]
    conn = imap_box(box)
    try:
        m = email.message.EmailMessage()
        m["From"] = "spam@e2e-extern.example.net"
        m["To"] = box["address"]
        m["Subject"] = f"Spam {word}"
        m["Message-ID"] = f"<{secrets.token_hex(8)}@e2e-extern.example.net>"
        m["Date"] = email.utils.formatdate(localtime=True)
        m.set_content("Spam\n")
        m.add_attachment(make_pdf(word), maintype="application", subtype="pdf", filename=f"spam-{word}.pdf")
        conn.append(f'"{box["junk_folder"]}"', "", imaplib.Time2Internaldate(time.time() - 10 * 86400),
                    m.as_bytes())
    finally:
        conn.logout()
    done = paperless("python3", "manage.py", "mail_fetcher")
    if done.returncode != 0:
        fail(f"mail_fetcher: {done.stderr.decode()[-300:]}")
    code = ("from documents.models import Document; "
            f"print(Document.objects.filter(content__icontains={word!r}).count())")
    out = paperless("python3", "manage.py", "shell", "-v", "0", "-c", code).stdout.decode().split()
    if not out or out[-1] != "0":
        fail(f"Anhang aus dem Spamordner übernommen ({out[-1:]})")
    print("OK Mail im Spamordner (10 Tage alt, ungelesen) nicht übernommen")


def step_spam_read():
    """Verantwortlicher sichtet den Spamordner: alle Mails als gelesen markieren."""
    box = json.loads(Path("/etc/havora/dms-sync.json").read_text())["mailbox"]
    conn = imap_box(box)
    try:
        conn.select(f'"{box["junk_folder"]}"')
        typ, data = conn.search(None, "ALL")
        ids = data[0].split() if typ == "OK" and data and data[0] else []
        for i in ids:
            conn.store(i, "+FLAGS", "\\Seen")
    finally:
        conn.logout()
    print(f"OK {len(ids)} Mail(s) im Spamordner als gelesen markiert")


def step_admin_extern():
    browser = Browser()
    status, _, _ = browser.request("GET", f"https://{host('dms')}/admin/")
    if status != 403:
        fail(f"/admin von {ADDR}: HTTP {status}, erwartet 403")
    print(f"OK /admin von {ADDR}: 403")


def step_bruteforce(count="7"):
    """Falsche Passwörter an der API (Basic Auth) erzeugen „Login failed“ im Log."""
    browser = Browser()
    for i in range(int(count)):
        import base64
        auth = base64.b64encode(f"e2e-angreifer{i}:falsch-{i}".encode()).decode()
        browser.request("GET", f"https://{host('dms')}/api/documents/", headers={"Authorization": f"Basic {auth}"})
    print(f"OK {count} falsche Anmeldungen an /api/ von {ADDR}")

# --- Kalender-Feed der Vertragsfristen (ab 0.9.0) ---------------------------
CALENDAR = "/usr/share/havora/modules/dms/bin/calendar"
CALENDAR_URLS = Path("/root/e2e-calendar-urls.json")
MAKE_CONTRACT = r"""
import datetime, json, sys
from django.contrib.auth.models import User
from documents.models import CustomField, CustomFieldInstance, Document, DocumentType
word, owner = sys.argv[-2], sys.argv[-1]
doc = Document.objects.filter(content__icontains=word).order_by("id").first()
doc.document_type = DocumentType.objects.get(name="Vertrag")
doc.owner = User.objects.get(username=owner)
doc.title = "E2E Vertrag; Strom, Büro"
doc.save()
def opt(field, label):
    return next(o["id"] for o in field.extra_data["select_options"] if o["label"] == label)
f = {n: CustomField.objects.get(name=n) for n in ("Laufzeitende", "Kündigungsfrist", "Vertragsstatus", "Kündigen bis")}
end = datetime.date.today() + datetime.timedelta(days=200)
CustomFieldInstance.objects.update_or_create(document=doc, field=f["Laufzeitende"], defaults={"value_date": end})
CustomFieldInstance.objects.update_or_create(document=doc, field=f["Kündigungsfrist"], defaults={"value_select": opt(f["Kündigungsfrist"], "3 Monate")})
CustomFieldInstance.objects.update_or_create(document=doc, field=f["Vertragsstatus"], defaults={"value_select": opt(f["Vertragsstatus"], "aktiv")})
print(json.dumps({"id": doc.id}))
"""


def run_calendar(*args):
    done = subprocess.run([CALENDAR, *args], capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        fail(f"calendar {args[0]}: {done.stderr.strip()[-300:]}")
    return done.stdout


def step_calendar(word, owner, other):
    """Vertrag (Eigentümer owner) aus dem Dokument mit word; Feeds für owner und other, Abruf intern."""
    # Argumente gehen nicht durch manage.py shell -c: Kennwort und Nutzer im Code einsetzen
    code = MAKE_CONTRACT.replace('sys.argv[-2], sys.argv[-1]', f'{word!r}, {owner!r}')
    done = paperless("python3", "manage.py", "shell", "-v", "0", "-c", code)
    if done.returncode != 0:
        fail(f"Vertrag anlegen: {done.stderr.decode()[-300:]}")
    subprocess.run(["systemctl", "start", "havora-dms-contracts.service"], check=True, timeout=1800)
    urls = {}
    for user in (owner, other):
        urls[user] = next(x for x in run_calendar("issue", user).splitlines() if x.startswith("https://"))
    CALENDAR_URLS.write_text(json.dumps(urls))
    CALENDAR_URLS.chmod(0o600)
    browser = Browser()
    status, headers, data = browser.request("GET", urls[owner])
    text = data.decode()
    if status != 200 or not headers.get("content-type", "").startswith("text/calendar"):
        fail(f"Feed von {owner}: HTTP {status} {headers.get('content-type')}")
    if "SUMMARY:Kündigen bis: E2E Vertrag\\; Strom\\, Büro" not in text.replace("\r\n ", "") or "BEGIN:VALARM" not in text:
        fail(f"Feed von {owner} ohne Termin Kündigen bis: {text[:400]!r}")
    print(f"OK Feed von {owner}: Termin Kündigen bis mit Erinnerungen")
    status, _, data = browser.request("GET", urls[other])
    if status != 200 or b"BEGIN:VEVENT" in data:
        fail(f"Feed von {other}: HTTP {status}, Vertrag von {owner} sichtbar?")
    print(f"OK Feed von {other}: ohne den Vertrag von {owner} (Rechte aus Paperless)")
    bogus = urls[owner].rsplit("/", 1)[0] + "/" + secrets.token_urlsafe(32) + ".ics"
    status, _, _ = browser.request("GET", bogus)
    if status != 404:
        fail(f"unbekanntes Token: HTTP {status}, erwartet 404")
    print("OK unbekanntes Token: 404")
    tokens = [u.rsplit("/", 1)[1][:-4] for u in urls.values()]
    uid = subprocess.run(["id", "-u", "hv-proxy"], capture_output=True, text=True, check=True).stdout.strip()
    logs = subprocess.run(["journalctl", f"_UID={uid}", "--since", "-15min", "-o", "cat"],
                          capture_output=True, text=True).stdout
    logs += subprocess.run(["journalctl", "-u", "havora-dms-calendar.service", "--since", "-15min", "-o", "cat"],
                           capture_output=True, text=True).stdout
    if any(t in logs for t in tokens):
        fail("Token im Journal (Caddy oder havora-dms-calendar)")
    print("OK kein Token im Journal")
    run_calendar("revoke", other)
    status, _, _ = browser.request("GET", urls[other])
    if status != 404:
        fail(f"gesperrtes Token: HTTP {status}, erwartet 404")
    print(f"OK Token von {other} gesperrt: 404")


def step_calendar_extern(owner):
    """Feed von außen: folgt dms.web (E2E: public → 200)."""
    url = json.loads(CALENDAR_URLS.read_text())[owner]
    status, _, _ = Browser().request("GET", url)
    if status != 200:
        fail(f"Feed von {ADDR}: HTTP {status}, erwartet 200 (dms.web public)")
    print(f"OK Feed von {ADDR} (dms.web public): 200")


def step_calendar_locked(owner):
    """Feed nach Neustart wieder da (/run); nach der Sperre des AD-Kontos (Abgleich) weg."""
    url = json.loads(CALENDAR_URLS.read_text())[owner]
    subprocess.run(["systemctl", "start", "havora-dms-calendar.service"], check=True, timeout=600)
    status, _, _ = Browser().request("GET", url)
    if status != 200:
        fail(f"Feed von {owner} nach Neustart: HTTP {status}, erwartet 200")
    print(f"OK Feed von {owner} nach Neustart neu erzeugt")
    subprocess.run(["samba-tool", "user", "disable", owner], check=True, capture_output=True, timeout=120)
    subprocess.run(["systemctl", "start", "havora-dms-sync.service"], check=True, timeout=1800)
    subprocess.run(["systemctl", "start", "havora-dms-calendar.service"], check=True, timeout=600)
    status, _, _ = Browser().request("GET", url)
    if status != 404:
        fail(f"Feed nach Sperre von {owner}: HTTP {status}, erwartet 404")
    print(f"OK Feed nach Sperre von {owner}: 404")


REMINDER_SETUP = r"""
import datetime, json
from django.contrib.auth.models import Group
from guardian.shortcuts import assign_perm
from documents.models import CustomField, CustomFieldInstance, Document
doc = Document.objects.filter(title="E2E Vertrag; Strom, Büro").first()
assign_perm("change_document", Group.objects.get(name=GROUP), doc)
assign_perm("view_document", Group.objects.get(name=GROUP), doc)
today = datetime.date.today()
f = {n: CustomField.objects.get(name=n) for n in ("Laufzeitende", "Gewährleistung/Garantie bis")}
CustomFieldInstance.objects.update_or_create(document=doc, field=f["Laufzeitende"], defaults={"value_date": today + datetime.timedelta(days=95)})
other = Document.objects.exclude(id=doc.id).order_by("id").first()
CustomFieldInstance.objects.update_or_create(document=other, field=f["Gewährleistung/Garantie bis"], defaults={"value_date": today + datetime.timedelta(days=5)})
print(json.dumps({"contract": doc.id, "warranty": other.id}))
"""


def step_reminders(group, member):
    """Erinnerung an Eigentümer und Gruppe mit Bearbeitungsrecht (je Nutzer eine Mail), Gewährleistung."""
    done = paperless("python3", "manage.py", "shell", "-v", "0", "-c", REMINDER_SETUP.replace("GROUP", repr(group)))
    if done.returncode != 0:
        fail(f"Vorbereitung: {done.stderr.decode()[-300:]}")
    ids = json.loads(done.stdout.decode().strip().splitlines()[-1])
    subprocess.run(["systemctl", "start", "havora-dms-contracts.service"], check=False, timeout=1800)
    state = json.loads(Path("/var/lib/havora-dms/contracts.json").read_text())
    if state.get("mail_errors"):
        fail(f"Mailfehler: {state['mail_errors'][:3]}")
    rem = {r["document"]: r for r in state.get("reminders") or []}
    c = rem.get(ids["contract"])
    if not c or c.get("mails", 0) < 2:
        fail(f"Vertrag {ids['contract']}: Erinnerung {c} (erwartet ≥ 2 Einzelmails: Eigentümer + {group})")
    print(f"OK Vertrag: {c['mails']} Einzelmails (Eigentümer und Gruppe {group})")
    w = rem.get(ids["warranty"])
    if not w or state.get("warranties", 0) < 1:
        fail(f"Gewährleistung {ids['warranty']}: keine Erinnerung ({state.get('warranties')})")
    print(f"OK Gewährleistung: Erinnerung verschickt ({w['mails']} Mail(s))")
    tokens = json.loads(Path("/var/lib/havora-dms/calendar-tokens.json").read_text())
    if member not in tokens:
        fail(f"kein Kalender-Token für {member} beim Versand angelegt")
    print(f"OK Kalender-Token für {member} beim Versand angelegt")
    sent = json.loads(Path("/var/lib/havora-dms/contracts-sent.json").read_text())
    if not any(k.endswith(f":{member}") for k in sent) or not any(k.startswith(f"w{ids['warranty']}:") for k in sent):
        fail("Versandstand je Empfänger bzw. Gewährleistung fehlt")
    subprocess.run(["systemctl", "start", "havora-dms-contracts.service"], check=False, timeout=1800)
    again = json.loads(Path("/var/lib/havora-dms/contracts.json").read_text())
    if again.get("reminders"):
        fail(f"zweiter Lauf verschickt erneut: {again['reminders']}")
    print("OK zweiter Lauf: keine doppelten Mails")
    subprocess.run(["systemctl", "start", "havora-dms-calendar.service"], check=True, timeout=600)
    feed = Path("/run/havora-proxy/dms-calendar") / f"{tokens[member]['token']}.ics"
    if "Gewährleistung endet" not in feed.read_text():
        fail("Termin Gewährleistung fehlt im Feed")
    print("OK Feed mit Termin „Gewährleistung endet“")


def main():
    steps = {"sso": step_sso, "denied": step_denied, "password-login": step_password_login,
             "consume": step_consume, "office": step_office, "search": step_search, "mail": step_mail,
             "admin-extern": step_admin_extern, "bruteforce": step_bruteforce, "spam-left": step_spam_left, "spam-read": step_spam_read,
             "calendar": step_calendar, "calendar-extern": step_calendar_extern,
             "calendar-locked": step_calendar_locked, "reminders": step_reminders}
    if len(sys.argv) < 2 or sys.argv[1] not in steps:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)
    steps[sys.argv[1]](*sys.argv[2:])


if __name__ == "__main__":
    main()
