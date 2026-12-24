# havora-dms

Repo `freehold-dms` (interner Codename, siehe `freehold-docs/architektur/repos.md`).

Dokumentenarchiv von Havora Workspace auf Basis von [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) (GPL-3.0), Zusatzmodul `dms` für `havora` (`havora module enable dms`). Entscheidung Thorsten 2026-11-01, ADR 0029 in `freehold-docs`.

- **Wofür:** Belege, Rechnungen, Verträge und Posteingang: Texterkennung (OCR, Deutsch und Englisch), Tags, Korrespondenten, Dokumenttypen, Volltextsuche, Workflows. Arbeitsdateien (gemeinsam bearbeitete Dokumente) gehören in die Dateiablage (havora-cloud).
- **Eingänge:** Eingangsordner `/srv/hv/dms/consume` und mit havora-mail das Belegpostfach `belege@<domain>` (Abruf per IMAP, Anhänge werden übernommen, die Mail bleibt im Postfach).
- **Erreichbarkeit (ADR 0042, ab 0.7.0):** `dms.<domain>` als `exposure` `dms.web`, Klasse `optional`, Standard **intern** (WireGuard, internes Netz). Öffentlich mit `havora exposure set dms.web public` (zieht das SSO mit); intern ist Paperless nur im Büro bzw. über VPN erreichbar. `/admin` (Django) bleibt immer intern (`import havora-only-internal`, havora-proxy ≥ 0.24.0).
- **Anmeldung nur per SSO** über Authelia (2FA Pflicht), nur für Mitglieder der AD-Gruppen `havora-dms-users` (Nutzer) und `havora-dms-admins` (Superuser). Konten entstehen bei der ersten Anmeldung.
- **Neustarts (ADR 0058):** Stufe `session`. Vor einem Neustart von Paperless, Tika oder Gotenberg prüft `bin/busy-processing`, ob die Celery-Worker gerade eine Aufgabe ausführen (Texterkennung und Ablage, Abruf des Belegpostfachs, Massenbearbeitung; `celery inspect active` per `podman exec`, `lib/busy_tasks.py`). Ausgabe nur Anzahl und Art der Aufgaben, keine Dateinamen.

Paperless-ngx läuft unverändert aus dem offiziellen Image (gespiegelt als `havora-dms/paperless`, freehold-images); der Hinweis „Paperless-ngx“ mit Version und Link bleibt in der Oberfläche sichtbar.

## Was `havora apply` einrichtet

| Was | Wo |
|---|---|
| Dienstnutzer `hv-dms` (rootless), Home: Umgebung, Podman-Speicher (Image ~2,5 GB), Export | `<pool>/hv/dms` → `/srv/hv/dms` |
| Daten von Paperless (Suchindex, Klassifikator, Logs) | `<pool>/hv/dms/data` |
| Originale, Archiv-PDFs (PDF/A), Vorschauen | `<pool>/hv/dms/media` (recordsize 1M) |
| Eingangsordner | `<pool>/hv/dms/consume` |
| Datenbank `paperless` im gemeinsamen PostgreSQL | havora-postgres ≥ 0.4.0 (`databases`, Modul `db`) |
| Broker und Cache (Celery) im gemeinsamen Valkey, Präfix `dms:` | havora-valkey ≥ 0.1.0 (`valkey`, Modul `valkey`) |
| OIDC-Client `dms` bei Authelia, Zugang nur für die Gruppen aus `dms.access` | havora-identity (`oidc_clients`, `allowed_groups`) |
| Umgebung mit Secrets (Datenbank, Valkey, SSO, SMTP) | `/srv/hv/dms/paperless.env` (0600 `hv-dms`) |
| Adresse `dms.<domain>` (Standard intern), `/admin` (Django) immer intern | `/etc/havora/proxy.d/dms.caddy` |
| Abgleich (Timer alle 15 min, root; gescheiterte Läufe nach 1, 2, 4, 8, 15 min erneut, ab 0.6.1): Belegpostfach, Rechte in Paperless, gesperrte AD-Konten | `/etc/havora/dms-sync.json`, `havora-dms-sync.timer` |
| Erfassung für CrowdSec (Parser `andreasbrett/paperless-ngx-logs`) | `/etc/crowdsec/acquis.d/havora-dms.yaml` |
| Quadlets | Pod `havora-dms.pod` (gemeinsames Netz, ab 0.11.0), `havora-dms-paperless.container`; mit `dms.office.enabled` dazu `havora-dms-tika`, `havora-dms-gotenberg` im selben Pod |
| Vertragsablage (ab 0.8.0): Dokumenttyp „Vertrag“, Felder der Laufzeit, Ansicht „Verträge, Kündigen bis < 90 Tage“ | Abgleich (`lib/paperless_setup.py`) |
| Fristen der Verträge (`havora contracts`, täglich 06:30, root): Kündigen bis, Verlängerung, Erinnerung per Mail | `havora-dms-contracts.timer`, `module/bin/contracts` |
| Kalender-Feed der Vertragsfristen (ICS je Nutzer mit Token, ab 0.9.0, alle 15 min, root) | `havora-dms-calendar.timer`, `module/bin/calendar` |
| Dienste in `havora status`: „Dokumentenarchiv“, „Dokumentenarchiv Eingang“, „Dokumentenarchiv Verträge“ | `module/bin/status` |

