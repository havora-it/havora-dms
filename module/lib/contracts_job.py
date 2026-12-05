"""Fristen der Verträge in Paperless-ngx fortschreiben und erinnern (havora contracts).

Läuft im Container havora-dms-paperless über
  python3 manage.py shell -v 0 -c "exec(open('/havora/contracts_job.py').read())"
(bin/contracts per podman exec, Eingabe als JSON auf stdin), also mit
geladenem Django und den Mail-Einstellungen von Paperless (PAPERLESS_EMAIL_*,
SMTP des Moduls). Die Rechenregeln stehen in havora_contracts.py daneben.
Letzte Zeile der Ausgabe: JSON mit dem Ergebnis.

Eingabe:
  {"today": "JJJJ-MM-TT", "reminder_days": [60, 30, 7], "notify_owner": true,
   "notify_groups": [...], "notify_addresses": [...], "fallback_group": "...",
   "url": "https://dms.<domain>", "sent": ["<dok>:<frist>:<tage>", ...],
   "calendar": {"base": "https://dms.<domain>/havora-calendar/" oder "", "tokens": {nutzer: token}}}

Je Dokument vom Typ „Vertrag“ (nur Hauptdokumente, keine Versionen):
1. Verlängerung um N Monate und Laufzeitende vor heute (Status aktiv oder
   leer): Laufzeitende fortschreiben, frühere Enden als Notiz.
2. „Kündigen bis“ aus Laufzeitende und Kündigungsfrist setzen; fehlt eine
   Angabe, bleibt das Feld unverändert. Unbefristet nach dem Laufzeitende:
   Feld leeren, einmal Notiz.
3. Erinnerung per Mail, wenn eine Stufe aus reminder_days erreicht ist und
   für diese Frist noch nicht verschickt (sent). Empfänger: Eigentümer des
   Dokuments (notify_owner), Mitglieder der Gruppen notify_groups,
   notify_addresses; ohne jeden Empfänger die Mitglieder von fallback_group.
   Ab 0.9.0: Empfänger sind Eigentümer und Mitglieder der Gruppen mit
   Bearbeitungsrecht am Dokument; die globalen Empfänger nur als Rückfall.
4. Erinnerung an „Gewährleistung/Garantie bis“ an jedem Dokument mit dem
   Feld (Schlüssel w<dok>:<datum>:<stufe>), gleiche Empfänger und Stufen.
   Je Paperless-Nutzer eine eigene Mail mit seiner persönlichen Adresse des
   Kalender-Feeds (calendar.base + Token; fehlt das Token, wird es erzeugt
   und unter "tokens" zurückgegeben), notify_addresses gemeinsam in einer
   Mail ohne Token.
   Gescheiterte Mails zählen nicht als verschickt (nächster Lauf).
"""
import datetime
import json
import secrets
import sys

sys.path.insert(0, "/havora")

import havora_contracts as hc  # noqa: E402
from django.conf import settings  # noqa: E402
from django.contrib.auth.models import Group  # noqa: E402
from django.core.mail import EmailMessage  # noqa: E402
from django.db import transaction  # noqa: E402
from documents.models import CustomField, CustomFieldInstance, Document, DocumentType, Note  # noqa: E402

TYPE_NAME = "Vertrag"
NAMES = ("Vertragsnummer", "Laufzeitende", "Kündigungsfrist", "Verlängerung", "Kündigen bis", "Vertragsstatus")
DISCLAIMER = ("Hinweis: Die Frist ist aus den Angaben im Dokumentenarchiv berechnet, als Hilfe und ohne Gewähr; "
              "keine Rechtsberatung. Maßgeblich sind der Vertrag und der Zugang der Kündigung beim "
              "Vertragspartner.")


def labels(field):
    return {str(o["id"]) if isinstance(o, dict) else str(o): o["label"] if isinstance(o, dict) else str(o)
            for o in (field.extra_data or {}).get("select_options") or []}


