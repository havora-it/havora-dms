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
              "reactivated": []}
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
        result["reactivated"] = reactivate(spec.get("reactivate") or [])
        result["locked"], result["revoked"] = lock_disabled(spec.get("disabled_accounts") or [])
    print(json.dumps(result, ensure_ascii=False))


main()