## Antwortdatei

```yaml
modules: {optional: [dms]}
dms:
  title: Dokumentenarchiv            # Name in der Oberfläche (PAPERLESS_APP_TITLE)
  access:
    user_groups: [havora-dms-users]  # dürfen sich anmelden: ansehen, hochladen, Metadaten bearbeiten, nicht löschen
    admin_group: havora-dms-admins   # Superuser in Paperless (alles, auch löschen und Mailkonten)
  ocr: {languages: [deu, eng]}       # deu, eng, fra, ita, spa (im Image)
  mail_import: {enabled: true, address: belege, reviewers_group: havora-dms-belege, spam_review_days: 7}   # nur mit havora-mail
  office: {enabled: false}           # Tika und Gotenberg: Office-Dateien und Mails als PDF, ~1 GB RAM
  workers: {tasks: 1, threads: 2}    # gleichzeitige Dokumente, Threads der OCR
  trash_days: 30                     # Papierkorb, danach endgültig gelöscht (Snapshots/Backup bleiben)
  contracts:                         # Fristen der Verträge (havora contracts, ab 0.8.0)
    enabled: true                    # aus: Felder bleiben, nichts wird berechnet oder verschickt
    reminder_days: [60, 30, 7]       # Erinnerung so viele Tage vor „Kündigen bis“; [] = keine
    notify_owner: true               # Eigentümer des Vertragsdokuments (Mailadresse aus dem SSO)
    notify_groups: []                # zusätzlich alle Mitglieder dieser Gruppen (AD, in Paperless bei der Anmeldung übernommen)
    notify_addresses: []             # zusätzliche Mailadressen
    ics: true                        # Kalender-Feed der Fristen je Nutzer (ab 0.9.0), erreichbar wie dms.web
    ics_term_end: false              # im Feed auch das Laufzeitende
```

Adresse: `dms.<domain.primary>`, übersteuerbar mit `domain.hostnames.dms`.

## Anmeldung und Rechte

- **Nur SSO:** `PAPERLESS_DISABLE_REGULAR_LOGIN`, `PAPERLESS_REDIRECT_LOGIN_TO_SSO`: Die Anmeldeseite schickt sofort zu Authelia (OIDC über django-allauth, Anbieter-ID `authelia`, PKCE, `client_secret_basic`). Selbstregistrierung aus; Konten legt Paperless bei der ersten Anmeldung an (`PAPERLESS_SOCIAL_AUTO_SIGNUP`). **Kein `Remote-User`** (ADR 0037, geprüft 2026-11-09): `PAPERLESS_ENABLE_HTTP_REMOTE_USER` bleibt aus, Paperless glaubt keinem Kopf von Caddy. Der Port `127.0.0.1:8010` ist zwar für jeden lokalen Prozess offen, verlangt dort aber dieselbe Anmeldung (Sitzung bzw. API-Token); nur die Sperre von `/admin` auf interne Netze und die Filter von Caddy (CrowdSec, AppSec) gelten auf diesem Weg nicht. Ein Test hält das fest.
- **Wer darf:** Authelia lässt nur Mitglieder von `dms.access.user_groups` und `admin_group` durch (auch verschachtelt, eigene Policy `havora_dms` mit `two_factor`); alle anderen bekommen `access_denied`, Paperless sieht sie nie. Statt „Login cancelled“ von Paperless zeigt Caddy dann eine Hinweisseite (Callback `/accounts/oidc/authelia/login/callback/` mit `error=access_denied`): Kein Zugang, welche Gruppen berechtigt sind, Link zum Abmelden beim SSO. Die Gruppen stehen unter `directory` in `module.yaml` (ADR 0052, ab 0.12.0): havora-identity legt fehlende leer in `OU=Groups,OU=Havora` an (Kennzeichen `adminDescription: havora:dms`); bestehende bleiben, wo sie sind. **Admins der Antwortdatei** (`users` mit `admin: true`) nimmt havora-identity je einmal in `admin_group` auf: Wer dort von Hand entfernt wird, bleibt draußen. Bis 0.11 tat beides der Abgleich (Vermerk `/var/lib/havora-dms/admins.json`, bleibt ungenutzt liegen); Gruppen, die es schon gibt, übernimmt havora-identity ohne neue Startmitglieder.
- **Gesperrte AD-Konten** (ADR 0034, A7/A8): Authelia lässt ein gesperrtes Konto nicht mehr an, API-Tokens und offene Sitzungen in Paperless blieben aber gültig. Der Abgleich setzt deshalb Paperless-Nutzer mit dem Nutzernamen (ohne Groß/Klein) oder der Mailadresse eines gesperrten AD-Kontos auf inaktiv und löscht ihre Tokens und Sitzungen. Wen er so gesperrt hat, merkt er sich in `/var/lib/havora-dms/locked.json` (Zustand des Abgleichs: root 0700; bis 0.4.1 unter `/srv/hv/dms/.sync`, das der erste Lauf nach dem Update übernimmt – nur Dateien von root ohne Symlinks, sonst Neuabgleich – und entfernt); ist das AD-Konto wieder frei, wird der Nutzer wieder aktiv (Tokens neu anlegen). Von Hand in Paperless deaktivierte Nutzer bleiben inaktiv. Dokumente und Eigentümer bleiben unverändert (Übergabe: `havora user offboard`, ADR 0034).
- **Gruppen in Paperless folgen dem AD:** Bei jeder Anmeldung setzt Paperless die Gruppen des Nutzers auf die AD-Gruppen aus dem Claim `groups`, die es in Paperless gibt (`PAPERLESS_SOCIAL_ACCOUNT_SYNC_GROUPS`). Der Abgleich legt die Gruppen aus `dms.access` in Paperless an:
  - Nutzergruppen: Dokumente, Tags, Korrespondenten, Dokumenttypen, Speicherpfade, Notizen und eigene Felder ansehen, anlegen, ändern; gespeicherte Ansichten, Freigaben und eigene Einstellungen auch löschen; Verlauf (Änderungsprotokoll) ansehen. **Kein Löschen von Dokumenten.**
  - `admin_group`: alle Rechte; zugleich Superuser (`PAPERLESS_SOCIAL_ACCOUNT_SYNC_SUPERUSER_GROUP`), bei jeder Anmeldung nach dem AD gesetzt bzw. entzogen. Das hebt auch die Sonderregel von Paperless auf, nach der der erste Nutzer einer frischen Installation Superuser wird.
  - Weitere Gruppen: Eine AD-Gruppe (z. B. `Buchhaltung`) und eine gleichnamige Gruppe in Paperless mit eigenen Rechten bzw. Freigaben ergeben eine Abteilung; Mitglieder kommen bei der nächsten Anmeldung dazu. Gruppen, die es nur in Paperless gibt, verliert ein Nutzer bei der Anmeldung.
