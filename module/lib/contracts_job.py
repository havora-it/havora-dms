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
   "url": "https://dms.<domain>", "sent": ["<dok>:<frist>:<tage>", ...]}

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
   Gescheiterte Mails zählen nicht als verschickt (nächster Lauf).
"""
import datetime
import json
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


def emails_of(users):
    return [u.email for u in users if u.is_active and u.email]


def recipients(doc, spec):
    found = []
    if spec.get("notify_owner", True) and doc.owner is not None:
        found += emails_of([doc.owner])
    for name in spec.get("notify_groups") or []:
        group = Group.objects.filter(name=name).first()
        if group is not None:
            found += emails_of(group.user_set.all())
    found += list(spec.get("notify_addresses") or [])
    if not found and spec.get("fallback_group"):
        group = Group.objects.filter(name=spec["fallback_group"]).first()
        if group is not None:
            found += emails_of(group.user_set.all())
    return sorted({a.strip().lower() for a in found if a and "@" in a})


def reminder(doc, vals, deadline, left, url):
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
        DISCLAIMER,
    ])
    return subject, body


def run(spec):
    today = datetime.date.fromisoformat(spec["today"])
    sent = set(spec.get("sent") or [])
    out = {"contracts": 0, "updated": [], "rolled": [], "open_ended": [], "problems": [], "reminders": [],
           "mail_errors": [], "sent": [], "upcoming": 0}
    doc_type = DocumentType.objects.filter(name=TYPE_NAME).first()
    fields = {name: CustomField.objects.filter(name=name).first() for name in NAMES}
    missing = [n for n, f in fields.items() if f is None]
    if doc_type is None or missing:
        out["error"] = ("Vertragsablage fehlt (Dokumenttyp/Felder: "
                        + ", ".join(([] if doc_type else [TYPE_NAME]) + missing)
                        + "); läuft havora-dms-sync?")
        return out
    options = {n: labels(f) for n, f in fields.items()}
    mail_ok = bool(getattr(settings, "EMAIL_ENABLED", False))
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
        to = recipients(doc, spec)
        entry = {"document": doc.id, "deadline": deadline.isoformat(), "days": left, "recipients": len(to)}
        if not mail_ok:
            out["mail_errors"].append({**entry, "error": "kein SMTP in Paperless (PAPERLESS_EMAIL_HOST)"})
            continue
        if not to:
            out["mail_errors"].append({**entry, "error": "kein Empfänger mit Mailadresse"})
            continue
        subject, body = reminder(doc, vals, deadline, left, spec.get("url") or "")
        try:
            EmailMessage(subject=subject, body=body, to=to).send(fail_silently=False)
        except Exception as e:  # noqa: BLE001 – Mailserver: nächster Lauf versucht es wieder
            out["mail_errors"].append({**entry, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        out["reminders"].append(entry)
        out["sent"] += keys
    return out


print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
