#!/bin/sh
# One-time setup of the project CA and the TLS material derived from it. Idempotent: an initialised
# CA is left alone, so the stack can be restarted without re-issuing anything.
#
#   /home/step         step-ca home (root and intermediate keys, ca.json); only `ca` mounts it
#   /out/signer        what the device and provisioning services need to ask step-ca for certificates:
#                      the JWK provisioner's private key and the root certificate
#   /out/gateway       the mTLS gateway's server certificate and the bundle it verifies client certificates with
set -eu

STEPPATH="${STEPPATH:-/home/step}"
export STEPPATH

# issue_leaf CN CERT_OUT KEY_OUT NAME...
# A server certificate (bundled with the intermediate) signed by the CA under $STEPPATH, valid for each NAME.
# Also run by `ca-init.sh issue-leaf ...` against an existing CA, so deploy/aws/renew-server-cert.sh issues
# the AWS load balancer's certificates with exactly the profile and lifetime the local gateway gets.
issue_leaf() {
  cn=$1 crt=$2 key=$3
  shift 3
  # Turn every NAME into `--san NAME`; each pass moves the first argument behind the growing flag list.
  count=$#
  while [ "$count" -gt 0 ]; do
    set -- "$@" --san "$1"
    shift
    count=$((count - 1))
  done
  step certificate create "$cn" "$crt" "$key" \
    --profile leaf --not-after 8760h --bundle \
    --ca "$STEPPATH/certs/intermediate_ca.crt" --ca-key "$STEPPATH/secrets/intermediate_ca_key" \
    --ca-password-file "$STEPPATH/secrets/password" --no-password --insecure "$@"
}

if [ "${1:-}" = issue-leaf ]; then
  shift
  issue_leaf "$@"
  exit
fi

DOMAIN="${TELEHEALTH_DOMAIN:-telehealth.test}"
PROVISIONER="${TELEHEALTH_CA_PROVISIONER:-pi-provisioning}"

if [ -f "$STEPPATH/config/ca.json" ]; then
  echo "project CA already initialised"
  exit 0
fi

umask 077
mkdir -p "$STEPPATH/secrets" /out/signer /out/gateway
head -c 32 /dev/urandom | base64 > "$STEPPATH/secrets/password"

# Names the CA's own certificate must cover: `ca` for compose, plus whatever the services dial elsewhere
# (the AWS deployment's private DNS name, see deploy/aws/bootstrap-pki.sh).
set -- --dns ca --dns localhost
for name in ${TELEHEALTH_CA_EXTRA_DNS:-}; do
  set -- "$@" --dns "$name"
done
step ca init --deployment-type standalone --name "Telehealth Track A Project CA" \
  "$@" --address :9000 \
  --provisioner admin --password-file "$STEPPATH/secrets/password" \
  --provisioner-password-file "$STEPPATH/secrets/password"

# The services sign one-time tokens with this key; step-ca only holds its public half.
step crypto jwk create /out/signer/provisioner.pub.json /out/signer/provisioner.json \
  --kty EC --crv P-256 --use sig --no-password --insecure
# Short-lived client certificates: the Pi renews at half of their lifetime.
step ca provisioner add "$PROVISIONER" --type JWK --public-key /out/signer/provisioner.pub.json \
  --x509-min-dur 5m --x509-default-dur 168h --x509-max-dur 168h \
  --ca-config "$STEPPATH/config/ca.json"
cp "$STEPPATH/certs/root_ca.crt" /out/signer/root_ca.crt

# app.$DOMAIN is the Query API name: the query listener locally, the ALB on AWS.
set -- "device.$DOMAIN" "provision.$DOMAIN" "app.$DOMAIN" localhost 127.0.0.1
for san in ${TELEHEALTH_EXTRA_SANS:-}; do
  set -- "$@" "$san"
done
issue_leaf "device.$DOMAIN" /out/gateway/server.crt /out/gateway/server.key "$@"
# Client certificates are signed by the intermediate; the gateway needs both to build the chain.
cat "$STEPPATH/certs/intermediate_ca.crt" "$STEPPATH/certs/root_ca.crt" > /out/gateway/client-ca.pem

# Each file is readable only by the account that needs it: step-ca (uid 1000) owns its home, the
# provisioning service (uid 10001, see the Dockerfile) owns the signing key, and the gateway's master
# process (root) reads the TLS key before it drops privileges.
chown -R 1000:1000 "$STEPPATH"
chown 10001:10001 /out/signer/* && chmod 0400 /out/signer/provisioner.json && chmod 0444 /out/signer/root_ca.crt /out/signer/provisioner.pub.json
chmod 0600 /out/gateway/server.key && chmod 0644 /out/gateway/server.crt /out/gateway/client-ca.pem
echo "project CA initialised for $DOMAIN"
