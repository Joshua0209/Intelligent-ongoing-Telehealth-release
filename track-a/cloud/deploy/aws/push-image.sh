#!/usr/bin/env bash
# Builds the telehealth-cloud and Grafana images for ARM64 (the Fargate tasks' architecture) and pushes them to
# the module's ECR repositories under one immutable tag. Prints the tag for `terraform apply -var image_tag=...`.
#
#   push-image.sh            repository URLs read from `terraform output`
#   REPOSITORY_URL=... GRAFANA_REPOSITORY_URL=... push-image.sh
#
# Both repositories exist after
# `terraform apply -target=aws_ecr_repository.cloud -target=aws_ecr_repository.grafana`.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
context="$here/../.."
repository="${REPOSITORY_URL:-$(terraform -chdir="$here" output -raw ecr_repository_url)}"
grafana_repository="${GRAFANA_REPOSITORY_URL:-$(terraform -chdir="$here" output -raw ecr_grafana_repository_url)}"
registry="${repository%%/*}"
region="$(sed -E 's/^[0-9]+\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com$/\1/' <<<"$registry")"

# Tags are immutable: a clean tree is named by its commit, a modified one by the content of the build context
# (tracked changes and files git does not track yet, not ignored ones).
# One tag serves both images, because the context (all of track-a/cloud) holds the Grafana files too.
revision="$(git -C "$context" rev-parse --short=12 HEAD)"
if [ -n "$(git -C "$context" status --porcelain -- .)" ]; then
  content="$(
    git -C "$context" diff HEAD -- .
    git -C "$context" ls-files --others --exclude-standard -z -- . | (cd "$context" && xargs -0 -r shasum)
  )"
  revision="$revision-$(shasum <<<"$content" | cut -c1-8)"
fi

# An image whose tag is already in the repository is skipped, so a rerun after one push failed finishes the other.
push() {
  local repo="$1" dir="$2"
  if aws ecr describe-images --region "$region" --repository-name "${repo#*/}" --image-ids "imageTag=$revision" >/dev/null 2>&1; then
    echo "$repo:$revision is already there"
  else
    docker buildx build --platform linux/arm64 --provenance=false --push -t "$repo:$revision" "$dir"
  fi
}

aws ecr get-login-password --region "$region" | docker login --username AWS --password-stdin "$registry"
push "$repository" "$context"
push "$grafana_repository" "$context/grafana"

echo
echo "pushed $repository:$revision"
echo "pushed $grafana_repository:$revision"
echo "next: terraform apply -var image_tag=$revision"
