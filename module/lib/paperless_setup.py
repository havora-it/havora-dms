"""Gruppen, Rechte und Belegpostfach in Paperless-ngx einrichten.

Läuft im Container havora-dms-paperless über
  python3 manage.py shell -c "exec(open('/havora/paperless_setup.py').read())"
(bin/sync per podman exec, Eingabe als JSON auf stdin), also mit geladenem
Django. Idempotent: legt fehlende Gruppen und Rechte an, gleicht das
Mailkonto des Belegpostfachs und seine Regel ab. Letzte Zeile der Ausgabe:
JSON mit dem Ergebnis.

Eingabe:
  {"user_groups": [...], "admin_group": "...",
   "mailbox": null | {"address", "imap_host", "imap_port", "password", "keyword"},
   "disabled_accounts": [{"username", "email"}],   gesperrte AD-Konten
   "reactivate": [{"user", "ad"}]}                  von uns gesperrt, AD wieder frei

Gesperrte AD-Konten (ADR 0034, A7/A8): Nutzer mit gleichem Nutzernamen
(ohne Groß/Klein) oder gleicher Mailadresse werden inaktiv, API-Tokens und
Sitzungen gelöscht. Ausgabe "locked" nennt nur die, die dieser Lauf
deaktiviert hat (bin/sync merkt sie sich), "revoked" Anzahlen je Nutzer.

Vertragsablage (ab 0.8.0, Entscheidung 11.11.2026): Dokumenttyp „Vertrag“,
Custom Fields der Laufzeit (Vertragsnummer, Vertragsbeginn, Laufzeitende,
Kündigungsfrist, Verlängerung, Kündigen bis, Vertragsstatus) und die
gespeicherte Ansicht „Verträge, Kündigen bis < 90 Tage“ (ohne Eigentümer,
damit für alle sichtbar). havora-sign nutzt dieselben Felder und legt sie
nicht selbst an; seine Signaturfelder bleiben bei ihm. Namen und
Optionstexte sind die Schnittstelle (die Brücke von havora-sign und
bin/contracts suchen Optionen über den Text, nicht über die ID). Fehlende
Optionen werden ergänzt, vorhandene nie gelöscht. Option-IDs sind höchstens
16 Zeichen lang (value_select ist varchar(16)); längere IDs (frühe Fassung
von havora-sign) kann kein Dokument tragen und werden ersetzt.

Rechte der Nutzergruppen: ansehen, hochladen, Metadaten bearbeiten, Notizen,
gespeicherte Ansichten und Freigaben, aber keine Dokumente, Tags,
Korrespondenten oder Notizen löschen (Belege bleiben; löschen dürfen nur
Superuser aus admin_group, Papierkorb mit Frist). Die Admin-Gruppe bekommt
alle Rechte; Superuser wird sie über PAPERLESS_SOCIAL_ACCOUNT_SYNC_SUPERUSER_GROUP.
"""
import json
import sys

from django.contrib.auth.models import Group, Permission, User
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from documents.models import CustomField, DocumentType, SavedView, SavedViewFilterRule
from paperless_mail.models import MailAccount, MailRule

# Rechte (app_label, codename) der Nutzergruppen
VIEW_ADD_CHANGE = ["document", "tag", "correspondent", "documenttype", "storagepath", "customfield",
                   "customfieldinstance", "note"]
OWN_OBJECTS = ["savedview", "savedviewfilterrule", "sharelink", "sharelinkbundle", "uisettings"]
USER_PERMISSIONS = (
    [("documents", f"{action}_{model}") for model in VIEW_ADD_CHANGE for action in ("view", "add", "change")]
    + [("documents", f"{action}_{model}") for model in OWN_OBJECTS
       for action in ("view", "add", "change", "delete")]
    + [("documents", "view_paperlesstask"), ("documents", "change_paperlesstask"),
       ("documents", "view_documentbarcode"),
       # Verlauf eines Dokuments (Änderungsprotokoll)
       ("auditlog", "view_logentry"),
       # Nutzer und Gruppen für Eigentümer und Freigaben
       ("auth", "view_user"), ("auth", "view_group")])

