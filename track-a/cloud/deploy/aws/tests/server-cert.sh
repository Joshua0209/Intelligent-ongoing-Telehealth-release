#!/bin/bash
# Exercises renew-server-cert.sh and check-server-cert.sh against a throwaway CA made by bootstrap-pki.sh.
# Needs Docker (the smallstep/step-ca image, already pulled for the module) and openssl; no network or AWS.
#
#   sh tests/server-cert.sh        (from deploy/aws)
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
pki="$tmp/pki"
failures=0

pass() { echo "ok   $*"; }
bad() { echo "FAIL $*" >&2; failures=$((failures + 1)); }

# assert DESCRIPTION COMMAND...: the command succeeds. refute: it fails.
assert() {
  local description=$1
  shift
  if "$@" >/dev/null 2>&1; then pass "$description"; else bad "$description"; fi
}
refute() {
  local description=$1
  shift
  if "$@" >/dev/null 2>&1; then bad "$description"; else pass "$description"; fi
}

# expect_fail MESSAGE_PATTERN COMMAND...: the command exits non-zero and says why.
expect_fail() {
  local pattern=$1 output
  shift
  if output="$("$@" 2>&1)"; then
    bad "expected failure matching '$pattern': $*"
  elif printf '%s' "$output" | grep -Eq -- "$pattern"; then
    pass "refused: $pattern"
  else
    bad "failed without '$pattern': $output"
  fi
}

digest() { openssl dgst -sha256 "$@" | sed 's/.*= //'; }
sans() { openssl x509 -in "$1" -noout -text | awk '/Subject Alternative Name/ { getline; print }'; }
mode() { find "$1" -maxdepth 0 -perm 0600 | grep -q .; }
covers() { sans "$1" | grep -Eq "DNS:$2"; }
none_left() { [ -z "$(find "$pki" -maxdepth 1 -name "$1")" ]; }
private_dirs() { [ -z "$(find "$pki/backup" -type d ! -perm 0700)" ]; }
no_app_files() { [ -z "$(find "$pki" -maxdepth 1 -name 'app-server*')" ]; }
check_app() {
  "$here/check-server-cert.sh" --cert "$pki/app-server.crt" --chain "$pki/app-server-chain.crt" \
    --key "$pki/app-server.key" --root "$pki/root_ca.crt" --trust-bundle "$pki/client-ca.pem" "$@"
}
renew() { "$here/renew-server-cert.sh" --out "$pki" "$@"; }
verify_app() {
  openssl verify -purpose sslserver -CAfile "$pki/root_ca.crt" -untrusted "$pki/app-server-chain.crt" "$pki/app-server.crt"
}

# --- a deployed environment: bootstrapped under an old domain, with no app certificate yet ------------------
"$here/bootstrap-pki.sh" --out "$pki" --name t --region ap-east-2 --domain old.example >/dev/null
rm "$pki/app-server.crt" "$pki/app-server-chain.crt" "$pki/app-server.key"

trust_files=(root_ca.crt intermediate_ca.crt intermediate_ca_key password ca.json client-ca.pem provisioner.json
  server.crt server-chain.crt server.key)
before="$(cd "$pki" && digest "${trust_files[@]}")"

# Publication that fails part way leaves nothing behind when there was no previous generation either.
refute "a failure while publishing the first app certificate fails the run" \
  env TELEHEALTH_RENEW_FAIL_AFTER=2 "$here/renew-server-cert.sh" --out "$pki" --role app --region eu-west-1 --domain new.example
assert "...and removes the files it had already put in place" no_app_files

renew --role app --region eu-west-1 --domain new.example --san extra.test >/dev/null
after="$(cd "$pki" && digest "${trust_files[@]}")"
if [ "$before" = "$after" ]; then
  pass "CA, trust bundle and device certificate are byte-identical"
else
  bad "renewing the app certificate changed a CA or device file"
fi
for name in app.new.example '\*.eu-west-1.elb.amazonaws.com' extra.test; do
  assert "app certificate covers $name" covers "$pki/app-server.crt" "$name"
done
assert "app certificate verifies against the existing root" verify_app
assert "app key is 0600" mode "$pki/app-server.key"
assert "first issue has nothing to back up" test ! -d "$pki/backup"

# --- a second renewal keeps the previous files --------------------------------------------------------------
old_crt="$(digest "$pki/app-server.crt")"
renew --role app --region eu-west-1 --domain new.example --san extra.test >/dev/null
backup="$(find "$pki/backup" -mindepth 1 -maxdepth 1 -type d -name 'app-*' | head -n 1)"
assert "previous app certificate backed up" test "$(digest "$backup/app-server.crt")" = "$old_crt"
assert "second renewal issued a new certificate" test "$old_crt" != "$(digest "$pki/app-server.crt")"
assert "no staging directory left" none_left '.renew.*'