- **API und Apps:** Ohne Passwort-Anmeldung braucht eine App (z. B. Paperless Mobile) ein API-Token aus dem eigenen Profil. Anmeldeversuche mit Nutzer und Passwort an der API scheitern immer (SSO-Konten haben kein Passwort) und landen als „Login failed“ bei CrowdSec.
- **Abmelden** führt über `sso.<domain>/logout` zurück.
- **Sitzungsdauer 8 h** (`PAPERLESS_SESSION_COOKIE_AGE=28800`, Upstream 21 Tage; `betrieb/sitzungsdauer.md` in freehold-docs). Die Django-Sitzung gleitet nicht mit, sie läuft praktisch 8 h ab der Anmeldung. Danach leitet Paperless zur Anmeldung, und Authelia meldet still wieder an, solange dort die Sitzung gilt; sonst sind Passwort und 2FA nötig. Abmelden bei Authelia beendet eine laufende Paperless-Sitzung nicht. API-Tokens der Apps sind davon nicht betroffen.

## Eingänge

- **Eingangsordner** `/srv/hv/dms/consume` (Dataset `dms/consume`): Dateien (PDF, Bilder; mit `office` auch Office-Dateien und `.eml`) werden übernommen und danach aus dem Ordner gelöscht. Unterordner werden mit übernommen. Schreiben darf root bzw. wer auf dem Server dorthin kopiert; Scanner legen per SMB auf der Freigabe `scan` von havora-files ab („Scan to Folder“, lokales Konto, mindestens SMB2 mit Signing), deren Abgleich die Dateien hierher übergibt.
- **Belegpostfach** (mit havora-mail, `dms.mail_import`): Der Abgleich legt im AD das Dienstkonto `havora-<adresse>` mit `<adresse>@<domain>` an (Zufallspasswort, läuft nicht ab; ab 0.12.0 gleich in der OU der Dienstkonten, `OU=Service Accounts,OU=System,OU=Havora` bzw. vor dem Umzug `OU=Havora-System`), holt mit `havora-mail device-password` ein Geräte-Passwort und trägt in Paperless das Mailkonto „Belegpostfach (Havora)“ (IMAPS über `mail.<domain>:4993` von 127.0.0.1) und die Regel „Belegpostfach: Anhänge übernehmen“ ein: Posteingang, Mails der letzten 30 Tage, nur Anhänge, Titel aus dem Dateinamen. **Der Spamordner wird nicht übernommen** (Entscheidung Thorsten 2026-11-02): Ihn prüfen Verantwortliche aus der AD-Gruppe `dms.mail_import.reviewers_group` (Standard `havora-dms-belege`, legt havora-identity an) regelmäßig und verschieben echte Belege in den Posteingang. `havora status` (Dienst „Dokumentenarchiv Eingang“) warnt, wenn dort ungelesene Mails älter als `dms.mail_import.spam_review_days` (Standard 7) liegen; gelesen heißt gesichtet. Eine Regel „Spamordner“ früherer Fassungen entfernt der Abgleich. Die Mail bleibt im Postfach und bekommt das IMAP-Schlüsselwort `havora-dms` (Nachweis des Eingangs; wird nicht zweimal übernommen). Paperless fragt alle 10 Minuten ab.
  - Das Geräte-Passwort liegt nur unter `/var/lib/havora/secrets/dms_mailbox.json` (0600 root, verschlüsseltes Dataset `<pool>/hv/havora`; abgelegt nur, wenn es eingehängt ist) und in der Datenbank von Paperless. Weist Stalwart es ab (z. B. im Webmailer gelöscht), legt der nächste Abgleich ein neues an. In `module.yaml` als `runtime_secrets: [dms_mailbox]` deklariert (ab 0.5.1, havora-core >= 0.89.0): `havora module purge dms` löscht es mit, `havora status` meldet es nicht als verwaist.
  - Ein Lieferant, ein Scanner mit „Scan to Mail“ oder Mitarbeitende leiten Belege an `belege@<domain>` weiter.
