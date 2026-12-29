#!/usr/bin/env bash
# Issues a new load-balancer server certificate from the project CA that bootstrap-pki.sh already created
# in .pki/, so a deployed environment can change the names its listeners answer to (a new domain, app.<domain>
# for an environment bootstrapped before the Query API, the region's load balancer name) or replace a
# certificate nearing its one-year end, without touching what the Pi trusts. Needs Docker and openssl.
#
#   renew-server-cert.sh [--role app|device] [--region ap-southeast-2] [--domain example.org] [--san NAME]...
#                        [--out DIR] [--min-days 30]
#   renew-server-cert.sh --check [--role app|device|all] [same names] [--out DIR] [--min-days 30]
#
# --role app (default)  app-server.{crt,key}, app-server-chain.crt: the :8445 Query API listener.
#                       app.<domain> and *.<region>.elb.amazonaws.com.
# --role device         server.{crt,key}, server-chain.crt: the :8443 mTLS and :8444 pairing listeners.
#                       device.<domain>, provision.<domain> and *.<region>.elb.amazonaws.com.
# --region, --domain    As for bootstrap-pki.sh; use the module's `region` and `domain`. Without --domain the
#                       certificate is issued for telehealth.test names (bootstrap-pki.sh's default) and the
#                       check expects only the load balancer's wildcard. --san adds any other name.
# --check               Issues nothing. Runs check-server-cert.sh on the files in --out: the preflight to run
#                       before `terraform apply`. --role all (the default here) checks both certificates.
#
# The CA is read, never changed: the root, the intermediate, their keys and client-ca.pem (the device
# listener's trust bundle) are mounted read-only, and the new leaf is checked against them before any file of
# --out is replaced. The previous files go to <out>/backup/<role>-<UTC time>-<pid>/ (0700) first; the new
# generation is then renamed into place as chain, certificate, key. If anything fails part way, the previous
# generation is restored from that backup and the script says so. Run `terraform apply` afterwards; only the
# listeners that use the replaced certificate change.
set -euo pipefail
umask 077

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
role=""
region=ap-southeast-2
domain=""
extra=()
out="$here/.pki"
min_days=30
check_only=0
image="${STEP_CA_IMAGE:-smallstep/step-ca:0.30.2}"

die() {
  echo "$*" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --check) check_only=1; shift ;;
    --role | --region | --domain | --san | --out | --min-days)
      [ $# -ge 2 ] || die "$1 needs a value"
      case "$1" in
        --role) role="$2" ;;
        --region) region="$2" ;;
        --domain) domain="$2" ;;
        --san) extra+=("$2") ;;
        --out) out="$2" ;;
        --min-days) min_days="$2" ;;
      esac
      shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done

if [ -z "$role" ]; then
  if [ "$check_only" = 1 ]; then role=all; else role=app; fi
fi
case "$role" in
  app | device) ;;
  all) [ "$check_only" = 1 ] || die "--role all only works with --check: issue one certificate at a time" ;;
  *) die "--role must be app, device or all" ;;
esac
[ -f "$out/intermediate_ca_key" ] || die "$out holds no CA: run bootstrap-pki.sh first"
out="$(cd "$out" && pwd)"

# The names a role's certificate must carry. The wildcard is the load balancer's own DNS name, which is what
# terraform output prints when there is no hosted zone.
role_names() {
  case "$1" in
    app) printf '%s\n' "app.$2" ;;
    device) printf '%s\n' "device.$2" "provision.$2" ;;
  esac
}

fixed_names() {
  printf '%s\n' "*.$region.elb.amazonaws.com" ${extra[@]+"${extra[@]}"}
}

names_for() {
  role_names "$1" "${domain:-telehealth.test}"
  fixed_names
}

# What the check insists on. Without --domain the telehealth.test names are only placeholders for whatever
# domain the certificate was issued for, so only they are left out: the wildcard and every --san still count.
expectations_for() {
  if [ -n "$domain" ]; then
    role_names "$1" "$domain"
  fi
  fixed_names
}

files_for() {
  case "$1" in
    app) prefix=app-server ;;
    device) prefix=server ;;
  esac
  crt="$2/$prefix.crt"
  chain="$2/$prefix-chain.crt"
  key="$2/$prefix.key"
}

preflight() {
  local role=$1 dir=$2 prefix crt chain key expect=() name
  files_for "$role" "$dir"
  while IFS= read -r name; do
    expect+=(--expect "$name")
  done < <(expectations_for "$role")
  "$here/check-server-cert.sh" --cert "$crt" --chain "$chain" --key "$key" \
    --root "$out/root_ca.crt" --trust-bundle "$out/client-ca.pem" --min-days "$min_days" "${expect[@]}"
}

