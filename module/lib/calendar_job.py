"""Verträge je Nutzer für den Kalender-Feed lesen (bin/calendar).

Läuft im Container havora-dms-paperless über
  python3 manage.py shell -v 0 -c "exec(open('/havora/calendar_job.py').read())"
(bin/calendar per podman exec, Eingabe als JSON auf stdin). Ändert nichts.
Letzte Zeile der Ausgabe: JSON.

Eingabe:  {"users": ["nutzername", ...]}
Ausgabe:  {"contracts": {"<id>": {...}}, "visible": {"nutzer": [ids]},
           "inactive": [nutzer], "unknown": [nutzer]}

Aktiv heißt: Dokumenttyp „Vertrag“, Hauptdokument, Vertragsstatus nicht
Entwurf, Freigabe, gekündigt oder beendet, „Kündigen bis“ gesetzt (das
schreibt havora contracts). Dazu jedes Dokument mit „Gewährleistung/Garantie
bis“ (beliebiger Typ, z. B. Kaufbeleg). Sichtbar heißt: wie in Paperless (Eigentümer,
ohne Eigentümer, Recht „view“ für den Nutzer oder seine Gruppen;
Superuser alles). Deaktivierte Nutzer (z. B. gesperrtes AD-Konto, Abgleich)
bekommen keinen Feed.
"""
import json
import sys

sys.path.insert(0, "/havora")

import havora_contracts as hc  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from documents.models import CustomField, CustomFieldInstance, Document, DocumentType  # noqa: E402

TYPE_NAME = "Vertrag"
WARRANTY = "Gewährleistung/Garantie bis"
NAMES = ("Vertragsnummer", "Laufzeitende", "Kündigungsfrist", "Verlängerung", "Kündigen bis", "Vertragsstatus")


def labels(field):
    return {str(o["id"]) if isinstance(o, dict) else str(o): o["label"] if isinstance(o, dict) else str(o)
            for o in (field.extra_data or {}).get("select_options") or []}


def visible_ids(user, ids):
    if user.is_superuser:
        return sorted(ids)
    from documents import permissions
    if hasattr(permissions, "permitted_document_ids"):
        # Paperless ab 3.x: get_objects_for_user_owner_aware gibt es nicht mehr;
        # Versionen folgen dem Hauptdokument, Papierkorb bleibt außen vor
        allowed = permissions.permitted_document_ids(user, perm="view_document")
        return sorted(set(Document.objects.filter(id__in=ids).filter(id__in=allowed).values_list("id", flat=True)))
    allowed = permissions.get_objects_for_user_owner_aware(user, "documents.view_document", Document)
    return sorted(set(allowed.filter(id__in=ids).values_list("id", flat=True)))


def run(spec):
    out = {"contracts": {}, "visible": {}, "inactive": [], "unknown": []}
    doc_type = DocumentType.objects.filter(name=TYPE_NAME).first()
    fields = {name: CustomField.objects.filter(name=name).first() for name in NAMES}
    missing = [n for n, f in fields.items() if f is None]
    if doc_type is None or missing:
        out["error"] = ("Vertragsablage fehlt (Dokumenttyp/Felder: "
                        + ", ".join(([] if doc_type else [TYPE_NAME]) + missing) + "); läuft havora-dms-sync?")
        return out
    by_id = {f.id: n for n, f in fields.items()}
    options = {n: labels(f) for n, f in fields.items()}
    docs = Document.objects.filter(document_type=doc_type, root_document__isnull=True).select_related(
        "correspondent")
    for doc in docs:
        vals = {}
        for inst in CustomFieldInstance.objects.filter(document=doc, field__in=fields.values()):
            name = by_id[inst.field_id]
            value = inst.value
            if fields[name].data_type == CustomField.FieldDataType.SELECT and value is not None:
                value = options[name].get(str(value))
            vals[name] = value
        if vals.get("Vertragsstatus") in hc.STATUS_INACTIVE or not vals.get("Kündigen bis"):
            continue
        out["contracts"][str(doc.id)] = {
            "id": doc.id, "title": doc.title,
            "correspondent": doc.correspondent.name if doc.correspondent else None,
            "number": vals.get("Vertragsnummer"),
            "end": vals["Laufzeitende"].isoformat() if vals.get("Laufzeitende") else None,
            "notice": vals.get("Kündigungsfrist"), "renewal": vals.get("Verlängerung"),
            "cancel_by": vals["Kündigen bis"].isoformat(),
            "modified": doc.modified.isoformat() if doc.modified else None}
    # Gewährleistung/Garantie an jedem Dokument mit dem Feld (ab 0.9.0)
    warranty = CustomField.objects.filter(name=WARRANTY).first()
    if warranty is not None:
        for inst in CustomFieldInstance.objects.filter(
                field=warranty, value_date__isnull=False, document__deleted_at__isnull=True,
                document__root_document__isnull=True).select_related("document", "document__correspondent"):
            doc = inst.document
            entry = out["contracts"].setdefault(str(doc.id), {
                "id": doc.id, "title": doc.title,
                "correspondent": doc.correspondent.name if doc.correspondent else None,
                "cancel_by": None, "modified": doc.modified.isoformat() if doc.modified else None})
            entry["warranty"] = inst.value_date.isoformat()
    ids = [int(i) for i in out["contracts"]]
    for name in spec.get("users") or []:
        user = User.objects.filter(username=name).first()
        if user is None:
            out["unknown"].append(name)
        elif not user.is_active:
            out["inactive"].append(name)
        else:
            out["visible"][name] = visible_ids(user, ids)
    return out


print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
