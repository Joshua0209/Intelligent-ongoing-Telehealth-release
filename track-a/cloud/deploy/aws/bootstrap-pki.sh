#!/usr/bin/env bash
# Creates the project CA on this machine, with the same ca-init.sh the local stack uses, and writes what
# the Terraform module needs into .pki/. Run once; Terraform then ships the files to Secrets Manager,
# ACM and S3. Needs only Docker.
#
#   bootstrap-pki.sh [--name telehealth] [--region ap-southeast-2] [--domain example.org] [--out DIR]
#
# --name and --region must match the module's `name` and `region`: the CA certificate is issued for
# ca.<name>.internal, and the load balancers' certificates cover *.<region>.elb.amazonaws.com.
# --domain adds device.<domain> and provision.<domain> to the device certificate (server.crt, listeners 8443
# and 8444) and app.<domain> to the Query API certificate (app-server.crt, listener 8445); needed with
# route53_zone_id. Refuses to run over an existing CA: to change names or renew a certificate of a deployed
# environment use renew-server-cert.sh, which keeps the CA.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
name=telehealth
region=ap-southeast-2
domain=telehealth.test
out="$here/.pki"
image="${STEP_CA_IMAGE:-smallstep/step-ca:0.30.2}"

while [ $# -gt 0 ]; do
  case "$1" in
    --name) name="$2"; shift 2 ;;
    --region) region="$2"; shift 2 ;;
    --domain) domain="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -e "$out/ca.json" ]; then
  echo "$out already holds a CA; delete it first to create a new one (every enrolled Pi would have to re-pair)" >&2
  exit 1
fi
mkdir -p "$out"
out="$(cd "$out" && pwd)"

# The CA is created inside the container's own filesystem and only the files the cloud needs are copied out.
# The root key (secrets/root_ca_key) stays behind and is discarded with the container: the cloud holds the
# intermediate only, so a stolen deployment cannot mint a new trust anchor.
docker run --rm --user root \
  -e TELEHEALTH_DOMAIN="$domain" \
  -e TELEHEALTH_EXTRA_SANS="*.$region.elb.amazonaws.com" \
  -e TELEHEALTH_CA_EXTRA_DNS="ca.$name.internal" \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -v "$here/../ca-init.sh:/ca-init.sh:ro" \
  -v "$out:/pki" \
  --entrypoint sh "$image" -ec '
    sh /ca-init.sh
    umask 077
    cp /home/step/config/ca.json /home/step/certs/root_ca.crt /home/step/certs/intermediate_ca.crt \
       /home/step/secrets/intermediate_ca_key /home/step/secrets/password /pki/
    cp /out/signer/provisioner.json /out/gateway/client-ca.pem /out/gateway/server.key /pki/
    # ACM takes the leaf and its chain separately; ca-init writes them as one bundle.
    awk "/BEGIN CERTIFICATE/ { n++ } n == 1 { print > \"/pki/server.crt\" } n >= 2 { print > \"/pki/server-chain.crt\" }" /out/gateway/server.crt
    cat /home/step/certs/root_ca.crt >> /pki/server-chain.crt
    chown -R "$HOST_UID:$HOST_GID" /pki
    chmod 0600 /pki/*
  '

# The Query API certificate has its own files so it can be replaced without touching the one the
# device listeners present; renew-server-cert.sh issues it, as it does for a deployed environment.
"$here/renew-server-cert.sh" --out "$out" --role app --region "$region" --domain "$domain"
"$here/renew-server-cert.sh" --out "$out" --check --region "$region" --domain "$domain"

echo
echo "CA written to $out"
echo "  root certificate for the Pi (enroll --ca): $out/root_ca.crt"
echo "  keep $out out of Git and off shared disks; delete it after terraform apply if you can re-create the CA"