ACCOUNT_NAME = "Belegpostfach (Havora)"
RULE_NAME = "Belegpostfach: Anhänge übernehmen"
# Name der Spamordner-Regel einer früheren Fassung (wird entfernt)
RULE_SPAM_NAME = "Belegpostfach: Anhänge aus dem Spamordner (zur Prüfung)"


# Vertragsablage: Name, Typ, Optionen (Text, ID ≤ 16 Zeichen)
CONTRACT_TYPE = "Vertrag"
STRING, DATE, SELECT = (CustomField.FieldDataType.STRING, CustomField.FieldDataType.DATE,
                        CustomField.FieldDataType.SELECT)
CONTRACT_FIELDS = [
    ("Vertragsnummer", STRING, None),
    ("Vertragsbeginn", DATE, None),
    ("Laufzeitende", DATE, None),
    ("Kündigungsfrist", SELECT, [("1 Monat", "1m"), ("1 Monat zum Monatsende", "1m-me"), ("3 Monate", "3m"),
                                 ("3 Monate zum Monatsende", "3m-me"), ("3 Monate zum Quartalsende", "3m-qe"),
                                 ("6 Monate", "6m"), ("6 Monate zum Monatsende", "6m-me"), ("12 Monate", "12m")]),
    ("Verlängerung", SELECT, [("keine", "keine"), ("um 1 Monat", "um-1m"), ("um 12 Monate", "um-12m"),
                              ("um 24 Monate", "um-24m"), ("unbefristet", "unbefristet")]),
    ("Kündigen bis", DATE, None),
    ("Vertragsstatus", SELECT, [("Entwurf", "entwurf"), ("Freigabe", "freigabe"), ("aktiv", "aktiv"),
                                ("gekündigt", "gekuendigt"), ("beendet", "beendet")]),
    # Ab 0.9.0: an jedem Dokument nutzbar (Vertrag, Rechnung, Kaufbeleg); Erinnerung
    # und Termin im Kalender-Feed (havora contracts, bin/calendar)
    ("Gewährleistung/Garantie bis", DATE, None),
]
CONTRACT_VIEW = "Verträge, Kündigen bis < 90 Tage"
OPTION_ID_MAX = 16


def permissions(pairs):
    found = {(p.content_type.app_label, p.codename): p
             for p in Permission.objects.select_related("content_type")}
    missing = sorted(f"{a}.{c}" for a, c in pairs if (a, c) not in found)
    return [found[pair] for pair in pairs if pair in found], missing


def ensure_group(name, perms):
    group, created = Group.objects.get_or_create(name=name)
    current = set(group.permissions.all())
    wanted = set(perms)
    if current != wanted:
        group.permissions.set(wanted)
        return "neu" if created else "Rechte angepasst"
    return "neu" if created else "unverändert"


