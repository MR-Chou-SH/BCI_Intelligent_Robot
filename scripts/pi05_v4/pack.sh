#!/usr/bin/env bash
# Assemble one uploadable shell script from a strict allowlist. No Git metadata or credentials.
set -euo pipefail
cd "$(dirname "$0")/../.."
cat <<'HEADER'
#!/usr/bin/env bash
set -euo pipefail
umask 077
root=${PI05_HOME:-/root/sj-tmp/kitchen-pi05-v4}
mkdir -p "$root"
app=$(mktemp -d "$root/app.XXXXXXXX")
base64 -d <<'PAYLOAD' | tar xzf - -C "$app"
HEADER
tar czf - scripts/pi05_v4/{deploy.sh,fetch.py,probe.py,weights.txt} \
    integration/kitchen/{__init__.py,vla/{__init__.py,images.py,cameras_left.json,protocol.py,server.py,openpi_backend.py}} | base64
echo 'PAYLOAD'
echo 'exec bash "$app/scripts/pi05_v4/deploy.sh" "$@"'
