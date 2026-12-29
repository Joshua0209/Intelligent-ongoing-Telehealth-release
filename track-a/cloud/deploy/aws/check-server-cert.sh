#!/bin/sh
# Preflight for a load-balancer server certificate: run it before `terraform apply`, because ACM accepts a
# certificate that the Query API clients or the Pi will then refuse. Needs only openssl.
#
#   check-server-cert.sh --cert server.crt --chain server-chain.crt --key server.key \
#       --root root_ca.crt --trust-bundle client-ca.pem [--expect NAME]... [--min-days 30]
#
# Every check runs and every failure is printed; the exit status is 1 if any failed:
#   - each --expect NAME is in the subject alternative names (an exact DNS name or a one-label wildcard)
#   - the certificate and every certificate of its chain are valid now and for at least --min-days more
#   - the private key belongs to the certificate
#   - the certificate verifies for TLS server use against --root, through the chain file
#   - the chain file is ordered as ACM requires: each certificate is signed by the next, root last, no extras
#   - the chain ends in --root, and its root and issuing intermediate are in --trust-bundle, the file the
#     device listener's trust store is built from: so the Pi, which pins the root, keeps trusting the listener
#     and the certificates it already holds keep verifying
set -eu

min_days=30
expect=""
cert="" chain="" key="" root="" bundle=""

usage() {
  sed -n '2,/^set -eu/p' "$0" | sed -e '/^set -eu/d' -e 's/^# \{0,1\}//' >&2
  exit 2
}

while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case "$1" in
    --cert) cert=$2 ;;
    --chain) chain=$2 ;;
    --key) key=$2 ;;
    --root) root=$2 ;;
    --trust-bundle) bundle=$2 ;;
    --expect) expect="$expect
$2" ;;
    --min-days) min_days=$2 ;;
    *) usage ;;
  esac
  shift 2
done
[ -n "$cert" ] && [ -n "$chain" ] && [ -n "$key" ] && [ -n "$root" ] && [ -n "$bundle" ] || usage
case "$min_days" in '' | *[!0-9]*) echo "--min-days must be a whole number" >&2; exit 2 ;; esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0

fail() {
  echo "FAIL: $*" >&2
  failures=$((failures + 1))
}

for file in "$cert" "$chain" "$key" "$root" "$bundle"; do
  [ -r "$file" ] || { echo "FAIL: cannot read $file" >&2; exit 1; }
done
openssl x509 -in "$cert" -noout 2>/dev/null || { echo "FAIL: $cert is not a PEM certificate" >&2; exit 1; }

# Writes each certificate of a PEM bundle to $2/<n>.pem, numbered from 1, and prints how many there were.
split_pem() {
  mkdir -p "$2"
  awk -v dir="$2" '/BEGIN CERTIFICATE/ { n++ } n > 0 { print > (dir "/" n ".pem") } END { print n + 0 }' "$1"
}

fingerprint() {
  openssl x509 -in "$1" -noout -fingerprint -sha256 | cut -d= -f2
}

# --- names -----------------------------------------------------------------------------------------------
sans=$(openssl x509 -in "$cert" -noout -text |
  awk '/X509v3 Subject Alternative Name/ { getline; print }' | tr ',' '\n' |
  sed -n 's/^ *DNS://p' | tr '[:upper:]' '[:lower:]')

