"""Fristen der Verträge im Dokumentenarchiv (havora contracts), ohne Django.

Reine Rechenfunktionen: Sie laufen im Container von Paperless
(lib/contracts_job.py importiert sie) und in den Unit-Tests auf dem Host.

Die Berechnung ist eine Hilfe, keine Rechtsberatung: Maßgeblich sind der
Vertrag und der Zugang der Kündigung beim Vertragspartner. Sie bildet die
üblichen Klauseln ab (Frist in Monaten, wahlweise zum Monats- oder
Quartalsende; Verlängerung um feste Monate oder auf unbestimmte Zeit).

Regeln:
- Rückwärtsrechnung in Monaten wie §§ 187, 188 BGB: Ende minus N Monate,
  gleicher Tag; gibt es den Tag nicht, der letzte Tag des Monats. Ist das
  Ende der letzte Tag eines Monats, ist auch der Stichtag ein Monatsletzter
  (3 Monate zum 30.06. → bis 31.03.).
- „zum Monatsende“ bzw. „zum Quartalsende“: Die Kündigung muss zu einem
  Monats- bzw. Quartalsende wirken, das nicht nach dem Laufzeitende liegt.
  Endet die Laufzeit mitten im Monat, zählt das Monatsende davor.
- Verlängerung „um N Monate“: Ist das Laufzeitende vorbei (vor heute), wird
  es um N Monate fortgeschrieben, so oft wie nötig.
- Verlängerung „unbefristet“: Nach dem Laufzeitende läuft der Vertrag auf
  unbestimmte Zeit und ist jederzeit mit der Frist kündbar; es gibt keinen
  festen Stichtag mehr („Kündigen bis“ bleibt leer, keine Erinnerung).
"""
import calendar
import datetime
import re

STATUS_INACTIVE = ("Entwurf", "Freigabe", "gekündigt", "beendet")
# Höchstzahl der Fortschreibungen in einem Lauf (Schutz vor Endlosschleifen
# bei unsinnigen Daten, z. B. Laufzeitende im Jahr 1)
MAX_ROLLS = 1200

_NOTICE = re.compile(r"^\s*(\d{1,3})\s+(Monat|Monate|Woche|Wochen)(?:\s+zum\s+(Monatsende|Quartalsende))?\s*$",
                     re.IGNORECASE)
_RENEWAL = re.compile(r"^\s*um\s+(\d{1,3})\s+(Monat|Monate)\s*$", re.IGNORECASE)


class Notice:
    """Kündigungsfrist: Anzahl, Einheit (months/weeks), Stichtag (None, month, quarter)."""

    def __init__(self, count, unit, anchor):
        self.count, self.unit, self.anchor = count, unit, anchor

    def __eq__(self, other):
        return isinstance(other, Notice) and (self.count, self.unit, self.anchor) == (
            other.count, other.unit, other.anchor)

    def __repr__(self):
        return f"Notice({self.count}, {self.unit!r}, {self.anchor!r})"


def parse_notice(label):
    """Notice aus einer Option wie „3 Monate zum Quartalsende“; None, wenn unbekannt."""
    m = _NOTICE.match(label or "")
    if not m:
        return None
    unit = "weeks" if m.group(2).lower().startswith("woche") else "months"
    anchor = {None: None, "monatsende": "month", "quartalsende": "quarter"}[(m.group(3) or "").lower() or None]
    return Notice(int(m.group(1)), unit, anchor)


def parse_renewal(label):
    """Verlängerung: 0 (keine), Monate (int), "indefinite" (unbefristet) oder None (unbekannt/leer)."""
    text = (label or "").strip().lower()
    if text == "keine":
        return 0
    if text == "unbefristet":
        return "indefinite"
    m = _RENEWAL.match(text)
    return int(m.group(1)) if m else None


def last_day(year, month):
    return calendar.monthrange(year, month)[1]


def is_month_end(d):
    return d.day == last_day(d.year, d.month)