def ensure_mailbox(box):
    changes = []
    account = MailAccount.objects.filter(name=ACCOUNT_NAME).first()
    wanted = {"imap_server": box["imap_host"], "imap_port": box["imap_port"],
              "imap_security": MailAccount.ImapSecurity.SSL, "username": box["address"],
              "password": box["password"], "is_token": False, "character_set": "UTF-8",
              "account_type": MailAccount.MailAccountType.IMAP}
    if account is None:
        account = MailAccount.objects.create(name=ACCOUNT_NAME, **wanted)
        changes.append("Mailkonto neu")
    else:
        differ = [k for k, v in wanted.items() if getattr(account, k) != v]
        if differ:
            for k in differ:
                setattr(account, k, wanted[k])
            account.save()
            changes.append("Mailkonto angepasst (" + ", ".join(sorted(differ)) + ")")
    # Nur der Posteingang. Der Spamordner wird nicht übernommen (Thorsten,
    # 2026-11-02): ihn prüft ein verantwortlicher Nutzer, havora status
    # warnt bei ungesichteten Mails. Die Regel früherer Fassungen entfällt
    deleted, _ = MailRule.objects.filter(account=account, name=RULE_SPAM_NAME).delete()
    if deleted:
        changes.append("Regel Spamordner entfernt")
    rules = [(RULE_NAME, "INBOX", 0, None)]
    for name, folder, order, _tag in rules:
        rule_wanted = {"folder": folder, "maximum_age": 30, "order": order,
                       "consumption_scope": MailRule.ConsumptionScope.ATTACHMENTS_ONLY,
                       "attachment_type": MailRule.AttachmentProcessing.ATTACHMENTS_ONLY,
                       # Mail bleibt im Postfach (Nachweis des Eingangs), nur
                       # mit einem IMAP-Schlüsselwort markiert, damit sie
                       # nicht zweimal übernommen wird
                       "action": MailRule.MailAction.TAG, "action_parameter": box["keyword"],
                       "assign_title_from": MailRule.TitleSource.FROM_FILENAME,
                       "assign_correspondent_from": MailRule.CorrespondentSource.FROM_NOTHING,
                       "enabled": True}
        rule = MailRule.objects.filter(account=account, name=name).first()
        if rule is None:
            rule = MailRule.objects.create(account=account, name=name, **rule_wanted)
            changes.append(f"Regel {folder} neu")
        else:
            differ = [k for k, v in rule_wanted.items() if getattr(rule, k) != v]
            if differ:
                for k in differ:
                    setattr(rule, k, rule_wanted[k])
                rule.save()
                changes.append(f"Regel {folder} angepasst (" + ", ".join(sorted(differ)) + ")")
    return changes or ["unverändert"]


def select_options(field, wanted):
    """Optionen abgleichen; Liste der Änderungen. Format {"id", "label"} (Paperless >= 2.15)."""
    extra = dict(field.extra_data or {})
    opts = [dict(o) if isinstance(o, dict) else {"id": str(o), "label": str(o)}
            for o in extra.get("select_options") or []]
    changes = []
    ids = {o["id"] for o in opts}
    by_label = {o["label"]: o for o in opts}
    for label, option_id in wanted:
        current = by_label.get(label)
        if current is None:
            if option_id in ids:
                option_id = f"hv-{len(opts)}"
            opts.append({"id": option_id, "label": label})
            ids.add(option_id)
            changes.append(f"Option {label} neu")
        elif len(str(current["id"])) > OPTION_ID_MAX and option_id not in ids:
            current["id"] = option_id
            ids.add(option_id)
            changes.append(f"Option {label}: ID gekürzt")
    if changes or extra.get("select_options") != opts:
        extra["select_options"] = opts
        field.extra_data = extra
        field.save(update_fields=["extra_data"])
    return changes


def ensure_contracts():
    """Dokumenttyp, Felder und Ansicht der Vertragsablage; Ergebnis mit IDs."""
    changes = []
    doc_type, created = DocumentType.objects.get_or_create(name=CONTRACT_TYPE, defaults={"matching_algorithm": 0})
    if created:
        changes.append(f"Dokumenttyp {CONTRACT_TYPE} neu")
    fields = {}
    for name, kind, options in CONTRACT_FIELDS:
        field, created = CustomField.objects.get_or_create(
            name=name, defaults={"data_type": kind, "extra_data": {"select_options": []} if options else {}})
        if field.data_type != kind:
            changes.append(f"Feld {name}: Typ {field.data_type} statt {kind}, nicht verändert")
            continue
        if created:
            changes.append(f"Feld {name} neu")
        if options:
            changes += [f"{name}: {c}" for c in select_options(field, options)]
        fields[name] = field.id
    view = SavedView.objects.filter(name=CONTRACT_VIEW, owner=None).first()
    if view is None and "Kündigen bis" in fields:
        deadline = fields["Kündigen bis"]
        display = ["title", "correspondent"] + [f"custom_field_{fields[n]}" for n in
                                                ("Vertragsnummer", "Laufzeitende", "Kündigen bis",
                                                 "Vertragsstatus") if n in fields]
        view = SavedView.objects.create(name=CONTRACT_VIEW, owner=None, sort_field=f"custom_field_{deadline}",
                                        sort_reverse=False, display_fields=display)
        # 4: Dokumenttyp ist; 42: Abfrage über Custom Fields (relative Daten
        # wertet Paperless bei jedem Aufruf aus, „today“/„in 90 days“)
        SavedViewFilterRule.objects.create(saved_view=view, rule_type=4, value=str(doc_type.id))
        SavedViewFilterRule.objects.create(saved_view=view, rule_type=42,
                                           value=json.dumps([deadline, "range", ["today", "in 90 days"]]))
        changes.append("Ansicht neu")
    return {"changes": changes or ["unverändert"], "document_type": doc_type.id, "fields": fields,
            "view": view.id if view else None}


