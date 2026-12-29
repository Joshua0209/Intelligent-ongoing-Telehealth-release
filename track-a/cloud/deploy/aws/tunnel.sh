#!/usr/bin/env bash
# Opens an SSM port-forward from localhost:15432 to the AWS telemetry database (port 5432 on the host), for an
# operator's own psql or a Grafana on the laptop. The Grafana in AWS needs no tunnel, and migrations and `admin`
# commands go through run-task.sh. The login is the `telehealth` user whose password is in Secrets Manager
# (<name>/telemetry-db-password) or the read-only `telehealth_reader`.
# Leave it running while you use it. Needs the AWS CLI and the Session Manager plugin
# (https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html).
#
#   AWS_PROFILE=telehealth ./tunnel.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
instance="$(terraform -chdir="$here" output -raw telemetry_instance_id)"
region="$(terraform -chdir="$here" output -json run_task | jq -r .region)"
local_port="${TUNNEL_PORT:-15432}"

command -v session-manager-plugin >/dev/null || { echo "session-manager-plugin not on PATH" >&2; exit 1; }
# SSM ends an idle session (20 minutes by default) with exit 0, so reconnect until interrupted.
while true; do
  aws ssm start-session --region "$region" --target "$instance" \
    --document-name AWS-StartPortForwardingSession \
    --parameters "portNumber=5432,localPortNumber=$local_port" || sleep 5
  echo "session ended; reconnecting" >&2
done