- **Hochladen** in der Oberfläche (Ziehen und Ablegen) oder über die API.

## Verträge (ab 0.8.0)

Vertragsverwaltung im Basispaket (Entscheidung Thorsten 11.11.2026, Recherche `recherche-vertragsmanagement.md` 2.2/4.2 Teil 1). havora-sign (Documenso) legt unterschriebene Verträge hier ab und nutzt dieselben Felder; es legt sie nicht selbst an. Seine Signaturfelder (Signaturstatus, Unterzeichnet am, Unterzeichner, Signatur-Vorgang, Vorlage/Fassung, Prüfprotokoll) bleiben bei havora-sign.

**Ablage** (Abgleich, idempotent; fehlende Optionen werden ergänzt, vorhandene nie gelöscht):

| Name | Typ | Optionen |
|---|---|---|
| Dokumenttyp „Vertrag“ | – | – |
| Vertragsnummer | Text | – |
| Vertragsbeginn | Datum | – |
| Laufzeitende | Datum | – |
| Kündigungsfrist | Auswahl | 1 Monat, 1 Monat zum Monatsende, 3 Monate, 3 Monate zum Monatsende, 3 Monate zum Quartalsende, 6 Monate, 6 Monate zum Monatsende, 12 Monate |
| Verlängerung | Auswahl | keine, um 1 Monat, um 12 Monate, um 24 Monate, unbefristet |
| Kündigen bis | Datum (berechnet) | – |
| Vertragsstatus | Auswahl | Entwurf, Freigabe, aktiv, gekündigt, beendet |
| Gewährleistung/Garantie bis (ab 0.9.0) | Datum | an jedem Dokument (z. B. Kaufbeleg, Rechnung): Erinnerung und Termin im Kalender-Feed |
| Ansicht „Verträge, Kündigen bis < 90 Tage“ | Typ Vertrag, Kündigen bis zwischen heute und in 90 Tagen (relativ, wertet Paperless bei jedem Aufruf aus), sortiert nach Kündigen bis | ohne Eigentümer: für alle sichtbar |

Schnittstelle sind Namen und Optionstexte: Die Brücke von havora-sign und `havora contracts` suchen Optionen über den Text. Optionen im Format `{"id", "label"}`, IDs höchstens 16 Zeichen (Paperless speichert den Wert in `value_select`, `varchar(16)`); längere IDs einer frühen Fassung von havora-sign kann kein Dokument tragen, der Abgleich ersetzt sie. Weitere Optionen (z. B. „2 Wochen“, „um 6 Monate“) dürfen Nutzer in Paperless ergänzen; `havora contracts` versteht `N Monat(e)`/`N Woche(n)` mit „zum Monatsende“/„zum Quartalsende“ und `um N Monat(e)`. Die Ansicht legt jeder Nutzer bei Bedarf selbst aufs Dashboard (Paperless speichert das je Nutzer).

**`havora contracts`** (`havora-dms-contracts.timer`, täglich 06:30, root; von Hand `systemctl start havora-dms-contracts.service`): `bin/contracts` führt `lib/contracts_job.py` per `podman exec` im Container mit Django aus, wie der Abgleich. Je Dokument vom Typ „Vertrag“ (nur Hauptdokumente):

1. **Fortschreiben:** Verlängerung „um N Monate“, Laufzeitende vor heute und Status aktiv oder leer → Laufzeitende um N Monate weiter, so oft wie nötig; die früheren Enden stehen als Notiz am Dokument („Bisheriges Laufzeitende: …“).
2. **Kündigen bis** = Laufzeitende minus Frist: gleicher Tag N Monate früher, fehlender Tag → Monatsletzter; endet die Laufzeit am Monatsletzten, ist auch der Stichtag ein Monatsletzter (3 Monate zum 30.06. → 31.03.). „zum Monatsende“/„zum Quartalsende“: Die Kündigung muss zu einem Monats- bzw. Quartalsende wirken, das nicht nach dem Laufzeitende liegt (Laufzeitende 15.11., 3 Monate zum Quartalsende → wirkt zum 30.09., kündigen bis 30.06.). Fehlen Laufzeitende oder Frist, bleibt ein von Hand eingetragenes „Kündigen bis“ stehen (und erinnert); sonst überschreibt der Timer es.
3. **Unbefristet:** Bis zum Laufzeitende wie oben; danach läuft der Vertrag auf unbestimmte Zeit und ist jederzeit mit der Frist kündbar: „Kündigen bis“ wird geleert (einmal Notiz), keine Erinnerung.
4. **Erinnerung** per Mail, sobald eine Stufe aus `reminder_days` erreicht ist (je Frist und Stufe einmal; ist beim ersten Lauf schon eine spätere Stufe erreicht, nur eine Mail). Empfänger (ab 0.9.0): der Eigentümer des Dokuments und die Mitglieder aller Gruppen mit **Bearbeitungsrecht an diesem Dokument** (aus dem AD abgeglichene Gruppen, z. B. eine Abteilung), je Nutzer eine eigene Mail mit seiner Kalender-Adresse. Nur wenn ein Vertrag weder Eigentümer noch solche Gruppen hat, gelten `notify_groups` und `notify_addresses` (gemeinsam, ohne Token); ohne jeden Empfänger die Mitglieder von `dms.access.admin_group`. Versand über die SMTP-Einstellungen von Paperless (Konto des Moduls, ohne havora-mail über `smtp`). Status gekündigt, beendet, Entwurf oder Freigabe: weder fortschreiben noch erinnern. Gescheiterte Mails versucht der nächste Lauf erneut.
5. **Gewährleistung/Garantie bis** (ab 0.9.0, jedes Dokument mit dem Feld, nicht nur Verträge): Erinnerung mit denselben Stufen und Empfängern, eigener Versandstand (`w<dok>:<datum>:<stufe>[:<empfänger>]`).

