#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086
# E2E havora-dms auf dem Proxmox der Sandbox (als root dort): frische VM mit
# bashclub OS aus der ISO, Minimalausstattung (identity, proxy, firewall,
# crowdsec, vault, antivirus) plus postgres, valkey, mail und dms. Pakete aus
# havora-testing (apt über den apt-Cache), dazu die gebauten aus <eingabe>
# (havora-dms und was noch nicht veröffentlicht ist). Geprüft: Einrichtung
# in einem apply, Anmeldung per SSO mit TOTP, Nicht-Mitglied abgewiesen,
# Superuser nach AD-Gruppe, PDF über den Eingangsordner mit durchsuchbarem
# OCR-Text, Mail mit Anhang an das Belegpostfach landet in Paperless,
# Valkey nur mit Präfix, CrowdSec, Neustart mit Tang, Speicher je Dienst,
# Kalender-Feed der Vertragsfristen (ab 0.9.0). Mit dms.office.enabled
# (ab 0.11.0): Pod havora-dms, Tika und Gotenberg vom Host nicht erreichbar,
# .docx, .odt und .eml (HTML) werden umgewandelt und sind durchsuchbar.
# Danach VM löschen (--keep: behalten).
#
# Aufruf: run-e2e.sh <eingabe> [--keep]
#   <eingabe>: aus tests/vm/eingabe.sh
#   VMID, IP, MAC, PORT: Test-VM (Standard 9286, 10.91.0.186) und Port des
#     Antwortdatei-Servers; MEMORY: RAM der VM in MiB (Standard 16384)
#   IMAGES=override: Images aus registry.havora-it.de/dms-e2e/… (vor der
#     Veröffentlichung durch freehold-images, tests/vm/images.sh)
#   SKIP_SETUP=1: VM aus einem früheren Lauf (--keep) weiterverwenden
set -u
input=$(cd "$1" && pwd)
keep=${2:-}
vmid=${VMID:-9286}
ip=${IP:-10.91.0.186}
mac=${MAC:-52:54:00:91:01:86}
infra=10.91.0.20
domain=e2e.example.org
havora_apt=${HAVORA_APT:-http://192.168.221.6:8080/pulp/content/havora/testing}
apt_proxy=${APT_PROXY:-http://10.91.0.20:3142}
packages="havora-host havora-firewall havora-crowdsec havora-identity havora-proxy havora-vault havora-antivirus havora-postgres havora-valkey havora-mail havora-dms"
failed=0
out=/tmp/e2e-dms-$vmid
: >"$out-messung.txt"
ssh_opts="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5"
sut() { timeout 900 ssh $ssh_opts "root@$ip" "cd /; $*"; }
sut_long() { timeout 3600 ssh $ssh_opts "root@$ip" "cd /; $*"; }
infra() { timeout 300 ssh $ssh_opts "debian@$infra" "$@"; }
check() {
	name=$1
	shift
	if "$@" >"$out-check.txt" 2>&1; then
		echo "OK     $name"
		grep '^OK ' "$out-check.txt" | sed 's/^OK /       /'
	else
		echo "FEHLER $name"
		sed 's/^/       /' "$out-check.txt" | tail -15
		failed=$((failed + 1))
	fi
	grep '^MESSUNG ' "$out-check.txt" | sed 's/^MESSUNG //' >>"$out-messung.txt"
}
wait_sut() {
	sleep 15
	for _ in $(seq 60); do sut true 2>/dev/null && return 0; sleep 5; done
	return 1
}
mc() { sut "E2E_DOMAIN=$domain bash /root/e2e/checks.sh $*"; }
pc() { sut "E2E_DOMAIN=$domain bash /root/e2e/proxy-checks.sh $*"; }
fc() { sut "bash /root/e2e/full-checks.sh $*"; }
id_e2e() { sut "python3 /root/identity-e2e.py $*"; }
mail_loc() { sut "MAIL_ADDR=127.0.0.1 python3 /root/mail-e2e.py $*"; }
dms_ext() { sut "ip netns exec extern env DMS_ADDR=192.0.2.1 python3 /root/dms-e2e.py $*"; }
dms_loc() { sut "DMS_ADDR=127.0.0.1 python3 /root/dms-e2e.py $*"; }
# Bei Änderungen die geplanten Schritte ins Log (ohne Hinweise vorneweg)
idempotent() { sut "havora apply -n >/root/e2e-apply-n.txt 2>&1; grep -qx 'Keine Änderungen.' /root/e2e-apply-n.txt || { grep -vE '^(HINWEIS|WARNUNG) ' /root/e2e-apply-n.txt | head -15; exit 1; }"; }
now() { sut "date +%s"; }
status_ok() { fc status "'Havora Wiederherstellung'" "$@"; }
memory() { fc memory "'$1'"; }
as_dms="runuser -u hv-dms -- env XDG_RUNTIME_DIR=/run/user/\$(id -u hv-dms) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$(id -u hv-dms)/bus"
reboot_healthy() {
	start=$1
	for _ in $(seq 180); do
		if fc healthy-all >"$out-healthy.txt" 2>&1; then
			tail -1 "$out-healthy.txt"
			echo "MESSUNG Neustart bis alle Container healthy: $(($(date +%s) - start)) s"
			return 0
		fi
		sleep 5
	done
	cat "$out-healthy.txt"
	return 1
}

if [ -z "${SKIP_SETUP:-}" ]; then
	echo "== VM $vmid ($ip) mit bashclub OS aus der ISO (${MEMORY:-16384} MiB RAM)"
	MEMORY=${MEMORY:-16384} DISK=40 PORT=${PORT:-8186} sh "$input/bashclub-os-sut.sh" "$vmid" "$ip" "$mac" ||
		{ echo "Installation gescheitert"; exit 1; }
	wait_sut || { echo "Testserver nicht erreichbar"; exit 1; }

	thp=$(infra "sudo tang-show-keys" | head -1)
	disk=$(sut "ls /dev/disk/by-id/ | grep -m1 'drive-scsi1$'")
	sut "mkdir -p /root/e2e"
	scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
	sut "cd /root/e2e && cp crowdsec-apt-source.sh havora-thirdparty.asc identity-e2e.py smtp-sink.py mail-e2e.py dms-e2e.py mailcheck.py /root/"
	sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
	check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
	check "Paketquellen: havora-testing ($havora_apt), apt.bashclub.org testing" sut "APT_PROXY=$apt_proxy sh /root/e2e/quelle.sh $havora_apt"
	check "Testnetz: Pebble, Knot, Namespaces extern und lan" mc testnetz
	check "Testnetz: DNSSEC für $domain (Knot)" sut "E2E_DOMAIN=$domain bash /root/e2e/e2e-extra.sh testnetz2"
	sut "sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
	check "Antwortdatei mit Wurzel der ACME-CA" mc antwortdatei
	debs=$(cd "$input" && for f in ./*.deb; do basename "$f" _all.deb; done | xargs)
	check "Pakete aus havora-testing und gebaute ($debs)" \
		sut_long "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y $packages /root/e2e/*.deb"
	sut "dpkg-query -W 'havora-*' 'crowdsec*' 'bashclub-*' podman" | sed 's/^/       Stand: /'
	check "Test-Images havora-valkey/valkey, havora-dms/* (${IMAGES:-veröffentlicht})" sut "sh /root/e2e/images.sh ${IMAGES:-}"
	[ "$failed" -eq 0 ] || { echo "== Abbruch: Aufbau gescheitert ($failed Fehler)"; exit 1; }
fi

echo "== Einrichtung in einem apply"
check "havora validate (ohne FEHLER)" sh -c "ssh $ssh_opts root@$ip 'havora validate' 2>&1 | tee /dev/stderr | grep -q '^OK'"
ssh $ssh_opts "root@$ip" "havora validate" 2>&1 | grep -E '^(WARNUNG|HINWEIS)' | sed 's/^/       validate: /'
[ -z "${SKIP_SETUP:-}" ] && check "havora apply -n: paperless.env ohne Inhalt, Quadlets, Valkey" sut "havora apply -n >/tmp/plan.txt; grep -q 'paperless.env: neu, 0600 hv-dms (enthält Secrets' /tmp/plan.txt && grep -q 'havora-dms-paperless.container' /tmp/plan.txt && grep -q 'havora-valkey.container' /tmp/plan.txt && ! grep -q 'PAPERLESS_DBPASS=' /tmp/plan.txt"
t0=$(date +%s)
check "havora apply (ein Lauf)" sut_long "havora apply >/root/apply.txt 2>&1; rc=\$?; grep -v '^  ' /root/apply.txt | tail -8; test \$rc = 0"
echo "MESSUNG Dauer des ersten apply (mit Image-Download Paperless ~2,5 GB): $(($(date +%s) - t0)) s" >>"$out-messung.txt"
check "Zweites apply -n leer" sh -c "ssh $ssh_opts root@$ip 'havora apply -n' | tee /dev/stderr | grep -qx 'Keine Änderungen.'"
check "Alle Container healthy (≤ 10 min)" fc wait-healthy "$(now)" 600
check "Zertifikat *.$domain von der ACME-CA" pc zertifikat
check "Wurzel der Test-CA im Host, Dienste neu gestartet, certsync" sut "cp /root/e2e-acme-root.pem /usr/local/share/ca-certificates/e2e-acme.crt && update-ca-certificates >/dev/null && systemctl --user -M hv-identity@ restart havora-identity-authelia.service && systemctl --user -M hv-vault@ restart havora-vault-vaultwarden.service && systemctl --user -M hv-dms@ restart havora-dms-paperless.service && havora-mail certsync && systemctl --user -M hv-mail@ restart havora-mail-bulwark.service && test ! -e /srv/hv/mail/tls/placeholder"
check "Alle Container healthy nach dem Neustart der Dienste" fc wait-healthy "$(now)" 600
mc smtp >/dev/null 2>&1
check "Mail: Soll-Records per RFC 2136 in Knot (Testaufbau)" mail_loc dns-publish "$domain"
sut "havora-mail dns --check >/dev/null 2>&1; systemctl start havora-mail-addressbook.service >/dev/null 2>&1"

echo "== Dokumentenarchiv: Aufbau"
check "Datasets dms/data, dms/media (1M), dms/consume, valkey; Eigentümer hv-dms" sut "zfs get -H -o value recordsize rpool/hv/dms/media | grep -qx 1M && zfs list rpool/hv/dms/data rpool/hv/dms/consume rpool/hv/valkey/data >/dev/null && test \$(stat -c %U /srv/hv/dms/media/documents) = hv-dms"
check "Umgebung 0600 hv-dms; kein Port 8010 mehr (nur Unix-Socket)" sut "test \"\$(stat -c '%a %U' /srv/hv/dms/paperless.env)\" = '600 hv-dms' && ! ss -Htln | awk '{print \$4}' | grep -qE ':(8010|8000)\$'"
check "Pod havora-dms: Paperless, Tika, Gotenberg; aus Paperless erreichbar" sut "names=\$($as_dms podman ps --filter pod=havora-dms --format '{{.Names}}' | grep '^havora-dms-' | grep -vx 'havora-dms-infra' | sort | xargs); echo \"Container im Pod: \$names\"; test \"\$names\" = 'havora-dms-gotenberg havora-dms-paperless havora-dms-tika' || exit 1; $as_dms podman exec havora-dms-paperless curl -sS -o /dev/null -w 'Gotenberg %{http_code}\\n' --max-time 10 http://127.0.0.1:3000/health | tee /dev/stderr | grep -q 'Gotenberg 200' || exit 1; $as_dms podman exec havora-dms-paperless curl -sS --max-time 10 http://127.0.0.1:9998/version | tee /dev/stderr | grep -q 'Apache Tika' && echo 'OK Gotenberg 127.0.0.1:3000 und Tika 127.0.0.1:9998 im Pod'"
check "Tika und Gotenberg vom Host nicht erreichbar (kein 127.0.0.1:8011/8012/9998)" sut "! curl -s -o /dev/null --max-time 5 http://127.0.0.1:8012/health && ! curl -s -o /dev/null --max-time 5 http://127.0.0.1:8011/version && ! curl -s -o /dev/null --max-time 5 http://127.0.0.1:9998/version && ! ss -Htln | awk '{print \$4}' | grep -qE ':(8011|8012|9998)\$' && echo 'OK keine Verbindung, kein Port'"
check "Socket /run/havora-proxy/dms/paperless.sock (Verzeichnis 0750 hv-dms:hv-proxy, Socket 666)" sut "test \"\$(stat -c '%a %U %G' /run/havora-proxy/dms)\" = '750 hv-dms hv-proxy' && test -S /run/havora-proxy/dms/paperless.sock && test \"\$(stat -c '%a' /run/havora-proxy/dms/paperless.sock)\" = 666"
check "Socket: nobody und hv-mail abgewiesen, Caddy (hv-proxy) erreicht Paperless" sut "p='import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])'; ! runuser -u nobody -- python3 -c \"\$p\" /run/havora-proxy/dms/paperless.sock 2>/dev/null && { ! id hv-mail >/dev/null 2>&1 || ! runuser -u hv-mail -- python3 -c \"\$p\" /run/havora-proxy/dms/paperless.sock 2>/dev/null; } && runuser -u hv-proxy -- python3 -c \"\$p\" /run/havora-proxy/dms/paperless.sock"
as_valkey="runuser -u hv-valkey -- env XDG_RUNTIME_DIR=/run/user/\$(id -u hv-valkey) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$(id -u hv-valkey)/bus"
vk="$as_valkey podman exec havora-valkey env -u REDISCLI_AUTH valkey-cli -h 127.0.0.1 --user dms --pass \"\$(cat /var/lib/havora/secrets/valkey_dms)\" --no-auth-warning"
check "Valkey: Nutzer dms nur mit Präfix dms:, ohne FLUSHALL; Port 6379 nur lokal" sut "$vk get fremd:x | grep -q NOPERM && $vk flushall | grep -q NOPERM && ss -Htln | awk '{print \$4}' | grep -E ':6379\$' | tr '\\n' ' ' | grep -qx '127.0.0.1:6379 '"
check "Paperless: Broker im Valkey mit Präfix (Schlüssel dms:*)" sut "$vk --scan --pattern 'dms:*' | grep -q '^dms:'"
check "OIDC-Client dms in Authelia nur für havora-dms-users/-admins, 2FA" sut "grep -q 'client_id: dms' /srv/hv/identity/authelia/configuration.yml && grep -A6 'havora_dms:' /srv/hv/identity/authelia/configuration.yml | grep -q 'policy: two_factor' && grep -A8 'havora_dms:' /srv/hv/identity/authelia/configuration.yml | grep -q 'group:havora-dms-users'"
check "Abgleich: AD-Gruppen, Dienstkonto havora-belege, Geräte-Passwort, Mailkonto in Paperless" sut "systemctl start havora-dms-sync.service && journalctl -q -u havora-dms-sync.service -n 5 --no-pager | tail -3 && samba-tool group show havora-dms-users >/dev/null && samba-tool group show havora-dms-admins >/dev/null && samba-tool user show havora-belege | grep -q 'mail: belege@$domain' && test \"\$(stat -c '%a %U' /var/lib/havora/secrets/dms_mailbox.json)\" = '600 root' && python3 -c 'import json; s=json.load(open(\"/var/lib/havora-dms/state.json\")); assert s[\"ok\"], s; print(\"OK\", s[\"mailbox\"][\"note\"], s[\"paperless\"])'"
check "Abgleich zweimal: Geräte-Passwort geprüft und behalten" sut "systemctl start havora-dms-sync.service && python3 -c 'import json; s=json.load(open(\"/var/lib/havora-dms/state.json\")); assert s[\"ok\"] and s[\"mailbox\"][\"note\"] == \"Geräte-Passwort vorhanden\", s; print(\"OK\", s[\"mailbox\"][\"note\"])'"
# Drei Dienste seit 0.8.0 (Dokumentenarchiv, Eingang, Verträge), alle OK
check "Status: Havora Dokumentenarchiv, Eingang und Verträge OK" sut "/usr/lib/check_mk_agent/local/havora | grep -E '^[0-9] \"Havora Dokumentenarchiv' | tee /dev/stderr | awk '{ n++ } !/^0 / { bad++ } END { exit !(n == 3 && !bad) }'"
check "Status ohne WARN/CRIT (außer Wiederherstellung)" status_ok
sut "havora status" >"$out-status.txt" 2>&1
sed 's/^/       /' "$out-status.txt"
check "Speicher nach dem Start" memory "nach Start"

echo "== Anmeldung per SSO (Authelia mit TOTP, von außen)"
check "AD-Nutzer e2e-anna (Domain Admins), e2e-bert, mit Mailadresse" id_e2e users
check "TOTP für e2e-anna (Code per Mail über Stalwart, IMAP)" id_e2e totp
check "TOTP für e2e-bert" id_e2e totp-bert
check "e2e-anna in havora-dms-users und havora-dms-admins" sut "samba-tool group addmembers havora-dms-users e2e-anna && samba-tool group addmembers havora-dms-admins e2e-anna"
check "Keine Passwort-Anmeldung (Oberfläche, Token-API)" dms_ext password-login
check "e2e-bert (nicht in den Gruppen): abgewiesen" dms_ext denied e2e-bert
check "e2e-anna: erste Anmeldung per SSO, Konto, Superuser (havora-dms-admins)" dms_ext sso e2e-anna admin
check "/admin von außen 403" dms_ext admin-extern
check "e2e-bert in havora-dms-users: Anmeldung, kein Superuser" sh -c "ssh $ssh_opts root@$ip 'samba-tool group addmembers havora-dms-users e2e-bert' && ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env DMS_ADDR=192.0.2.1 python3 /root/dms-e2e.py sso e2e-bert user'"

echo "== Eingänge"
check "PDF (nur Bild) über den Eingangsordner, OCR-Text erkannt" dms_loc consume Bananenkiste
check "Volltextsuche als e2e-bert findet das Kennwort (von außen)" dms_ext search e2e-bert Bananenkiste
check "Office: .docx, .odt, .eml (HTML) über den Eingangsordner, Text (Tika) und Archiv-PDF (Gotenberg)" dms_loc office Zitronen
check "Volltextsuche findet Text aus .docx, .odt und .eml (von außen)" dms_ext search e2e-bert ZitronenDocx ZitronenOdt ZitronenMail
check "Mail mit PDF-Anhang an belege@$domain landet in Paperless (SMTP von außen, IMAP vom Server)" dms_ext mail Kirschkuchen
check "Volltextsuche als e2e-anna findet den Mail-Anhang" dms_ext search e2e-anna Kirschkuchen
# Mail nur über Stalwart (Entscheidung 2026-12-05): Testmail aus Paperless an
# eine externe Adresse, über Stalwart an die Senke von havora_testkit.mailcheck
# (Smarthost 10.77.0.1:1025 aus havora.yaml); sie prüft DKIM beim Empfang,
# mailcheck check dann Received, DKIM-Signature und dkim=pass
check "Mail aus Paperless nur über Stalwart, DKIM der Domain gültig (mailcheck)" sut "{ python3 -c 'import dkim, dns.resolver' 2>/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -qq -y python3-dkim python3-dnspython >/dev/null; } && { systemctl is-active -q e2e-mailcheck-sink.service || systemd-run --unit=e2e-mailcheck-sink python3 /root/mailcheck.py sink --listen 10.77.0.1:1025 --dir /root/smtp-sink --timeout 7200 >/dev/null; } && t=\$(date +%s) && $as_dms podman exec havora-dms-paperless python3 /usr/src/paperless/src/manage.py sendtestemail pruefung@senke.test >/dev/null && python3 /root/mailcheck.py check --domain $domain --subject 'Test email from' --since \$t --wait 120 /root/smtp-sink"
check "Kalender-Feed: Vertrag von e2e-anna, Rechte, 404, kein Token im Journal, Sperren" dms_loc calendar Bananenkiste e2e-anna e2e-bert
check "Kalender-Feed von außen wie dms.web (public: 200)" dms_ext calendar-extern e2e-anna
check "Erinnerungen: Eigentümer + Gruppe mit Bearbeitungsrecht einzeln, Gewährleistung, Versand über Stalwart, keine Doppelten" dms_loc reminders havora-dms-users e2e-bert
check "Mail bleibt im Postfach, markiert (IMAP-Schlüsselwort havora-dms)" sut "python3 - <<'PY'
import imaplib, json, ssl
box = json.load(open('/etc/havora/dms-sync.json'))['mailbox']
pw = json.load(open('/var/lib/havora/secrets/dms_mailbox.json'))['password']
class I(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(imaplib.IMAP4._create_socket(self, timeout), server_hostname=box['imap_host'])
c = I('127.0.0.1', 4993, ssl_context=ssl.create_default_context(cafile='/root/e2e-acme-root.pem'))
c.login(box['address'], pw)
c.select('INBOX')
typ, data = c.search(None, 'KEYWORD', 'havora-dms')
n = len(data[0].split())
assert n >= 1, data
print('OK', n, 'Mail(s) mit Schlüsselwort havora-dms im Posteingang')
PY"
check "Spamordner wird nicht übernommen" dms_loc spam-left Pflaumenmus
check "Status: WARN für ungelesene Mail im Spamordner (älter als 7 Tage)" sut "/usr/lib/check_mk_agent/local/havora | grep '\"Havora Dokumentenarchiv Eingang\"' | tee /dev/stderr | grep -q '^1 .*ungelesene Mail(s) älter als 7 Tage im Spamordner'"
check "Spamordner gesichtet: Mail gelesen, Status wieder OK" sh -c "ssh $ssh_opts root@$ip 'cd /; DMS_ADDR=127.0.0.1 python3 /root/dms-e2e.py spam-read' && ssh $ssh_opts root@$ip '/usr/lib/check_mk_agent/local/havora' | grep -q '^0 \"Havora Dokumentenarchiv Eingang\"'"
check "Speicher nach Anmeldung und Verarbeitung" memory "nach Verarbeitung"

echo "== CrowdSec"
check "Parser paperless-ngx-logs installiert, Erfassung eingetragen" sut "cscli parsers list -o raw | grep -q '^andreasbrett/paperless-ngx-logs,' && cscli scenarios list -o raw | grep -q '^andreasbrett/paperless-ngx-bf,' && test -f /etc/crowdsec/acquis.d/havora-dms.yaml"
check "Falsche Anmeldungen an der API (von 192.0.2.7)" sut "ip netns exec extern env DMS_ADDR=192.0.2.1 python3 /root/dms-e2e.py bruteforce 7"
check "Fehlversuche im Log mit Client-Adresse" sut "journalctl -q CONTAINER_NAME=havora-dms-paperless --since -5min | grep -q 'Login failed for user .e2e-angreifer'"
check "Fehlversuche geparst (paperless-ngx-logs)" sut "timeout 120 sh -c 'until cscli metrics show parsers | grep \" andreasbrett/paperless-ngx-logs \" | awk -F\"|\" \"{exit !(\\\$4+0>0)}\"; do sleep 5; done'"
check "Sperre für 192.0.2.7 (paperless-ngx-bf)" sut "timeout 120 sh -c 'until cscli decisions list -i 192.0.2.7 -o raw | grep -q paperless-ngx; do sleep 5; done'"
# Für die Auswertung: Adresse im Log, Alarme und Entscheidungen der Engine
sut "journalctl -q -o cat CONTAINER_NAME=havora-dms-paperless --since -10min | grep 'Login failed' | tail -2; cscli alerts list -o raw 2>&1 | tail -4; cscli decisions list -o raw 2>&1 | tail -4" 2>/dev/null | sed 's/^/       Sperre: /'
mc entsperren 192.0.2.7 >/dev/null 2>&1

echo "== Status"
check "Status ohne WARN/CRIT (außer Wiederherstellung)" status_ok
check "Idempotenz nach den Prüfungen" idempotent

echo "== Neustart, Entsperren über Tang"
t0=$(date +%s)
sut "systemctl reboot" 2>/dev/null
check "Testserver wieder erreichbar" wait_sut
check "rpool/hv entsperrt (Tang)" sut "timeout 120 sh -c 'until test \$(zfs get -H -o value keystatus rpool/hv) = available; do sleep 3; done'"
check "Alle Container healthy (≤ 15 min)" reboot_healthy "$t0"
# Testaufbau übersteht den Neustart nicht: Namespaces, Test-SMTP, Soll-Records in Knot.
# Auch die LAN-Karte hv-lan (access.internal_interfaces): ohne sie fehlt
# 192.168.77.1 in den internen Netzen und apply -n will das Caddyfile ändern
sut "bash /root/e2e/checks.sh netze >/dev/null 2>&1; bash /root/e2e/proxy-checks.sh lannetz >/dev/null 2>&1; bash /root/e2e/checks.sh smtp >/dev/null 2>&1"
mail_loc dns-publish "$domain" >/dev/null 2>&1
sut "havora-mail dns --check >/dev/null 2>&1"
check "apply -n nach Neustart leer" idempotent
check "Anmeldung per SSO nach Neustart, Suche findet beide Dokumente" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env DMS_ADDR=192.0.2.1 python3 /root/dms-e2e.py search e2e-anna Bananenkiste && ip netns exec extern env DMS_ADDR=192.0.2.1 python3 /root/dms-e2e.py search e2e-anna Kirschkuchen'"
check "Eingangsordner nach Neustart" dms_loc consume Apfelstrudel
check "Office nach Neustart (Pod neu aufgebaut)" dms_loc office Holunder
check "Tika und Gotenberg nach Neustart vom Host nicht erreichbar" sut "! curl -s -o /dev/null --max-time 5 http://127.0.0.1:8012/health && ! curl -s -o /dev/null --max-time 5 http://127.0.0.1:8011/version && ! ss -Htln | awk '{print \$4}' | grep -qE ':(8011|8012|9998)\$'"
check "Status nach Neustart ohne WARN/CRIT (außer Wiederherstellung)" sh -c "for i in \$(seq 18); do ssh $ssh_opts root@$ip \"bash /root/e2e/full-checks.sh status 'Havora Wiederherstellung'\" >/dev/null 2>&1 && exit 0; sleep 10; done; ssh $ssh_opts root@$ip \"bash /root/e2e/full-checks.sh status 'Havora Wiederherstellung'\""
check "Speicher nach Neustart" memory "nach Neustart"
check "Kalender-Feed nach Neustart, nach Sperre des AD-Kontos weg (zuletzt: sperrt e2e-anna)" dms_loc calendar-locked e2e-anna
sut "$as_dms podman exec havora-dms-paperless sh -c 'du -sh /usr/src/paperless/media /usr/src/paperless/data'" 2>/dev/null | sed 's/^/       Belegung: /'

sut "cat /root/speicher.tsv" >"$out-speicher.tsv" 2>/dev/null
if [ "$keep" != --keep ]; then
	qm stop "$vmid" >/dev/null 2>&1
	qm destroy "$vmid" --purge >/dev/null
	echo "== VM $vmid gelöscht"
fi
echo "== Messwerte"
sed 's/^/       /' "$out-messung.txt"
if [ -s "$out-speicher.tsv" ]; then
	echo "== Speicher je Dienst in MiB (MemoryCurrent; Tabelle $out-speicher.tsv)"
	python3 - "$out-speicher.tsv" <<'PY'
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1]), delimiter="\t"))
phases = list(dict.fromkeys(r["phase"] for r in rows))
keys = list(dict.fromkeys((r["nutzer"], r["unit"]) for r in rows))
val = {(r["phase"], r["nutzer"], r["unit"]): r for r in rows}
print("       " + "Dienst".ljust(46) + "".join(p.rjust(18) for p in phases) + "  Spitze  Grenze")
for n, u in keys:
    cells = [val.get((p, n, u), {}).get("current_mib", "") for p in phases]
    last = next((val[(p, n, u)] for p in reversed(phases) if (p, n, u) in val), {})
    print("       " + f"{n}/{u}"[:46].ljust(46) + "".join(c.rjust(18) for c in cells)
          + f"  {last.get('peak_mib', '-'):>6}  {last.get('max_mib', '-'):>6}")
PY
fi
echo "== Ergebnis: $failed Fehler"
[ "$failed" -eq 0 ]
