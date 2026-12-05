#!/bin/sh
# Eingabe für tests/vm/run-e2e.sh zusammenstellen (lokal, mit podman):
# Pakete, die noch nicht in havora-testing sind, aus den Repos bauen
# (debian:trixie): dieses Repo und auf Wunsch havora-core, havora-postgres
# (Repo freehold-db), havora-valkey; alle anderen Pakete kommen auf dem Testserver aus havora-testing (apt). Dazu die
# Testdateien der anderen Repos.
#
# Aufruf: eingabe.sh <arbeitsbereich> <ziel>
#   <arbeitsbereich>: Verzeichnis mit freehold-core, -db, -valkey, -proxy, -identity,
#     -crowdsec, -mail und -vm (Git-Repos)
#   REF (Standard origin/main): Stand der Testdateien
#   REF_CORE, REF_DB, REF_VALKEY: Stand für die gebauten Pakete (Standard
#     origin/main); BUILD="core db valkey": welche Pakete außer havora-dms
#     gebaut werden (Standard leer: alle aus havora-testing)
set -eu
ws=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
ref=${REF:-origin/main}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
rm -f "$out"/*.deb "$out/staende.txt"

build() {
	name=$1
	src=$2
	mkdir -p "$work/$name"
	podman run --rm --security-opt label=disable -v "$src:/src:ro" -v "$work/$name:/out" docker.io/library/debian:trixie sh -c '
		set -e
		apt-get update -qq >/dev/null
		DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends build-essential debhelper fakeroot dh-python python3 python3-jinja2 python3-jsonschema python3-yaml >/dev/null
		cp -a /src /b && cd /b && dpkg-buildpackage -us -uc -b >/tmp/bau.log 2>&1 || { tail -20 /tmp/bau.log; exit 1; }; cp ../*.deb /out/'
	cp "$work/$name"/*.deb "$out/"
}

export_ref() {
	mkdir -p "$work/src-$(basename "$1")"
	git -C "$1" archive "$2" | tar -x -C "$work/src-$(basename "$1")"
	echo "$work/src-$(basename "$1")"
}

for b in ${BUILD-}; do
	r=$(echo "REF_$b" | tr '[:lower:]' '[:upper:]')
	rb=origin/main
	eval "rb=\${$r:-origin/main}"
	build "$b" "$(export_ref "$ws/freehold-$b" "$rb")"
	echo "freehold-$b $(git -C "$ws/freehold-$b" rev-parse --short "$rb") (Paket gebaut)" >>"$out/staende.txt"
done
build dms "$repo"
echo "freehold-dms $(git -C "$repo" rev-parse --short HEAD 2>/dev/null || echo Arbeitsstand) (Paket gebaut)" >>"$out/staende.txt"

# take <repo> <pfad im repo> [<zielname>]
take() {
	git -C "$ws/freehold-$1" show "$ref:$2" >"$out/${3:-$(basename "$2")}"
}
take proxy tests/vm/checks.sh proxy-checks.sh
take proxy tests/vm/backend.py
take identity tests/vm/identity-e2e.py
take identity tests/vm/smtp-sink.py
# Prüfhelfer Mail über Stalwart/DKIM (havora-core >= 0.177.0, Testkit)
git -C "$ws/freehold-core" show "$ref:havora_testkit/mailcheck.py" >"$out/mailcheck.py"
take crowdsec upstream/apt-source.sh crowdsec-apt-source.sh
take crowdsec share/keyrings/havora-thirdparty.asc
take mail tests/vm/mail-e2e.py
take mail tests/vm/e2e-extra.sh
take vm proxmox/sut-prepare.sh
take vm proxmox/bashclub-os-sut.sh
take vm proxmox/s1/crowdsec-checks.sh
take vm proxmox/minimal/checks.sh
take vm proxmox/full/quelle.sh
take vm proxmox/full/full-checks.sh
for r in core proxy identity crowdsec mail vm; do
	echo "freehold-$r $(git -C "$ws/freehold-$r" rev-parse --short "$ref") (Testdateien)" >>"$out/staende.txt"
done
cp "$here/havora.yaml" "$here/dms-e2e.py" "$here/images.sh" "$out/"
ls "$out"
cat "$out/staende.txt"
