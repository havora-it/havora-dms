#!/bin/sh
# Lint, Tests, Paketbau und Installationstest in Debian (als root, verändert
# das System: nur in einem Wegwerf-Container). Aufruf aus
# tests/run-in-container.sh (podman) oder direkt im CI-Container.
# $1: Quellverzeichnis (Standard: dieses Repo)
set -eu
src=$(cd "${1:-$(dirname "$0")/..}" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
	build-essential shellcheck pyflakes3 gitleaks python3-pytest python3-jinja2 python3-jsonschema \
	python3-yaml debhelper devscripts lintian fakeroot >/dev/null
cp -a "$src" /build && cd /build
sh tests/lint.sh
# havora.safefs aus havora-core (>= 0.79.0) für die Tests: Klon von
# freehold-core (HAVORA_CORE_SRC; der Workflow klont main, lokal
# tests/run-in-container.sh mit HAVORA_CORE_SRC)
PYTHONPATH="${HAVORA_CORE_SRC:?HAVORA_CORE_SRC fehlt: Klon von freehold-core (havora.safefs)}" HAVORA_CORE_LIB="$HAVORA_CORE_SRC" \
	python3 -m pytest -q -p no:cacheprovider tests
dpkg-buildpackage -us -uc -b >/dev/null
lintian --fail-on error,warning ../havora-dms_*.deb
# Platzhalter für havora-core, havora-identity, havora-host, havora-postgres, havora-valkey,
# havora-proxy (eigene Repos) und
# podman (der Installationstest startet keinen Container). Version ist die
# Mindestversion aus debian/control
for p in havora-core havora-identity havora-host havora-postgres havora-valkey havora-proxy podman; do
	v=$(sed -n "s/.*$p (>= \([^)]*\)).*/\1/p" debian/control | head -n1)
	mkdir -p /tmp/$p/DEBIAN
	printf "Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: Test <test@example.org>\nDescription: Platzhalter\n" $p "${v:-0.0.0}" > /tmp/$p/DEBIAN/control
	dpkg-deb -b /tmp/$p /tmp/$p.deb >/dev/null
done
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y /tmp/havora-core.deb /tmp/havora-identity.deb /tmp/havora-host.deb /tmp/havora-postgres.deb \
	/tmp/havora-valkey.deb /tmp/havora-proxy.deb /tmp/podman.deb >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y ../havora-dms_*.deb >/dev/null
for f in module.yaml schema.json crowdsec/hub.txt quadlet/havora-dms.pod quadlet/havora-dms-paperless.container \
	quadlet/havora-dms-tika.container quadlet/havora-dms-gotenberg.container templates/paperless.env.j2 \
	templates/proxy.caddy.j2 templates/acquis.yaml.j2 templates/sync.json.j2 lib/paperless_setup.py \
	lib/contracts_job.py lib/havora_contracts.py lib/busy_tasks.py; do
	test -f "/usr/share/havora/modules/dms/$f"
done
for f in status sync branding contracts busy-processing; do
	test -x "/usr/share/havora/modules/dms/bin/$f"
done
test -f /usr/lib/systemd/system/havora-dms-sync.service
test -f /usr/lib/systemd/system/havora-dms-sync.timer
test -f /usr/lib/systemd/system/havora-dms-contracts.service
test -f /usr/lib/systemd/system/havora-dms-contracts.timer
# Verzeichnis des Sockets (ab 0.6.0): Unit und tmpfiles-Zeile
test -f /usr/lib/systemd/system/havora-dms-rundir.service
grep -qx 'd /run/havora-proxy/dms 0750 hv-dms hv-proxy -' /usr/lib/tmpfiles.d/havora-dms.conf
echo "Installationstest OK"
