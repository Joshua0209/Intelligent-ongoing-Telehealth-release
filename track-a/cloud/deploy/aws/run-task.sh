#!/usr/bin/env bash
# Runs `telehealth-cloud <args>` once as a Fargate task of the `admin` task definition (ingest's image and both
# database URLs, plus the reader password), waits for it, prints its log and exits with its exit code. This is how
# `migrate` and the operator's `admin` commands reach the databases, which have no public address.
#
#   run-task.sh migrate
#   run-task.sh admin add-tenant t1 --name Demo
#   run-task.sh admin claim rp-001
#   run-task.sh admin issue-query-token t1 --label demo --ttl-days 30
#   run-task.sh wearable withdraw --participant p-07 --delete-data
#   run-task.sh --sh 'telehealth-cloud admin add-device uno-002 --tenant t1 && telehealth-cloud admin ...'
#
# `--sh SCRIPT` runs SCRIPT with `sh -ec` in the admin container, so several commands share one task start
# (about a minute each) instead of one task per command. register-pi.sh uses it. A token-issuing command inside the
# script must name its own `--deliver-to-secret` (this script adds it only to a command given directly): without
# it the task refuses to print the token and fails.
#
# `wearable ...` runs as the loader's task definition (wearable.tf, with `garmin` set): it holds the task
# role that reaches the Garmin stack, and the telemetry database URL.
#
# `risk [option ...]` runs the scheduled forecast now (risk.tf, with `risk_forecast` set): the task definition's own
# `wearable predict` command with its role, which reads the model file, plus the options given (e.g. --as-of).
#
# The task's output goes to its own CloudWatch log group, so it must hold no secret. `admin claim` and
# `admin issue-query-token` therefore do not print their token: this script gives each a fresh secret name
# (--deliver-to-secret) and the task writes the token into that Secrets Manager secret. The script prints the
# commands that read the secret and delete it; it never sees the token. The task refuses to print a token at all
# (TELEHEALTH_TOKENS_TO_SECRET_ONLY). That switch guards against mistakes made through this script; it is not a
# boundary against someone allowed to call ecs:RunTask, who can override the task's environment (see the README).
set -euo pipefail

if [ $# -eq 0 ] || { [ "$1" = --sh ] && [ $# -ne 2 ]; }; then
  echo "usage: run-task.sh migrate | admin <command> ... | wearable <command> ... | risk [option ...] | --sh SCRIPT" >&2
  exit 2
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
output=run_task
[ "$1" = wearable ] && output=wearable_run_task
[ "$1" = risk ] && output=risk_run_task
config="$(terraform -chdir="$here" output -json "$output")"
if [ "$config" = null ]; then
  case "$1" in
    risk) echo "no forecast task: set the risk_forecast variable (see risk.tf)" >&2 ;;
    *) echo "no wearable task: set the garmin variable (see wearable.tf)" >&2 ;;
  esac
  exit 2
fi
field() { jq -r ".$1" <<<"$config"; }
region="$(field region)"
cluster="$(field cluster)"
container="$(field container)"
log_group="$(field log_group)"
secret_prefix="$(field issued_secret_prefix)"

# A secret name that has never been used, under the prefix the task role may create in.
issued_secret_id=""
if [ "${1:-}" = "admin" ] && { [ "${2:-}" = "claim" ] || [ "${2:-}" = "issue-query-token" ]; }; then
  chosen=""
  for arg in "$@"; do # whole arguments only: a label that merely contains the text is not the option
    case "$arg" in --deliver-to-secret | --deliver-to-secret=*) chosen=1 ;; esac
  done
  if [ -z "$chosen" ]; then
    issued_secret_id="${secret_prefix}$2-$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
    set -- "$@" --deliver-to-secret "$issued_secret_id"
  fi
fi

if [ "$1" = --sh ]; then
  command=(sh -ec "$2")
elif [ "$1" = risk ]; then
  command=() # no mapfile: macOS ships bash 3.2
  while IFS= read -r arg; do command+=("$arg"); done < <(jq -r '.command[]' <<<"$config")
  command+=("${@:2}")
else
  command=(telehealth-cloud "$@")
fi
overrides="$(jq -n --arg container "$container" \
  '{containerOverrides: [{name: $container, command: $ARGS.positional}]}' --args -- "${command[@]}")"

task_arn="$(aws ecs run-task --region "$region" --cluster "$cluster" --launch-type FARGATE \
  --task-definition "$(field task_definition)" \
  --network-configuration "awsvpcConfiguration={subnets=[$(field subnet)],securityGroups=[$(field security_group)],assignPublicIp=ENABLED}" \
  --overrides "$overrides" --query 'tasks[0].taskArn' --output text)"
task_id="${task_arn##*/}"

aws ecs wait tasks-stopped --region "$region" --cluster "$cluster" --tasks "$task_arn"
sleep 5 # the log driver flushes after the container exits

aws logs get-log-events --region "$region" --log-group-name "$log_group" \
  --log-stream-name "$container/$container/$task_id" --query 'events[].message' --output text | tr '\t' '\n' || true

exit_code="$(aws ecs describe-tasks --region "$region" --cluster "$cluster" --tasks "$task_arn" \
  --query 'tasks[0].containers[0].exitCode' --output text)"
if [ "$exit_code" != "0" ]; then
  aws ecs describe-tasks --region "$region" --cluster "$cluster" --tasks "$task_arn" \
    --query 'tasks[0].[stoppedReason,containers[0].reason]' --output text >&2
fi
if [ "$exit_code" = "0" ] && [ -n "$issued_secret_id" ]; then
  cat <<EOF

The token is in the secret $issued_secret_id (not in the log above). Read it, then delete the secret:
  aws secretsmanager get-secret-value --region $region --secret-id $issued_secret_id --query SecretString --output text
  aws secretsmanager delete-secret --region $region --secret-id $issued_secret_id --force-delete-without-recovery
EOF
fi
exit "${exit_code//None/1}"