covers() {
  name=$1
  printf '%s\n' "$sans" | grep -Fxq -- "$name" && return 0
  rest=${name#*.}
  [ "$rest" != "$name" ] && [ -n "${name%%.*}" ] && printf '%s\n' "$sans" | grep -Fxq -- "*.$rest"
}

# Wildcard names must not be expanded against the working directory.
set -f
for name in $expect; do
  name=$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')
  covers "$name" || fail "$cert does not cover $name (its names: $(printf '%s' "$sans" | tr '\n' ' '))"
done
set +f

# --- validity --------------------------------------------------------------------------------------------
chain_count=$(split_pem "$chain" "$work/chain")
[ "$chain_count" -ge 2 ] || fail "$chain holds $chain_count certificate(s); it must hold the issuing intermediate and the root"

for file in "$cert" "$work"/chain/*.pem; do
  [ -f "$file" ] || continue
  subject=$(openssl x509 -in "$file" -noout -subject | sed 's/^subject= *//')
  until=$(openssl x509 -in "$file" -noout -enddate | cut -d= -f2)
  if ! openssl x509 -in "$file" -noout -checkend 0 >/dev/null; then
    fail "$subject expired on $until"
  elif ! openssl x509 -in "$file" -noout -checkend $((min_days * 86400)) >/dev/null; then
    fail "$subject expires on $until, in less than $min_days days"
  fi
done

# --- chain order -----------------------------------------------------------------------------------------
# ACM wants the chain ordered leaf -> intermediate -> ... -> root, nothing else. `openssl verify -untrusted`
# builds a path from an unordered pool and would accept a shuffled or padded file, so each certificate must
# name the next one listed as its issuer (subject, and key identifiers when both carry them). The signatures
# are covered by the verify above, which would fail for a name that was forged without the key.
name_of() {
  openssl x509 -in "$2" -noout "-$1" | sed "s/^$1= *//"
}
keyid_of() {
  openssl x509 -in "$2" -noout -text |
    awk -v heading="$1" '$0 ~ heading { getline; gsub(/^[ \t]*(keyid:)?|[ \t]+$/, ""); print toupper($0); exit }'
}

child=$cert
n=1
while [ "$n" -le "$chain_count" ]; do
  parent="$work/chain/$n.pem"
  issuer_key=$(keyid_of "Authority Key Identifier" "$child")
  subject_key=$(keyid_of "Subject Key Identifier" "$parent")
  if [ "$(name_of issuer "$child")" != "$(name_of subject "$parent")" ] ||
    { [ -n "$issuer_key" ] && [ -n "$subject_key" ] && [ "$issuer_key" != "$subject_key" ]; }; then
    fail "certificate $n of $chain did not issue the one before it (the chain must run leaf, intermediate, root, in that order, with nothing else)"
  fi
  child=$parent
  n=$((n + 1))
done

# --- key -------------------------------------------------------------------------------------------------
cert_pub=$(openssl x509 -in "$cert" -noout -pubkey)
key_pub=$(openssl pkey -in "$key" -pubout 2>/dev/null) || key_pub=""
[ -n "$key_pub" ] || fail "$key is not a readable unencrypted private key"
[ "$cert_pub" = "$key_pub" ] || fail "$key does not belong to $cert (public keys differ)"

# --- trust -----------------------------------------------------------------------------------------------
verify=$(openssl verify -purpose sslserver -CAfile "$root" -untrusted "$chain" "$cert" 2>&1) ||
  fail "$cert does not verify against $root through $chain: $(printf '%s' "$verify" | tr '\n' ' ')"

root_fp=$(fingerprint "$root")
bundle_count=$(split_pem "$bundle" "$work/bundle")
bundle_fps=""
for file in "$work"/bundle/*.pem; do
  [ -f "$file" ] || continue
  bundle_fps="$bundle_fps
$(fingerprint "$file")"
done

if [ "$chain_count" -ge 1 ]; then
  chain_root_fp=$(fingerprint "$work/chain/$chain_count.pem")
  chain_issuer_fp=$(fingerprint "$work/chain/1.pem")
  [ "$chain_root_fp" = "$root_fp" ] || fail "$chain ends in a root that is not $root: the Pi would not trust it"
  printf '%s\n' "$bundle_fps" | grep -Fxq -- "$root_fp" ||
    fail "$bundle ($bundle_count certificates) does not contain $root"
  printf '%s\n' "$bundle_fps" | grep -Fxq -- "$chain_issuer_fp" ||
    fail "the certificate's issuer (first certificate of $chain) is not in $bundle, the device listener's trust bundle"
fi

if [ "$failures" -gt 0 ]; then
  echo "$cert: $failures check(s) failed" >&2
  exit 1
fi
echo "OK: $cert covers $(printf '%s' "$sans" | tr '\n' ' ') valid until $(openssl x509 -in "$cert" -noout -enddate | cut -d= -f2); chain ends in $root, key matches"
