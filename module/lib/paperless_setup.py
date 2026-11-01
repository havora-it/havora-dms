"""Gruppen, Rechte und Belegpostfach in Paperless-ngx einrichten.

Läuft im Container havora-dms-paperless über
  python3 manage.py shell -c "exec(open('/havora/paperless_setup.py').read())"
(bin/sync per podman exec, Eingabe als JSON auf stdin), also mit geladenem
Django. Idempotent: legt fehlende Gruppen und Rechte an, gleicht das
Mailkonto des Belegpostfachs und seine Regel ab. Letzte Zeile der Ausgabe:
JSON mit dem Ergebnis.

Eingabe:
  {"user_groups": [...], "admin_group": "...",
   "mailbox": null | {"address", "imap_host", "imap_port", "password", "keyword", "junk_folder"}}

Rechte der Nutzergruppen: ansehen, hochladen, Metadaten bearbeiten, Notizen,
gespeicherte Ansichten und Freigaben, aber keine Dokumente, Tags,
Korrespondenten oder Notizen löschen (Belege bleiben; löschen dürfen nur
Superuser aus admin_group, Papierkorb mit Frist). Die Admin-Gruppe bekommt
alle Rechte; Superuser wird sie über PAPERLESS_SOCIAL_ACCOUNT_SYNC_SUPERUSER_GROUP.
"""
import json
import sys

from django.contrib.auth.models import Group, Permission
from django.db import transaction
from documents.models import Tag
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
RULE_SPAM_NAME = "Belegpostfach: Anhänge aus dem Spamordner (zur Prüfung)"
SPAM_TAG = "Spamverdacht"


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
    # Posteingang und Spamordner: Belege sollen nicht im Spamfilter
    # verloren gehen; was aus dem Spamordner kommt, trägt den Tag
    # „Spamverdacht“ zur Prüfung
    spam_tag = None
    if box.get("junk_folder"):
        spam_tag, created = Tag.objects.get_or_create(name=SPAM_TAG,
                                                      defaults={"matching_algorithm": Tag.MATCH_NONE,
                                                                "color": "#e31a1c"})
        if created:
            changes.append(f"Tag {SPAM_TAG} neu")
    rules = [(RULE_NAME, "INBOX", 0, None)]
    if box.get("junk_folder"):
        rules.append((RULE_SPAM_NAME, box["junk_folder"], 1, spam_tag))
    for name, folder, order, tag in rules:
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
        if tag is not None and set(rule.assign_tags.all()) != {tag}:
            rule.assign_tags.set([tag])
            changes.append(f"Regel {folder}: Tag {SPAM_TAG}")
    return changes or ["unverändert"]


def remove_mailbox():
    deleted, _ = MailAccount.objects.filter(name=ACCOUNT_NAME).delete()
    return ["Mailkonto entfernt"] if deleted else []


def main():
    spec = json.load(sys.stdin)
    result = {"groups": {}, "mailbox": None, "missing_permissions": []}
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
    print(json.dumps(result, ensure_ascii=False))


main()