Warum eigener Versand statt Paperless-Workflow „Scheduled“ (geprüft am Code von 3.4.1, `documents/tasks.py: check_scheduled_workflows`): Ein nicht wiederkehrender Workflow läuft je Dokument nur einmal (`WorkflowRun`), nach dem Fortschreiben gäbe es für die nächste Periode keine Erinnerung mehr; ein wiederkehrender erinnert stur alle N Tage. Die Mail-Aktion kennt nur feste Empfänger (`to`, kein Platzhalter für den Eigentümer), und neu erfasste Verträge mit Frist in der Vergangenheit (bis 365 Tage) lösten sofort aus. Der eigene Lauf merkt sich verschickte Erinnerungen je Dokument, Frist und Stufe (`/var/lib/havora-dms/contracts-sent.json`).

**Keine Rechtsberatung:** Die Fristberechnung ist eine Hilfe aus den eingetragenen Angaben. Maßgeblich sind der Vertrag und der Zugang der Kündigung beim Vertragspartner; Sonderregeln (z. B. Verbraucherverträge, Feiertage, Zugang am Wochenende) bildet sie nicht ab. Der Hinweis steht auch in jeder Erinnerung.

## Kalender-Feed der Vertragsfristen (ab 0.9.0)

Jeder Nutzer kann die Fristen seiner Verträge als Kalender abonnieren (Thunderbird, iOS/macOS, Android mit ICSx⁵ bzw. DAVx⁵, Outlook). Der Feed enthält je aktivem Vertrag (Typ „Vertrag“, Status nicht Entwurf, Freigabe, gekündigt, beendet; „Kündigen bis“ gesetzt) einen ganztägigen Termin **„Kündigen bis: <Titel> (<Vertragspartner>)“** mit Erinnerungen nach `dms.contracts.reminder_days` (VALARM jeweils 9 Uhr, N Tage vorher), mit `ics_term_end` zusätzlich **„Laufzeitende: …“** ohne Erinnerung, und für jedes Dokument mit „Gewährleistung/Garantie bis“ den Termin **„Gewährleistung endet: …“** mit Erinnerungen. Der Kalender zeigt alles mit Leserecht; Mails gehen nur an Eigentümer und Gruppen mit Bearbeitungsrecht. Die Beschreibung nennt Vertragspartner, Nummer, Laufzeit, Frist und den Link zum Dokument in Paperless. Nur Verträge, die der Nutzer in Paperless sehen darf (Eigentümer, ohne Eigentümer, Recht „ansehen“ für ihn oder seine Gruppen; Superuser alle).

**Adresse und Token:** `https://dms.<domain>/havora-calendar/<token>.ics`, ein persönliches Token je Nutzer (32 Byte Zufall). Ausgeben bzw. sperren als root:

```
/usr/share/havora/modules/dms/bin/calendar issue <nutzer>        # Adresse anzeigen (legt das Token beim ersten Mal an)
/usr/share/havora/modules/dms/bin/calendar issue <nutzer> --new  # neues Token, altes sofort ungültig
/usr/share/havora/modules/dms/bin/calendar revoke <nutzer>       # Token löschen, Feed sofort weg
/usr/share/havora/modules/dms/bin/calendar list                  # Nutzer, Kurzkennung, angelegt, Feed vorhanden
```

Nutzername wie in Paperless (= AD-Anmeldename). **Erinnerungsmails** von `havora contracts` gehen einzeln an jeden Paperless-Nutzer (Eigentümer, Mitglieder von `notify_groups` bzw. der Rückfallgruppe) und enthalten dessen persönliche Kalender-Adresse; fehlt das Token, legt der Versand es an (Feed spätestens mit dem nächsten Lauf des Timers). `notify_addresses` bekommen eine gemeinsame Mail **ohne** Token; eine Adresse, die schon als Nutzer eine eigene Mail bekommt, nicht noch einmal. Der Versandstand wird je Empfänger gemerkt (`contracts-sent.json`: Dokument, Frist, Stufe, Empfänger): Nach einem Teilfehler schickt der nächste Lauf nur die fehlenden Mails, niemand bekommt eine doppelt; als erledigt gilt die Stufe, wenn alle raus sind. Die Tokens liegen in `/var/lib/havora-dms/calendar-tokens.json` (0600 root); im Journal und in `list` steht nie ein Token, nur `issue` zeigt die Adresse auf dem Terminal.

