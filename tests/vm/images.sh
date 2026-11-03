#!/bin/sh
# Nur E2E (tests/vm/run-e2e.sh): Images, die freehold-images noch nicht
# veröffentlicht hat (havora-valkey/valkey, havora-dms/paperless, -tika,
# -gotenberg), liegen unsigniert in der Test-Registry unter dms-e2e/….
# Podman zieht sie dort statt unter dem kanonischen Namen; erzwingt
# policy.json Signaturen, gilt für genau diese eine Ausnahme.
# Ohne Argument: nichts tun (Images aus freehold-images).
set -eu
[ "${1:-}" = override ] || exit 0
images="havora-valkey/valkey havora-dms/paperless havora-dms/tika havora-dms/gotenberg"
{
	echo "# Nur E2E havora-dms: unveröffentlichte Images aus der Test-Registry"
	for i in $images; do
		printf '\n[[registry]]\nprefix = "registry.havora-it.de/%s"\nlocation = "registry.havora-it.de/dms-e2e/%s"\ninsecure = true\n' "$i" "$i"
	done
} >/etc/containers/registries.conf.d/98-e2e-dms.conf
# shellcheck disable=SC2086 # Liste der Images
python3 - $images <<'PY'
import json, sys
path = "/etc/containers/policy.json"
p = json.load(open(path))
docker = p.setdefault("transports", {}).setdefault("docker", {})
if any(k.startswith("registry.havora-it.de") for k in docker):
    for name in sys.argv[1:]:
        for prefix in ("registry.havora-it.de/", "registry.havora-it.de/dms-e2e/"):
            docker[prefix + name] = [{"type": "insecureAcceptAnything"}]
    json.dump(p, open(path, "w"), indent=2)
    print("policy.json: Ausnahme für die Test-Images")
else:
    print("policy.json: keine Signaturpflicht für registry.havora-it.de")
PY