def add_months(d, months):
    """d plus months (auch negativ). Monatsletzter bleibt Monatsletzter; fehlender Tag → Monatsletzter."""
    total = d.year * 12 + (d.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    if is_month_end(d):
        return datetime.date(year, month, last_day(year, month))
    return datetime.date(year, month, min(d.day, last_day(year, month)))


def month_end_on_or_before(d):
    if is_month_end(d):
        return d
    return d.replace(day=1) - datetime.timedelta(days=1)


def quarter_end_on_or_before(d):
    """Letztes Quartalsende (31.03., 30.06., 30.09., 31.12.) am oder vor d."""
    month = d.month - (d.month - 1) % 3 + 2      # letzter Monat des Quartals von d
    end = datetime.date(d.year, month, last_day(d.year, month))
    if end <= d:
        return end
    month -= 3
    if month <= 0:
        return datetime.date(d.year - 1, 12, 31)
    return datetime.date(d.year, month, last_day(d.year, month))


def effective_end(end, notice):
    """Tag, zu dem die Kündigung wirken muss, damit der Vertrag spätestens am Laufzeitende endet."""
    if notice.anchor == "month":
        return month_end_on_or_before(end)
    if notice.anchor == "quarter":
        return quarter_end_on_or_before(end)
    return end


def cancel_by(end, notice):
    """Letzter Tag, an dem die Kündigung beim Vertragspartner eingehen muss."""
    target = effective_end(end, notice)
    if notice.unit == "weeks":
        return target - datetime.timedelta(weeks=notice.count)
    return add_months(target, -notice.count)


def roll_forward(end, months, today):
    """Laufzeitende fortschreiben, bis es nicht mehr vor heute liegt: (neues Ende, [frühere Enden])."""
    if not months or months <= 0:
        return end, []
    previous = []
    while end < today and len(previous) < MAX_ROLLS:
        previous.append(end)
        end = add_months(end, months)
    return end, previous


def plan(contract, today):
    """Soll-Zustand eines Vertrags.

    contract: {"status", "end" (date|None), "notice" (Optionstext|None),
               "renewal" (Optionstext|None), "cancel_by" (date|None)}
    Rückgabe: {"end": date|None, "previous_ends": [...], "cancel_by": date|None,
               "set_cancel_by": bool, "open_ended": bool, "problem": str|None}
    set_cancel_by False heißt: „Kündigen bis“ nicht anfassen (Angaben fehlen).
    """
    status = contract.get("status")
    end = contract.get("end")
    result = {"end": end, "previous_ends": [], "cancel_by": contract.get("cancel_by"), "set_cancel_by": False,
              "open_ended": False, "problem": None}
    if status == "beendet" or end is None:
        return result
    notice_label = contract.get("notice")
    renewal_label = contract.get("renewal")
    notice = parse_notice(notice_label) if notice_label else None
    renewal = parse_renewal(renewal_label) if renewal_label else None
    if notice_label and notice is None:
        result["problem"] = f"Kündigungsfrist {notice_label!r} nicht auswertbar"
    if renewal_label and renewal is None:
        result["problem"] = f"Verlängerung {renewal_label!r} nicht auswertbar"
    active = status not in STATUS_INACTIVE
    if active and isinstance(renewal, int) and renewal > 0 and end < today:
        end, result["previous_ends"] = roll_forward(end, renewal, today)
        result["end"] = end
    if active and renewal == "indefinite" and end < today:
        # Unbestimmte Zeit: jederzeit mit Frist kündbar, kein fester Stichtag
        result.update(open_ended=True, cancel_by=None, set_cancel_by=True)
        return result
    if notice is not None:
        result["cancel_by"] = cancel_by(end, notice)
        result["set_cancel_by"] = True
    return result


def reminder_key(doc_id, deadline, days):
    return f"{doc_id}:{deadline.isoformat()}:{days}"


def due_reminder(doc_id, deadline, today, reminder_days, sent):
    """(Tage bis zur Frist, [fällige Schlüssel]) oder None.

    Fällig sind alle Stufen (z. B. 60/30/7 Tage), deren Tag erreicht ist und
    die für diese Frist noch nicht verschickt wurden. Es geht höchstens eine
    Mail je Vertrag und Lauf hinaus; mit ihr gelten alle erreichten Stufen
    als erledigt (beim ersten Lauf 5 Tage vor der Frist also eine Mail statt
    drei). Eine vergangene Frist erinnert nicht mehr.
    """
    if deadline is None or not reminder_days:
        return None
    left = (deadline - today).days
    if left < 0:
        return None
    reached = [d for d in sorted(set(reminder_days)) if left <= d]
    keys = [reminder_key(doc_id, deadline, d) for d in reached]
    if not keys or all(k in sent for k in keys):
        return None
    return left, keys


def prune_sent(sent, today, keep_days=30):
    """Schlüssel vergangener Fristen (älter als keep_days) verwerfen."""
    limit = today - datetime.timedelta(days=keep_days)
    kept = []
    for key in sent:
        try:
            deadline = datetime.date.fromisoformat(key.split(":")[1])
        except (IndexError, ValueError):
            continue
        if deadline >= limit:
            kept.append(key)
    return sorted(set(kept))


def de(d):
    """Datum als TT.MM.JJJJ."""
    return d.strftime("%d.%m.%Y") if d else "–"


def roll_note(previous, new_end, renewal_label):
    chain = " → ".join(de(d) for d in [*previous, new_end])
    return (f"Laufzeitende automatisch fortgeschrieben ({renewal_label}): {chain}. "
            f"Bisheriges Laufzeitende: {de(previous[0])}. (havora contracts)")


OPEN_ENDED_NOTE = ("Laufzeitende {end} überschritten, Verlängerung unbefristet: Der Vertrag läuft auf "
                   "unbestimmte Zeit und ist jederzeit mit der Kündigungsfrist ({notice}) kündbar. "
                   "„Kündigen bis“ geleert, keine Erinnerung mehr. (havora contracts)")


def plan_mails(users, addresses, tokens, calendar_base, new_token):
    """Erinnerungsmails eines Vertrags: eine Mail je Paperless-Nutzer, eine an die übrigen Adressen.

    users: [(nutzername, mailadresse)] (Eigentümer, Gruppenmitglieder, Rückfallgruppe),
    addresses: zusätzliche Adressen (notify_addresses), tokens: {nutzer: token} (wird
    ergänzt), calendar_base: "https://dms.<domain>/havora-calendar/" oder "" (Feed aus),
    new_token: Funktion für ein neues Token.
    Rückgabe: [{"to": [adresse], "user": nutzer|None, "calendar": url|None}].
    Nur Mails an genau einen Nutzer tragen dessen persönliche Kalender-Adresse; Adressen
    aus notify_addresses bekommen nie ein Token (auch wenn sie einem Nutzer gehören,
    der schon eine eigene Mail bekommt, fallen sie weg).
    """
    mails, seen = [], set()
    for name, address in sorted(users, key=lambda u: u[0].lower()):
        address = (address or "").strip().lower()
        if not address or "@" not in address or address in seen:
            continue
        seen.add(address)
        url = None
        if calendar_base:
            if name not in tokens:
                tokens[name] = new_token()
            url = f"{calendar_base}{tokens[name]}.ics"
        mails.append({"to": [address], "user": name, "calendar": url})
    rest = sorted({a.strip().lower() for a in addresses if a and "@" in a} - seen)
    if rest:
        mails.append({"to": rest, "user": None, "calendar": None})
    return mails


def recipient_id(mail):
    """Kennung eines Empfängers für den Versandstand: Nutzername bzw. die Adressen der Sammelmail."""
    return mail["user"] if mail.get("user") else "@" + ",".join(mail["to"])


def pending_mails(mails, keys, sent):
    """Mails, die für die fälligen Stufen keys noch fehlen (Versandstand je Empfänger)."""
    return [m for m in mails if not all(f"{k}:{recipient_id(m)}" in sent for k in keys)]