if [ "$check_only" = 1 ]; then
  status=0
  for r in app device; do
    if [ "$role" = all ] || [ "$role" = "$r" ]; then
      echo "== $r certificate"
      preflight "$r" "$out" || status=1
    fi
  done
  exit "$status"
fi

stage="$(mktemp -d "$out/.renew.XXXXXX")"
backup=""
published=()

# Puts the previous generation back if publication stopped part way: every file already replaced is restored
# from the backup made just before, or removed when there was nothing before it.
cleanup() {
  local status=$? file
  if [ "${#published[@]}" -gt 0 ] && [ "$status" -ne 0 ]; then
    trap - EXIT
    for file in "${published[@]}"; do
      if [ -n "$backup" ] && [ -f "$backup/$file" ]; then
        cp -p "$backup/$file" "$out/.restore.$file" && mv "$out/.restore.$file" "$out/$file" ||
          echo "could not restore $file: copy it from $backup by hand" >&2
      else
        rm -f "$out/$file"
      fi
    done
    echo "publication failed after replacing ${published[*]}: the previous $role certificate files were restored (backup: ${backup:-none})" >&2
  fi
  rm -rf "$stage"
  exit "$status"
}
trap cleanup EXIT

names=()
while IFS= read -r name; do
  names+=("$name")
done < <(names_for "$role")

# The leaf is signed inside a throwaway container that sees the CA read-only and writes only to the staging
# directory. ca-init.sh issues it, so the profile and lifetime are the ones the local gateway certificate has.
# ACM takes the leaf and its chain separately: the chain is the intermediate plus the root, as bootstrap-pki.sh writes it.
docker run --rm --user root \
  -e STEPPATH=/tmp/ca \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -v "$here/../ca-init.sh:/ca-init.sh:ro" \
  -v "$out:/pki:ro" \
  -v "$stage:/stage" \
  --entrypoint sh "$image" -ec '
    umask 077
    mkdir -p /tmp/ca/certs /tmp/ca/secrets
    cp /pki/root_ca.crt /pki/intermediate_ca.crt /tmp/ca/certs/
    cp /pki/intermediate_ca_key /pki/password /tmp/ca/secrets/
    sh /ca-init.sh issue-leaf "$@"
    awk "/BEGIN CERTIFICATE/ { n++ } n == 1 { print > \"/stage/leaf.crt\" } n >= 2 { print > \"/stage/chain.crt\" }" /stage/bundle.crt
    cat /pki/root_ca.crt >> /stage/chain.crt
    rm /stage/bundle.crt
    chown "$HOST_UID:$HOST_GID" /stage/*
  ' sh "${names[0]}" /stage/bundle.crt /stage/leaf.key "${names[@]}"

files_for "$role" "$out"
final_crt=$crt final_chain=$chain final_key=$key
mv "$stage/leaf.key" "$stage/$(basename "$final_key")"
mv "$stage/leaf.crt" "$stage/$(basename "$final_crt")"
mv "$stage/chain.crt" "$stage/$(basename "$final_chain")"
chmod 0600 "$stage"/*

# Nothing in --out has changed so far: a certificate that fails the preflight is discarded with the staging directory.
preflight "$role" "$stage"

# Backups hold CA-signed server keys: 0700, outside Git (see .gitignore), and one directory per run.
backup_dir="$out/backup/$role-$(date -u +%Y%m%dT%H%M%SZ)-$$"
for file in "$final_key" "$final_crt" "$final_chain"; do
  if [ -f "$file" ]; then
    if [ -z "$backup" ]; then
      mkdir -p "$out/backup"
      chmod 0700 "$out/backup"
      mkdir -m 0700 "$backup_dir"
      backup=$backup_dir
    fi
    cp -p "$file" "$backup/"
  fi
done

# Each rename is atomic. The chain is the same in every generation (same intermediate and root) and goes first;
# the certificate goes before its key so a failure in between leaves a pair the cleanup above undoes.
# TELEHEALTH_RENEW_FAIL_AFTER=N makes the run fail after N renames: the seam tests/server-cert.sh uses.
renames=0
for file in "$final_chain" "$final_crt" "$final_key"; do
  name="$(basename "$file")"
  mv "$stage/$name" "$file"
  published+=("$name")
  renames=$((renames + 1))
  if [ "${TELEHEALTH_RENEW_FAIL_AFTER:-}" = "$renames" ]; then
    echo "simulated failure after $renames rename(s)" >&2
    exit 1
  fi
done
published=()

echo
if [ -n "$backup" ]; then
  echo "$role certificate replaced in $out (previous files: $backup)"
else
  echo "$role certificate written to $out (there were no previous files)"
fi
echo "  names: ${names[*]}"
echo "  CA, root_ca.crt and client-ca.pem were not touched; run terraform apply to ship the new certificate"