def remove_mailbox():
    deleted, _ = MailAccount.objects.filter(name=ACCOUNT_NAME).delete()
    return ["Mailkonto entfernt"] if deleted else []


def sessions_of(user_ids):
    """Offene Sitzungen (Datenbank-Backend) der Nutzer mit diesen IDs."""
    wanted = {str(i) for i in user_ids}
    found = []
    for session in Session.objects.filter(expire_date__gte=timezone.now()):
        try:
            data = session.get_decoded()
        except Exception:   # noqa: BLE001 – unlesbare Sitzung: übergehen
            continue
        if str(data.get("_auth_user_id")) in wanted:
            found.append(session)
    return found


def tokens_of(user):
    try:
        from rest_framework.authtoken.models import Token
    except ImportError:
        return []
    return list(Token.objects.filter(user=user))


def matching_users(account):
    users = list(User.objects.filter(username__iexact=account["username"]))
    if account.get("email"):
        users += [u for u in User.objects.filter(email__iexact=account["email"]) if u not in users]
    return users


def lock_disabled(accounts):
    """Nutzer gesperrter AD-Konten inaktiv, Tokens und Sitzungen weg."""
    locked, revoked = [], {}
    for account in accounts:
        for user in matching_users(account):
            tokens = tokens_of(user)
            sessions = sessions_of([user.pk])
            for obj in tokens + sessions:
                obj.delete()
            if user.is_active:
                user.is_active = False
                user.save(update_fields=["is_active"])
                locked.append({"user": user.username, "ad": account["username"]})
            if tokens or sessions:
                revoked[user.username] = {"tokens": len(tokens), "sessions": len(sessions)}
    return locked, revoked


def reactivate(entries):
    back = []
    for entry in entries:
        user = User.objects.filter(username=entry["user"]).first()
        if user is not None and not user.is_active:
            user.is_active = True
            user.save(update_fields=["is_active"])
        back.append({"user": entry["user"], "ad": entry["ad"]})
    return back


def main():
    spec = json.load(sys.stdin)
    result = {"groups": {}, "mailbox": None, "missing_permissions": [], "locked": [], "revoked": {},
              "reactivated": [], "contracts": None}
    user_perms, missing = permissions(USER_PERMISSIONS)
    result["missing_permissions"] = missing
    all_perms = list(Permission.objects.all())
    with transaction.atomic():
        for name in spec["user_groups"]:
            if name != spec["admin_group"]:
                result["groups"][name] = ensure_group(name, user_perms)
        result["groups"][spec["admin_group"]] = ensure_group(spec["admin_group"], all_perms)
        if spec.get("mailbox"):
            result["mailbox"] = ensure_mailbox(spec["mailbox"])
        else:
            result["mailbox"] = remove_mailbox()
        # Erst freigeben, dann sperren: Ein Nutzer, der zu einem anderen
        # gesperrten Konto passt (gleiche Mailadresse), bleibt so gesperrt
        result["contracts"] = ensure_contracts()
        result["reactivated"] = reactivate(spec.get("reactivate") or [])
        result["locked"], result["revoked"] = lock_disabled(spec.get("disabled_accounts") or [])
    print(json.dumps(result, ensure_ascii=False))


main()