**Warum Token in der Adresse statt Basic Auth mit Geräte-Passwort:** Alle verbreiteten Kalender abonnieren eine Adresse ohne Zusatzschritt; Basic Auth bei einem reinen ICS-Abo können iOS (Abo-Kalender) und Google Kalender nicht bzw. nur umständlich, Thunderbird und ICSx⁵ fragen getrennt nach. Ein Geräte-Passwort bräuchte außerdem eine eigene Prüfung (Paperless kennt für SSO-Konten kein Passwort) und damit einen Dienst statt statischer Dateien. Das Token kann nur Fristen lesen, sonst nichts, ist je Nutzer widerrufbar und nur so erreichbar wie das Archiv selbst.

**Umsetzung (statische Dateien statt eigenem Dienst):** `bin/calendar` (`havora-dms-calendar.timer`, alle 15 min, root) liest per `podman exec` mit `lib/calendar_job.py` die aktiven Verträge und je Nutzer die sichtbaren aus Paperless (nur lesend), baut die Feeds (`lib/havora_calendar.py`, RFC 5545: CRLF, Faltung bei 75 Oktetten ohne geteilte UTF-8-Zeichen, Escaping, `UID` je Vertrag, Art und Datum, `DTSTAMP` = letzte Änderung des Dokuments) und schreibt sie nach `/run/havora-proxy/dms-calendar/<token>.ics` (Verzeichnis 0710 root:hv-proxy, Dateien 0640: Caddy kann sie öffnen, nicht auflisten; nur bei Änderung). Caddy liefert sie aus (`file_server`, `text/calendar`). Kein zusätzlicher Prozess, Port oder Container, also auch kein eigener Healthcheck; der Zustand steht in `/var/lib/havora-dms/calendar.json` und im Dienst „Dokumentenarchiv Verträge“ von `havora status` (WARN bei gescheitertem oder über 1 h altem Lauf, Metrik `feeds`). `/run` ist nach dem Neustart leer; der Timer erzeugt die Feeds nach 6 min neu.

**Zugriff:** Der Pfad `/havora-calendar` folgt `dms.web` (Entscheidung Thorsten 11.11.2026: der Kalender folgt dem Archiv): intern (Standard) nur im Büro bzw. über VPN, mit `havora exposure set dms.web public` auch von außen, dann allein durch das Token geschützt (kein SSO, das können Kalender nicht). Caddy schreibt für diesen Pfad kein Zugriffsprotokoll (`log_skip`), damit Tokens nicht im Journal landen; Fehler 4xx protokolliert es nur auf Stufe DEBUG. Andere Dateinamen als Tokens: 404.

**Offboarding:** Gesperrte AD-Konten setzt der Abgleich (alle 15 min) in Paperless auf inaktiv und merkt sie in `locked.json`; `bin/calendar` löscht deren Feeds sofort (auch, wenn Paperless gerade nicht läuft) und erzeugt für inaktive oder unbekannte Nutzer keine. Das Token bleibt gespeichert und gilt wieder, wenn das Konto freigegeben ist; endgültig mit `revoke`.

**Abonnieren** (Nutzer-Doku in freehold-docs, `handbuch/nutzer/dokumentenarchiv.md`): Adresse aus der Erinnerungsmail oder vom Admin; abrufbar wie das Archiv (intern nur im Büro bzw. über VPN):
- **Thunderbird:** Kalender → Neuer Kalender → Im Netzwerk → Adresse einfügen, „Offline-Unterstützung“ an, Aktualisierung z. B. 60 min.
- **iPhone/iPad:** Einstellungen → Kalender → Accounts → Account hinzufügen → Andere → Kalenderabo hinzufügen → Adresse; macOS: Kalender → Ablage → Neues Kalenderabonnement.
- **Android:** ICSx⁵ (F-Droid/Play Store) → + → Adresse, ohne Anmeldung; mit DAVx⁵ unter „Webcal“ genauso.
- Erinnerungen kommen aus dem Feed; manche Programme (iOS-Abos) zeigen Erinnerungen aus Abos nur, wenn „Warnhinweise entfernen“ aus ist.

Mit `dms.contracts.ics: false` löscht der nächste Lauf alle Feeds (Tokens bleiben).

## Ablage, Aufbewahrung, Export

- Originale unter `media/documents/originals` mit lesbaren Namen (`PAPERLESS_FILENAME_FORMAT` = Jahr/Korrespondent/Titel), Archivfassungen (PDF/A mit Textebene) unter `media/documents/archive`. Ohne Paperless lesbar; vollständiger Export mit Metadaten: `podman exec havora-dms-paperless document_exporter ../export` (Ziel `/srv/hv/dms/export`).
- Änderungsprotokoll (`PAPERLESS_AUDIT_LOG_ENABLED`) in der Datenbank: wer wann welche Metadaten geändert hat.
- Bearbeiten von PDFs (drehen, Seiten löschen) legt in Paperless-ngx 3 eine neue Version an; das Original bleibt erhalten.
- Gelöschte Dokumente bleiben `dms.trash_days` Tage im Papierkorb. Danach sind sie nur noch in ZFS-Snapshots und im Backup (bashclub-zsync, Ziel ohne Löschrecht vom Server aus).
- **GoBD:** Paperless allein ist kein revisionssicheres Archiv. Was Havora beiträgt und was der Kunde selbst regeln muss (Verfahrensdokumentation, Aufbewahrungsfristen, ersetzendes Scannen), steht in ADR 0029. Keine Rechtsberatung.

