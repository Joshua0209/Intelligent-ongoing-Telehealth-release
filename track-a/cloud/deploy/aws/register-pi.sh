#!/usr/bin/env bash
# Registers one Pi and its UNO in the deployed control store and issues the pairing token, in a single
# Fargate task, then prints the commands to run on the Pi. The same admin commands as the README's step 3,
# without one task start (about a minute) per command.
#
#   register-pi.sh [--tenant t1] [--deployment install-042] [--device uno-001] [--reporter rp-001]
#   register-pi.sh --claim-only [--reporter rp-001]     a new token for a registered Pi (expired, or re-pairing)
#
# The registrations are plain inserts: running the full form twice for the same ids fails on the first
# insert and changes nothing. The task never prints the token (its log is in CloudWatch): it writes it to a
# Secrets Manager secret, which this script reads with your credentials, deletes, and shows once. The token is
# single-use and expires after 24 hours.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tenant=t1
deployment=install-042
device=uno-001
reporter=rp-001
claim_only=0

while [ $# -gt 0 ]; do
  case "$1" in
    --tenant) tenant="$2"; shift 2 ;;
    --deployment) deployment="$2"; shift 2 ;;
    --device) device="$2"; shift 2 ;;
    --reporter) reporter="$2"; shift 2 ;;
    --claim-only) claim_only=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# The ids are spliced into a shell script that runs in the container; refuse anything but plain names. The
# 64-character limit is the Pi's (device and deployment ids) and the certificate common name's (reporter id):
# a longer id registers here and then fails on the Pi.
for id in "$tenant" "$deployment" "$device" "$reporter"; do
  if ! [[ "$id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
    echo "invalid id '$id': 1 to 64 characters of letters, digits, '.', '_' and '-'" >&2
    exit 2
  fi
done

# A secret name nothing has used, under the prefix the admin task role may create in (iam.tf).
run_task="$(terraform -chdir="$here" output -json run_task)"
region="$(jq -r .region <<<"$run_task")"
secret_id="$(jq -r .issued_secret_prefix <<<"$run_task")claim-$reporter-$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"

admin="telehealth-cloud admin"
claim="$admin claim $reporter --deliver-to-secret $secret_id"
if [ "$claim_only" = 1 ]; then
  script="$claim"
else
  script="$admin add-tenant $tenant --name $tenant
$admin add-deployment $deployment --tenant $tenant --name $deployment
$admin add-device $device --tenant $tenant
$admin add-reporter $reporter --tenant $tenant
$admin assign --reporter $reporter --device $device --deployment $deployment
$claim"
fi

if ! output="$("$here/run-task.sh" --sh "$script")"; then
  printf '%s\n' "$output" >&2
  echo "registration failed; commands before the failing one ran, so a rerun of the full form fails on them" >&2
  echo "a secret named $secret_id may exist: delete it if so (README, tokens)" >&2
  exit 1
fi
# The secret holds the token and nothing else. It is deleted as soon as it is read, so a token that is lost
# from the terminal is re-issued with --claim-only, never recovered.
if ! token="$(aws secretsmanager get-secret-value --region "$region" --secret-id "$secret_id" \
  --query SecretString --output text 2>&1)"; then
  printf '%s\n' "$output" >&2
  echo "could not read the claim token from the secret $secret_id: $token" >&2
  echo "the task may still have registered everything: do not rerun the full form; run: $0 --claim-only --reporter $reporter" >&2
  exit 1
fi
aws secretsmanager delete-secret --region "$region" --secret-id "$secret_id" --force-delete-without-recovery >/dev/null

provision_url="$(terraform -chdir="$here" output -raw provision_url)"
device_url="$(terraform -chdir="$here" output -raw device_url)"
# Terraform reads the CA from var.pki_dir when it is set; this is the default location.
root_ca="$here/.pki/root_ca.crt"

# The token goes in through a silent prompt and a preserved variable, not the command line: argv and the
# environment assignment would land in the shell history and in sudo's log, and an unspent token stays valid.
cat <<EOF

Registered. Copy the project root CA ($root_ca, or the root_ca.crt in your pki_dir) to the Pi and install it:

  sudo install -D -m 0644 root_ca.crt /var/lib/telehealth-edge/root_ca.crt

Pair the Pi. The token is below; paste it at the silent prompt:

  claim_token: $token

  read -rs -p 'claim token: ' TELEHEALTH_CLAIM_TOKEN; export TELEHEALTH_CLAIM_TOKEN
  sudo --preserve-env=TELEHEALTH_CLAIM_TOKEN -u telehealth /opt/telehealth-edge/.venv/bin/telehealth-edge enroll \\
      --provision-url $provision_url --reporter-id $reporter \\
      --ca-cert /var/lib/telehealth-edge/root_ca.crt --identity-dir /var/lib/telehealth-edge/identity
  unset TELEHEALTH_CLAIM_TOKEN
EOF

if [ "$claim_only" = 1 ]; then
  echo
  echo "(claim only: /etc/telehealth-edge.env keeps its existing settings)"
  exit 0
fi

cat <<EOF

Then set these in /etc/telehealth-edge.env:

  TELEHEALTH_DEVICE_ID=$device
  TELEHEALTH_DEPLOYMENT_ID=$deployment
  TELEHEALTH_CLOUD_URL=$device_url
  TELEHEALTH_IDENTITY_DIR=/var/lib/telehealth-edge/identity

and start the services. The units read the file only at start, so restart the ones that already run:

  sudo systemctl enable telehealth-uplink telehealth-heartbeat
  sudo systemctl restart telehealth-collector telehealth-uplink telehealth-heartbeat
EOF