def values(doc, fields, options):
    out = {}
    for inst in CustomFieldInstance.objects.filter(document=doc, field__in=fields.values()):
        name = next(n for n, f in fields.items() if f.id == inst.field_id)
        value = inst.value
        if fields[name].data_type == CustomField.FieldDataType.SELECT and value is not None:
            value = options[name].get(str(value))
        out[name] = value
    return out


def set_date(doc, field, value):
    CustomFieldInstance.objects.update_or_create(document=doc, field=field, defaults={"value_date": value})


def users_of(users):
    return [(u.username, u.email) for u in users if u.is_active and u.email]


def edit_groups(doc):
    """Gruppen mit Bearbeitungsrecht an diesem Dokument (Objektrechte in Paperless)."""
    from guardian.shortcuts import get_groups_with_perms
    return [g for g, perms in get_groups_with_perms(doc, attach_perms=True).items() if "change_document" in perms]


def recipients(doc, spec):
    """([(nutzer, adresse)], [zusätzliche Adressen]) für die Erinnerung.

    Zuständig sind der Eigentümer und die Mitglieder aller Gruppen mit
    Bearbeitungsrecht an diesem Dokument (aus dem AD abgeglichene Gruppen).
    Nur wenn ein Dokument weder Eigentümer noch solche Gruppen hat, gelten
    die globalen notify_groups und notify_addresses, ohne jeden Empfänger
    zuletzt die Mitglieder von fallback_group.
    """
    users = []
    groups = edit_groups(doc)
    if spec.get("notify_owner", True) and doc.owner is not None:
        users += users_of([doc.owner])
    for group in groups:
        users += users_of(group.user_set.all())
    if doc.owner is not None or groups:
        return users, []
    addresses = list(spec.get("notify_addresses") or [])
    for name in spec.get("notify_groups") or []:
        group = Group.objects.filter(name=name).first()
        if group is not None:
            users += users_of(group.user_set.all())
    if not users and not addresses and spec.get("fallback_group"):
        group = Group.objects.filter(name=spec["fallback_group"]).first()
        if group is not None:
            users += users_of(group.user_set.all())
    return users, addresses


def reminder(doc, vals, deadline, left, url, calendar=None):
    partner = doc.correspondent.name if doc.correspondent else "–"
    when = "heute" if left == 0 else ("morgen" if left == 1 else f"in {left} Tagen")
    subject = f"Kündigungsfrist {when}: {doc.title}"
    body = "\n".join([
        f"Die Kündigungsfrist des Vertrags „{doc.title}“ endet {when}, am {hc.de(deadline)}.",
        "",
        f"Vertragspartner: {partner}",
        f"Vertragsnummer:  {vals.get('Vertragsnummer') or '–'}",
        f"Laufzeitende:    {hc.de(vals.get('Laufzeitende'))}",
        f"Kündigungsfrist: {vals.get('Kündigungsfrist') or '–'}",
        f"Verlängerung:    {vals.get('Verlängerung') or '–'}",
        f"Kündigen bis:    {hc.de(deadline)}",
        "",
        f"Im Dokumentenarchiv: {url.rstrip('/')}/documents/{doc.id}/details",
        "",
        "Soll der Vertrag enden, die Kündigung so absenden, dass sie bis zu diesem Tag beim Vertragspartner "
        "eingeht, und danach im Archiv den Vertragsstatus auf „gekündigt“ setzen: Dann gibt es keine "
        "weiteren Erinnerungen.",
        "",
        *([f"Ihre Vertragsfristen im Kalender abonnieren (persönliche Adresse, nicht weitergeben): {calendar}", ""]
          if calendar else []),
        DISCLAIMER,
    ])
    return subject, body


WARRANTY = "Gewährleistung/Garantie bis"