## Container

- `havora-dms-paperless`: Webserver, Worker, Zeitplaner und Eingangsordner in einem Container (s6-overlay), im Pod `havora-dms` (`Network=pasta` mit `169.254.1.3` für PostgreSQL, Valkey, Authelia und Stalwart); kein Port auf dem Host, nur der Unix-Socket `/run/havora-proxy/dms/paperless.sock` für Caddy (ab 0.6.0, siehe unten).
  - Paperless läuft im Container als root, also als `hv-dms` ohne Rechte auf dem Host; alle Dateien auf den Datasets gehören `hv-dms`. Mit der UID 1000 des Images gehörten sie einer subuid, und root müsste im Eingangsordner mit `podman unshare` arbeiten.
  - „Non-root“-Modus des Images (`USER_IS_NON_ROOT=true`): kein `usermod`/`chown` und kein `s6-setuidgid` beim Start. Die erste Fassung mit `USERMAP_UID=0` kopierte bei jedem Start ~450 MB des Images (usermod ändert alle Dateien im Home `/usr/src/paperless`), im E2E über eine Minute. Damit `ReadOnly=true`, `DropCapability=all` ohne Ausnahme, `NoNewPrivileges`. Die Variable ist eine interne Schnittstelle der s6-Skripte des Images (geprüft mit 3.4.1); bei neuen Linien prüft der Kurztest in freehold-images den Start.
  - Arbeitsverzeichnis der OCR auf der Platte (`%h/scratch`), nicht im tmpfs (zählte gegen `MemoryMax`).
  - **Unix-Socket statt Port (ab 0.6.0, ADR 0037):** granian lauscht nur auf `/run/havora-proxy/dms/paperless.sock` (`GRANIAN_UDS`, im Container `/run/havora-dms-web`, `GRANIAN_UDS_PERMISSIONS=0666`, ohne diese legte granian ihn 0755 an). Das Verzeichnis (0750 `hv-dms:hv-proxy`) legt systemd-tmpfiles an (`/usr/lib/tmpfiles.d/havora-dms.conf`, beim ersten `havora apply` `havora-dms-rundir.service`); durch kommen nur Caddy (primäre Gruppe hv-proxy) und root. Bis 0.5 lauschte Paperless auf `127.0.0.1:8010`, für jeden lokalen Prozess offen: an der Sperre von `/admin`, an CrowdSec und AppSec von Caddy vorbei, und mit beliebigem `X-Forwarded-For`. `ExecStartPre` entfernt einen übrig gebliebenen Socket (nach einem harten Ende bände granian sonst nicht). Über den Socket gibt es keine Client-Adresse (`REMOTE_ADDR` leer); allauth wiese Anmeldungen dann mit „Unable to determine client IP address“ ab (lokal mit 3.4.1 nachgestellt). Deshalb `PAPERLESS_ALLAUTH_TRUSTED_PROXY_COUNT=1`: Caddy ersetzt `X-Forwarded-For` vom Client durch die echte Adresse, allauth nimmt den letzten Eintrag (Ratenbegrenzung je Client statt für alle gemeinsam). Der Log „Login failed … from IP“ für CrowdSec nahm die Adresse schon vorher aus diesem Kopf. Braucht havora-proxy ≥ 0.20.0 (Caddy hängt `/run/havora-proxy` ein; `Breaks`).
  - Healthcheck `/accounts/login/` (braucht Django und die Datenbank), `Notify=healthy`, `HealthOnFailure=kill`, `HealthStartPeriod=600s` (erster Start mit Image und Migrationen), `StopTimeout=60`.
  - `MemoryHigh=1280M`, `MemoryMax=1536M`; gemessen siehe unten.
- Mit `dms.office.enabled` (Vorgabe aus): `havora-dms-tika` (read-only) und `havora-dms-gotenberg` (Chromium ohne JavaScript, nur lokale Dateien, Allow-List verankert), je `MemoryMax=768M`.
  - **Nur im Pod `havora-dms` (ab 0.11.0, ADR 0037):** Paperless, Tika und Gotenberg teilen einen Netz-Namespace (`PodmanArgs=--share=net`, sonst getrennt). Paperless erreicht Tika unter `127.0.0.1:9998` und Gotenberg unter `127.0.0.1:3000`; auf dem Host ist kein Port veröffentlicht. Bis 0.10 lagen sie auf `127.0.0.1:8011` bzw. `8012`, ohne Anmeldung für jeden lokalen Prozess und jeden Container mit Zugang zum Loopback des Hosts offen (u. a. DoS über die Markdown-Routen von Gotenberg, GHSA-2m5g-g83x-jqp7). Einen Unix-Socket haben beide nicht.
  - Kehrseite: Im gemeinsamen Netz sehen Tika und Gotenberg wie Paperless `169.254.1.3` (Loopback des Hosts). Dort verlangt jeder Dienst eine Anmeldung (ADR 0037); Chromium ruft wegen der Allow-List `^file:///tmp/.*` nichts übers Netz ab.
  - Update von 0.10: `havora apply` legt den Pod an und startet die drei Container darin neu (Quadlets geändert); die alten Ports verschwinden mit dem Neustart.
