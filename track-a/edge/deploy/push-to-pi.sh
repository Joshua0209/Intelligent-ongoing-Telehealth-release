#!/usr/bin/env bash
# From your computer: copies track-a/edge and the project root CA to the Pi and runs deploy/install-pi.sh
# there under sudo. Everything after `--` goes to install-pi.sh unchanged.
#
#   push-to-pi.sh --host rpi --root-ca ../cloud/deploy/aws/.pki/root_ca.crt \
#       -- --device-id uno-001 --deployment-id install-042 --reporter-id rp-001 \
#          --cloud-url https://<alb>:8443
#
# The claim token is asked for on the Pi (silent prompt). When standard input is not a terminal, the first
# line of it is the token instead, so it never lands in argv or shell history.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
host=
key=
root_ca=

while [ $# -gt 0 ]; do
  case "$1" in
    --host) host="$2"; shift 2 ;;
    --key) key="$2"; shift 2 ;;
    --root-ca) root_ca="$2"; shift 2 ;;
    --) shift; break ;;
    *) echo "unknown argument: $1 (install-pi.sh arguments go after --)" >&2; exit 2 ;;
  esac
done
[ -n "$host" ] && [ -n "$root_ca" ] || { echo "usage: push-to-pi.sh --host user@pi [--key file] --root-ca file -- <install-pi.sh args>" >&2; exit 2; }
[ -f "$root_ca" ] || { echo "root CA not found: $root_ca" >&2; exit 1; }

ssh_opts=(-o ConnectTimeout=10)
[ -z "$key" ] || ssh_opts+=(-i "$key")
tty_opt=()
[ -t 0 ] && tty_opt=(-t)

remote=telehealth-edge-src
rsync -a --delete -e "ssh ${ssh_opts[*]}" \
  --exclude .venv --exclude __pycache__ --exclude .pytest_cache --exclude '*.egg-info' \
  "$here/" "$host:$remote/"
scp "${ssh_opts[@]}" -q "$root_ca" "$host:$remote/root_ca.crt"

quoted=
for a in "$@"; do quoted+=" $(printf '%q' "$a")"; done
# shellcheck disable=SC2029  # the arguments are quoted on purpose and expand here
ssh "${ssh_opts[@]}" ${tty_opt[@]+"${tty_opt[@]}"} "$host" \
  "cd $remote && sudo ./deploy/install-pi.sh --root-ca ./root_ca.crt$quoted"
