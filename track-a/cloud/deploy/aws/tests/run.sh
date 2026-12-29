#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
pki_dir=$(mktemp -d)
trap 'rm -rf "$pki_dir"' EXIT

# The mock providers still evaluate file() and filemd5() in the module.
for name in app-server-chain.crt app-server.crt app-server.key ca.json client-ca.pem intermediate_ca.crt \
    intermediate_ca_key password provisioner.json root_ca.crt server-chain.crt server.crt server.key; do
    printf 'Offline Terraform test placeholder for %s\n' "$name" > "$pki_dir/$name"
done

terraform test -var="pki_dir=$pki_dir" "$@"
