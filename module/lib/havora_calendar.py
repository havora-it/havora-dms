"""Kalender-Feed der Vertragsfristen (ICS, RFC 5545), ohne Django.

Reine Funktionen für bin/calendar (Host) und die Unit-Tests: Escaping,
Zeilenfaltung, Termine „Kündigen bis“ und „Laufzeitende“, Token. Die Daten
der Verträge liefert lib/calendar_job.py aus Paperless.
"""
import datetime
import hashlib
import re
import secrets

PRODID = "-//Havora Workspace//havora-dms Vertragsfristen//DE"
# Token: 32 Byte Zufall, URL-sicher (43 Zeichen)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
DISCLAIMER = ("Die Frist ist aus den Angaben im Dokumentenarchiv berechnet, als Hilfe und ohne Gewähr; "
              "keine Rechtsberatung.")


def new_token():
    return secrets.token_urlsafe(32)


def token_ok(token):
    return bool(TOKEN_RE.match(token or ""))


def token_id(token):
    """Kurzer, nicht umkehrbarer Bezeichner eines Tokens für Ausgaben (nie das Token selbst)."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def escape(text):
    """TEXT-Wert nach RFC 5545 3.3.11: Backslash, Semikolon, Komma, Zeilenumbruch."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n"))


def fold(line):
    """Inhaltszeile auf höchstens 75 Oktette falten (RFC 5545 3.1), nie mitten im UTF-8-Zeichen."""
    out, current, size, limit = [], "", 0, 75
    for char in line:
        n = len(char.encode("utf-8"))
        if size + n > limit:
            out.append(current)
            current, size, limit = " ", 1, 75
        current += char
        size += n
    out.append(current)
    return "\r\n".join(out)


def ics_date(d):
    return d.strftime("%Y%m%d")


def ics_stamp(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def trigger(days):
    """Erinnerung um 9 Uhr, days Tage vor dem ganztägigen Termin (relativ zum Beginn 0 Uhr)."""
    hours = days * 24 - 9
    if hours <= 0:
        return f"PT{-hours}H"
    return f"-PT{hours}H"


def de(d):
    return d.strftime("%d.%m.%Y") if d else "–"


def _title(contract):
    partner = contract.get("correspondent")
    return f"{contract['title']} ({partner})" if partner else contract["title"]


def _description(contract, link, kind):
    if kind == "warranty":
        return "\n".join([f"Dokument: {contract['title']}",
                          f"Verkäufer/Hersteller: {contract.get('correspondent') or '–'}",
                          f"Gewährleistung/Garantie bis: {de(contract.get('warranty'))}", "",
                          f"Im Dokumentenarchiv: {link}", "", "Mängel vorher melden. " + DISCLAIMER])
    lines = [
        f"Vertrag: {contract['title']}",
        f"Vertragspartner: {contract.get('correspondent') or '–'}",
        f"Vertragsnummer: {contract.get('number') or '–'}",
        f"Laufzeitende: {de(contract.get('end'))}",
        f"Kündigungsfrist: {contract.get('notice') or '–'}",
        f"Verlängerung: {contract.get('renewal') or '–'}",
        f"Kündigen bis: {de(contract.get('cancel_by'))}",
        "",
        f"Im Dokumentenarchiv: {link}",
    ]
    if kind == "cancel":
        lines += ["", "Soll der Vertrag enden: Kündigung so absenden, dass sie bis zu diesem Tag eingeht, "
                  "danach im Archiv den Vertragsstatus auf „gekündigt“ setzen.", DISCLAIMER]
    return "\n".join(lines)


def event(contract, kind, day, host, url, stamp, reminder_days=()):
    """Zeilen eines ganztägigen VEVENT. kind: cancel (Kündigen bis) oder end (Laufzeitende).

    UID stabil je Vertrag, Art und Datum: Ändert sich die Frist, ist es ein
    neuer Termin, der alte verschwindet aus dem Feed.
    """
    link = f"{url.rstrip('/')}/documents/{contract['id']}/details"
    label, slug = {"cancel": ("Kündigen bis", "kuendigen-bis"), "end": ("Laufzeitende", "laufzeitende"),
                   "warranty": ("Gewährleistung endet", "gewaehrleistung")}[kind]
    summary = f"{label}: {_title(contract)}"
    lines = ["BEGIN:VEVENT",
             f"UID:havora-dms-{contract['id']}-{slug}-{ics_date(day)}@{host}",
             f"DTSTAMP:{ics_stamp(stamp)}",
             f"DTSTART;VALUE=DATE:{ics_date(day)}",
             f"DTEND;VALUE=DATE:{ics_date(day + datetime.timedelta(days=1))}",
             f"SUMMARY:{escape(summary)}",
             f"DESCRIPTION:{escape(_description(contract, link, kind))}",
             f"URL:{link}",
             "TRANSP:TRANSPARENT",
             "CLASS:PRIVATE"]
    if kind in ("cancel", "warranty"):
        for days in sorted(set(reminder_days), reverse=True):
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{escape(summary)}",
                      f"TRIGGER;RELATED=START:{trigger(days)}", "END:VALARM"]
    lines.append("END:VEVENT")
    return lines


def calendar(contracts, host, url, now, reminder_days=(), term_end=False, name="Vertragsfristen"):
    """ICS-Text (CRLF, gefaltet) für die übergebenen aktiven Verträge.

    contracts: [{"id", "title", "correspondent", "number", "end" (date|None),
                 "notice", "renewal", "cancel_by" (date|None), "warranty" (date|None), "modified" (datetime|None)}]
    DTSTAMP ist die letzte Änderung des Dokuments (sonst now): Der Feed
    ändert sich nur, wenn sich ein Vertrag ändert.
    """
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             f"X-WR-CALNAME:{escape(name)}", f"NAME:{escape(name)}",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for c in sorted(contracts, key=lambda c: c["id"]):
        stamp = c.get("modified") or now
        if c.get("cancel_by"):
            lines += event(c, "cancel", c["cancel_by"], host, url, stamp, reminder_days)
        if term_end and c.get("end") and c.get("cancel_by"):
            lines += event(c, "end", c["end"], host, url, stamp)
        if c.get("warranty"):
            lines += event(c, "warranty", c["warranty"], host, url, stamp, reminder_days)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)


def contract_from_json(data):
    """Vertrag aus der Ausgabe von calendar_job.py (Daten als ISO-Text)."""
    out = dict(data)
    for key in ("end", "cancel_by", "warranty"):
        out[key] = datetime.date.fromisoformat(data[key]) if data.get(key) else None
    out["modified"] = datetime.datetime.fromisoformat(data["modified"]) if data.get("modified") else None
    return out