# --- publication that stops part way restores the previous generation ---------------------------------------
generation() { (cd "$pki" && digest app-server.crt app-server-chain.crt app-server.key); }
current="$(generation)"
for failing_rename in 1 2 3; do
  refute "a failure after $failing_rename rename(s) fails the run" \
    env TELEHEALTH_RENEW_FAIL_AFTER=$failing_rename "$here/renew-server-cert.sh" --out "$pki" --role app --region eu-west-1 --domain new.example
  assert "...and the previous generation is intact" test "$(generation)" = "$current"
done
assert "...with no staging files left" none_left '.renew.*'
assert "...and no restore files left" none_left '.restore.*'
assert "every backup directory is private and each run has its own" private_dirs
assert "backups are not shared between runs" test "$(find "$pki/backup" -mindepth 1 -maxdepth 1 -type d -name 'app-*' | wc -l)" -ge 4
assert "the renewed certificate is still valid after the failed runs" verify_app

# --- the preflight, on the real certificates ----------------------------------------------------------------
refute "--check rejects an app certificate without app.old.example" renew --check --role app --region eu-west-1 --domain old.example
assert "--check accepts the renewed app certificate" renew --check --role app --region eu-west-1 --domain new.example
assert "--check holds an explicit --san to account without --domain" renew --check --role app --region eu-west-1 --san extra.test
refute "--check rejects a missing explicit --san without --domain" renew --check --role app --region eu-west-1 --san missing.test
assert "--check accepts the untouched device certificate" renew --check --role device --region ap-east-2 --domain old.example

expect_fail 'does not cover missing.example' check_app --expect missing.example
expect_fail 'expires on .* in less than 36500 days' check_app --min-days 36500
expect_fail 'does not belong' "$here/check-server-cert.sh" --cert "$pki/app-server.crt" --chain "$pki/app-server-chain.crt" \
  --key "$pki/server.key" --root "$pki/root_ca.crt" --trust-bundle "$pki/client-ca.pem"
awk '/BEGIN CERTIFICATE/ { n++ } n == 1' "$pki/client-ca.pem" > "$tmp/intermediate-only.pem"
awk '/BEGIN CERTIFICATE/ { n++ } n == 2' "$pki/client-ca.pem" > "$tmp/root-only.pem"
awk '/BEGIN CERTIFICATE/ { n++ } n == 1' "$pki/app-server-chain.crt" > "$tmp/chain-intermediate.pem"
awk '/BEGIN CERTIFICATE/ { n++ } n == 2' "$pki/app-server-chain.crt" > "$tmp/chain-root.pem"
cat "$tmp/chain-root.pem" "$tmp/chain-intermediate.pem" > "$tmp/chain-swapped.pem"
cat "$pki/app-server-chain.crt" "$pki/server.crt" > "$tmp/chain-extra.pem"
# `openssl verify -untrusted` would still build a path through both of these; ACM would reject them.
expect_fail 'did not issue the one before it' check_app --chain "$tmp/chain-swapped.pem"
expect_fail 'did not issue the one before it' check_app --chain "$tmp/chain-extra.pem"
expect_fail 'does not contain .*root_ca.crt' check_app --trust-bundle "$tmp/intermediate-only.pem"
expect_fail 'issuer .* is not in' check_app --trust-bundle "$tmp/root-only.pem"

# A certificate from some other CA, and an expired one, built with openssl alone.
other="$tmp/other"
mkdir "$other"
(
  cd "$other"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout ca.key -out ca.crt \
    -subj "/CN=Other CA" -days 30 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout leaf.key -out leaf.csr \
    -subj "/CN=app.new.example" 2>/dev/null
  : > index.txt
  echo 01 > serial
  cat > ca.cnf <<CNF
[ca]
default_ca = CA
[CA]
database = index.txt
new_certs_dir = .
serial = serial
default_md = sha256
policy = policy
unique_subject = no
[policy]
commonName = supplied
[leaf]
subjectAltName = DNS:app.new.example
extendedKeyUsage = serverAuth
CNF
  openssl ca -batch -config ca.cnf -extensions leaf -cert ca.crt -keyfile ca.key -in leaf.csr -out expired.crt \
    -startdate 20200101000000Z -enddate 20200102000000Z -notext 2>/dev/null
  openssl ca -batch -config ca.cnf -extensions leaf -cert ca.crt -keyfile ca.key -in leaf.csr -out foreign.crt \
    -days 10 -notext 2>/dev/null
  cat ca.crt ca.crt > chain.crt
)
foreign() {
  "$here/check-server-cert.sh" --cert "$other/$1" --chain "$other/chain.crt" --key "$other/leaf.key" \
    --root "$pki/root_ca.crt" --trust-bundle "$pki/client-ca.pem" --expect app.new.example --min-days 1
}
expect_fail 'expired on' foreign expired.crt
expect_fail 'does not verify against' foreign foreign.crt
expect_fail 'ends in a root that is not' foreign foreign.crt

[ "$failures" -eq 0 ] || { echo "$failures check(s) failed" >&2; exit 1; }
echo "all checks passed"