def warranty_reminder(doc, deadline, left, url, calendar=None):
    partner = doc.correspondent.name if doc.correspondent else "–"
    when = "heute" if left == 0 else ("morgen" if left == 1 else f"in {left} Tagen")
    subject = f"Gewährleistung/Garantie endet {when}: {doc.title}"
    body = "\n".join([
        f"Die Gewährleistung bzw. Garantie zu „{doc.title}“ endet {when}, am {hc.de(deadline)}.",
        "",
        f"Verkäufer/Hersteller: {partner}",
        f"Im Dokumentenarchiv: {url.rstrip('/')}/documents/{doc.id}/details",
        "",
        "Mängel bitte vorher beim Verkäufer bzw. Hersteller melden.",
        "",
        *([f"Ihre Fristen im Kalender abonnieren (persönliche Adresse, nicht weitergeben): {calendar}", ""]
          if calendar else []),
        "Hinweis: Das Datum stammt aus den Angaben im Dokumentenarchiv, als Hilfe und ohne Gewähr; "
        "keine Rechtsberatung.",
    ])
    return subject, body


def notify(doc, spec, out, sent, tokens, deadline, left, keys, render):
    """Erinnerung an alle Zuständigen, je Nutzer eine Mail mit eigener Kalender-Adresse.

    Versandstand je Empfänger („<schlüssel>:<empfänger>“): Nach einem Teilfehler schickt der
    nächste Lauf nur die fehlenden Mails; die Stufe gilt als erledigt, wenn alle raus sind.
    """
    users, addresses = recipients(doc, spec)
    cal = spec.get("calendar") or {}
    mails = hc.plan_mails(users, addresses, tokens, cal.get("base") or "", secrets.token_urlsafe)
    entry = {"document": doc.id, "deadline": deadline.isoformat(), "days": left,
             "recipients": sum(len(m["to"]) for m in mails)}
    if not getattr(settings, "EMAIL_ENABLED", False):
        # Mail aus (weder havora-mail noch Smarthost, Entscheidung 2026-12-05):
        # kein Fehler, die Frist steht weiter im Kalender-Feed
        out["mail_off"] = out.get("mail_off", 0) + 1
        return
    if not mails:
        out["mail_errors"].append({**entry, "error": "kein Empfänger mit Mailadresse"})
        return
    failed = None
    for mail in hc.pending_mails(mails, keys, sent):
        subject, body = render(mail["calendar"])
        try:
            EmailMessage(subject=subject, body=body, to=mail["to"]).send(fail_silently=False)
        except Exception as e:  # noqa: BLE001 – Mailserver: nächster Lauf versucht es wieder
            failed = f"{type(e).__name__}: {e}"[:200]
            continue
        done = [f"{k}:{hc.recipient_id(mail)}" for k in keys]
        sent.update(done)
        out["sent"] += done
    if failed:
        out["mail_errors"].append({**entry, "error": failed})
        return
    out["reminders"].append({**entry, "mails": len(mails)})
    out["sent"] += keys


def run_warranty(spec, out, sent, tokens, today):
    """Erinnerung an „Gewährleistung/Garantie bis“ an jedem Dokument mit dem Feld (Schlüssel w<dok>)."""
    field = CustomField.objects.filter(name=WARRANTY).first()
    if field is None:
        return
    for inst in CustomFieldInstance.objects.filter(field=field, value_date__isnull=False, document__deleted_at__isnull=True).select_related(
            "document", "document__owner", "document__correspondent"):
        doc, deadline = inst.document, inst.value_date
        if doc is None or getattr(doc, "root_document_id", None):
            continue
        out["warranties"] += 1
        due = hc.due_reminder(f"w{doc.id}", deadline, today, spec.get("reminder_days") or [], sent)
        if due is None:
            continue
        left, keys = due
        notify(doc, spec, out, sent, tokens, deadline, left, keys,
               lambda cal, d=doc, dl=deadline, lf=left: warranty_reminder(d, dl, lf, spec.get("url") or "", cal))


