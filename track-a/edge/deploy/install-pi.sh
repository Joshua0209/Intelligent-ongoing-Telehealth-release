#!/usr/bin/env bash
# Installs the Track A edge services on this Raspberry Pi so that it collects from the UNO and uploads to
# the cloud from boot on: user, venv, environment file, systemd units, pairing, then enable and start.
# Run it ON the Pi, as root, from the track-a/edge directory (push-to-pi.sh copies that directory over
# and calls this from your computer).
#
#   sudo ./deploy/install-pi.sh --device-id uno-001 --deployment-id install-042 \
#       --cloud-url https://<alb>:8443 --root-ca ./root_ca.crt --reporter-id rp-001
#
# Pairing needs a claim token (cloud/deploy/aws/register-pi.sh prints one). It is read from
# TELEHEALTH_CLAIM_TOKEN, else from a silent prompt, else from one line on standard input. Pairing is
# skipped when /var/lib/telehealth-edge/identity already holds an identity; --re-enroll pairs again.
# Rerunning is safe: it reinstalls the code, rewrites the environment file and restarts the three services.
set -euo pipefail

src="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
prefix=/opt/telehealth-edge
state=/var/lib/telehealth-edge
env_file=/etc/telehealth-edge.env
unit_dir=/etc/systemd/system
service_user=telehealth

device_id=
deployment_id=
cloud_url=
root_ca=
reporter_id=
serial_port=
re_enroll=0

usage() {
  sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//' >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --device-id) device_id="$2"; shift 2 ;;
    --deployment-id) deployment_id="$2"; shift 2 ;;
    --cloud-url) cloud_url="$2"; shift 2 ;;
    --root-ca) root_ca="$2"; shift 2 ;;
    --reporter-id) reporter_id="$2"; shift 2 ;;
    --serial-port) serial_port="$2"; shift 2 ;;
    --re-enroll) re_enroll=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done

[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
for v in device_id deployment_id cloud_url root_ca reporter_id; do
  [ -n "${!v}" ] || { echo "missing --${v//_/-}" >&2; usage; }
done
[ -f "$root_ca" ] || { echo "root CA not found: $root_ca" >&2; exit 1; }
[ -f "$src/pyproject.toml" ] || { echo "run from the track-a/edge directory (no pyproject.toml in $src)" >&2; exit 1; }
case "$cloud_url" in https://*) ;; *) echo "--cloud-url must start with https://" >&2; exit 1 ;; esac
# The provisioning listener is the same host on 8444; a custom URL pair is a Terraform-output concern.
provision_url="${cloud_url%:8443}:8444"
[ "$provision_url" != "$cloud_url:8444" ] || { echo "--cloud-url must end in :8443 (the mTLS listener)" >&2; exit 1; }

# The serial path must be the by-id one so that the identity survives a different USB port.
if [ -z "$serial_port" ]; then
  mapfile -t found < <(ls /dev/serial/by-id/*Arduino* 2>/dev/null || true)
  if [ "${#found[@]}" -ne 1 ]; then
    echo "found ${#found[@]} Arduino serial devices under /dev/serial/by-id; pass --serial-port" >&2
    exit 1
  fi
  serial_port="${found[0]}"
fi
[ -e "$serial_port" ] || { echo "serial port not found: $serial_port" >&2; exit 1; }

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11 or newer is required" >&2; exit 1; }

echo "== user and directories"
id "$service_user" >/dev/null 2>&1 || useradd --system --home-dir "$state" --no-create-home --groups dialout "$service_user"
usermod -aG dialout "$service_user"
install -d -o "$service_user" -g "$service_user" -m 0755 "$state"
install -d -m 0755 "$prefix"

echo "== code and venv"
[ -x "$prefix/.venv/bin/python" ] || python3 -m venv "$prefix/.venv"
"$prefix/.venv/bin/pip" install --quiet --upgrade "$src"

echo "== environment file $env_file"
install -m 0644 /dev/null "$env_file.new"
cat > "$env_file.new" <<EOF
# Written by deploy/install-pi.sh; rerunning the script overwrites it.
TELEHEALTH_DB=$state/telemetry.db
TELEHEALTH_DEVICE_ID=$device_id
TELEHEALTH_ORIGIN=hardware
TELEHEALTH_SERIAL_PORT=$serial_port
TELEHEALTH_CLOCK=timedatectl
TELEHEALTH_DEFAULT_INTERVAL_MS=5000
TELEHEALTH_DEPLOYMENT_ID=$deployment_id
TELEHEALTH_CLOUD_URL=$cloud_url
TELEHEALTH_IDENTITY_DIR=$state/identity
EOF
mv "$env_file.new" "$env_file"

echo "== root CA"
install -o "$service_user" -g "$service_user" -m 0644 "$root_ca" "$state/root_ca.crt"

echo "== pairing"
identity="$state/identity/identity.pem"
if [ -f "$identity" ] && [ "$re_enroll" = 0 ]; then
  echo "already paired ($identity); --re-enroll to pair again"
else
  token="${TELEHEALTH_CLAIM_TOKEN:-}"
  if [ -z "$token" ]; then
    read -rsp "claim token: " token || true
    echo
  fi
  [ -n "$token" ] || { echo "no claim token (TELEHEALTH_CLAIM_TOKEN, prompt or stdin)" >&2; exit 1; }
  TELEHEALTH_CLAIM_TOKEN="$token" runuser -u "$service_user" --whitelist-environment=TELEHEALTH_CLAIM_TOKEN -- \
    "$prefix/.venv/bin/telehealth-edge" enroll \
      --provision-url "$provision_url" --reporter-id "$reporter_id" \
      --ca-cert "$state/root_ca.crt" --identity-dir "$state/identity"
  unset token
fi

echo "== systemd units"
install -m 0644 "$src"/systemd/telehealth-collector.service "$src"/systemd/telehealth-uplink.service \
  "$src"/systemd/telehealth-heartbeat.service "$unit_dir/"
systemctl daemon-reload
systemctl enable telehealth-collector telehealth-uplink telehealth-heartbeat
# The units read the environment file only at start, so restart rather than start.
systemctl restart telehealth-collector telehealth-uplink telehealth-heartbeat

sleep 3
systemctl is-active telehealth-collector telehealth-uplink telehealth-heartbeat
echo "installed. logs: journalctl -u telehealth-collector -u telehealth-uplink -u telehealth-heartbeat -f"