- Zertifikate des Hosts eingebunden (`/etc/ssl/certs/ca-certificates.crt`), `REQUESTS_CA_BUNDLE` und `SSL_CERT_FILE` darauf (sonst nähme requests das Bündel von certifi).
- Logs ins Journal (`LogOpt=tag=paperless-ngx` für den CrowdSec-Parser), kein Update-Check bei GitHub.

## Branding

Nur, was Paperless per Einstellung erlaubt, ohne Patch: `PAPERLESS_APP_TITLE` (`dms.title`) und mit havora-branding das Logo (`PAPERLESS_APP_LOGO`; `bin/branding` kopiert `logo-hell.svg` beim Start nach `media/logo/`). Hell und dunkel folgen in Paperless in der Vorgabe dem System. „Paperless-ngx“ mit Version und Link zum Projekt bleibt unten in der Seitenleiste.

## Status und Monitoring

`havora status` (und Checkmk über den Local-Check):

- **Dokumentenarchiv:** Container aktiv, Anmeldeseite (über den Unix-Socket) nur mit Anmeldung über Authelia (kein Passwortfeld), letzter Abgleich erfolgreich und jünger als 2 Stunden.
- **Dokumentenarchiv Eingang:** Dateien, die seit über 30 Minuten im Eingangsordner liegen (nicht übernommen) → WARN mit Namen; Stand des Belegpostfachs.
- **Dokumentenarchiv Verträge:** letzter Lauf von `havora contracts` erfolgreich und jünger als 26 Stunden, keine gescheiterten Erinnerungen (kein SMTP, kein Empfänger, Mailserver) → sonst WARN; nicht auswertbare Optionen im Text. Metriken `contracts`, `upcoming` (Fristen in den nächsten 90 Tagen). Abgeschaltet: OK. Dazu der Kalender-Feed (ab 0.9.0): letzter Lauf gescheitert oder älter als 1 h → WARN, Metrik `feeds`.

## Speicher (gemessen)

Siehe PR-Bericht bzw. E2E (`tests/vm/run-e2e.sh`, Abschnitt „Messwerte“).

## Bauen und testen

```
tests/run-in-container.sh                  # Lint, pytest, Paketbau, lintian, Installationstest (SUITE=trixie)
tests/vm/eingabe.sh <arbeitsbereich> <ziel> # Pakete bauen (havora-dms, auf Wunsch havora-core, -postgres, -valkey), Testdateien
tests/vm/run-e2e.sh <ziel> [--keep]        # als root auf dem Proxmox der Sandbox (VMID 9286)
```

## Offen

Folgeaufgaben:
- **Freigabe des Belegpostfachs für `havora-dms-belege` (havora-mail):** havora-mail kennt bisher nur Gruppen mit `mail` als gemeinsame Postfächer (Gruppenkonto, „Shared Folders/<gruppe>“). Das Belegpostfach ist ein Nutzerkonto, weil Paperless sich per IMAP mit Geräte-Passwort anmelden muss; ein Gruppenkonto kann das nicht. Nötig ist eine Freigabe eines Postfachs für eine AD-Gruppe (JMAP `shareWith` am Mailbox-Objekt, wie beim Firmenadressbuch) über eine Schnittstelle von havora-mail (z. B. `mail_shares` im Modulvertrag oder `havora-mail share`). Bis dahin bindet ein Verantwortlicher das Postfach mit einem eigenen Geräte-Passwort für `belege@` ein (`havora-mail device-password belege@<domain>`).
- **Scanner per SMB („Scan to Folder“):** eigenes Modul havora-files (Freigabe `scan`, Entscheidung 2026-11-02), nicht hier; Geräte nur mit SMB1 schicken an `belege@<domain>`.

- **`havora contracts` als Unterbefehl der CLI:** havora-core kennt keine Befehle aus Modulen; bis dahin `systemctl start havora-dms-contracts.service` bzw. `/usr/share/havora/modules/dms/bin/contracts`.
- **Vorgemerkt (nicht gebaut):** Termine optional in einen Gruppenkalender von Stalwart (havora-mail) schreiben, z. B. je Abteilung.
- **Kalender-Feed:** Adresse kommt mit der ersten Erinnerungsmail bzw. per Admin-CLI; Anzeige im Portal fehlt noch.

Weiter offen (ADR 0029): Eingang aus einer OpenCloud-Freigabe, Geräte-Passwort nur für IMAP, logische Sicherung (Export) als Timer, Prüfsummen der Originale.

Lizenz: AGPL-3.0-or-later (eigener Code); Paperless-ngx GPL-3.0 (Image unverändert).

## Dashboard

Ab 0.3.0 meldet das Modul Kacheln für das Dashboard unter `start.<domain>/portal/` an (`portal` in `module.yaml`, Modulvertrag aus havora-core 0.67.0, Darstellung havora-proxy 0.17.0): Dokumente (Dienste). Gäste sehen keine Kacheln.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).