def run(spec):
    today = datetime.date.fromisoformat(spec["today"])
    sent = set(spec.get("sent") or [])
    # Kalender-Tokens je Nutzer (bin/contracts aus calendar-tokens.json); neue gibt
    # das Ergebnis unter "tokens" zurück (nie in Ausgaben fürs Journal)
    tokens = dict((spec.get("calendar") or {}).get("tokens") or {})
    known = set(tokens)
    out = {"contracts": 0, "updated": [], "rolled": [], "open_ended": [], "problems": [], "reminders": [],
           "mail_errors": [], "mail_off": 0, "sent": [], "upcoming": 0, "warranties": 0}
    doc_type = DocumentType.objects.filter(name=TYPE_NAME).first()
    fields = {name: CustomField.objects.filter(name=name).first() for name in NAMES}
    missing = [n for n, f in fields.items() if f is None]
    if doc_type is None or missing:
        out["error"] = ("Vertragsablage fehlt (Dokumenttyp/Felder: "
                        + ", ".join(([] if doc_type else [TYPE_NAME]) + missing)
                        + "); läuft havora-dms-sync?")
        return out
    options = {n: labels(f) for n, f in fields.items()}
    docs = Document.objects.filter(document_type=doc_type, root_document__isnull=True).select_related(
        "owner", "correspondent")
    for doc in docs:
        out["contracts"] += 1
        vals = values(doc, fields, options)
        contract = {"status": vals.get("Vertragsstatus"), "end": vals.get("Laufzeitende"),
                    "notice": vals.get("Kündigungsfrist"), "renewal": vals.get("Verlängerung"),
                    "cancel_by": vals.get("Kündigen bis")}
        want = hc.plan(contract, today)
        if want["problem"]:
            out["problems"].append({"document": doc.id, "problem": want["problem"]})
        with transaction.atomic():
            if want["previous_ends"]:
                set_date(doc, fields["Laufzeitende"], want["end"])
                Note.objects.create(document=doc, user=None,
                                    note=hc.roll_note(want["previous_ends"], want["end"], contract["renewal"]))
                vals["Laufzeitende"] = want["end"]
                out["rolled"].append({"document": doc.id, "from": want["previous_ends"][0].isoformat(),
                                      "to": want["end"].isoformat()})
            if want["set_cancel_by"] and want["cancel_by"] != contract["cancel_by"]:
                set_date(doc, fields["Kündigen bis"], want["cancel_by"])
                if want["open_ended"]:
                    Note.objects.create(document=doc, user=None, note=hc.OPEN_ENDED_NOTE.format(
                        end=hc.de(want["end"]), notice=contract["notice"] or "laut Vertrag"))
                    out["open_ended"].append(doc.id)
                out["updated"].append({"document": doc.id, "cancel_by": want["cancel_by"].isoformat()
                                       if want["cancel_by"] else None})
        changed = bool(want["previous_ends"]) or (want["set_cancel_by"]
                                                  and want["cancel_by"] != contract["cancel_by"])
        if changed:
            try:
                from documents.tasks import index_document
                index_document.delay(doc.id)
            except Exception:   # noqa: BLE001 – Suchindex holt Paperless sonst beim nächsten Neuaufbau nach
                pass
        deadline = want["cancel_by"]
        if contract["status"] in hc.STATUS_INACTIVE or want["open_ended"] or deadline is None:
            continue
        if 0 <= (deadline - today).days <= 90:
            out["upcoming"] += 1
        due = hc.due_reminder(doc.id, deadline, today, spec.get("reminder_days") or [], sent)
        if due is None:
            continue
        left, keys = due
        notify(doc, spec, out, sent, tokens, deadline, left, keys,
               lambda cal, d=doc, v=vals, dl=deadline, lf=left: reminder(d, v, dl, lf, spec.get("url") or "", cal))
    run_warranty(spec, out, sent, tokens, today)
    out["tokens"] = {u: t for u, t in tokens.items() if u not in known}
    return out


print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
