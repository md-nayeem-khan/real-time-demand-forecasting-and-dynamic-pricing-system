#!/bin/sh
# Run Helm without installing it:   scripts/helm_docker.sh lint pricing-system -f pricing-system/values-prod.yaml
# Copies the charts into a throw-away container (a bind mount is unreliable on Docker Desktop for
# Windows, and `docker cp` works everywhere). Working directory inside is deployments/kubernetes/helm.
set -eu
cd "$(dirname "$0")/.."   # relative paths below: docker.exe on Windows mangles absolute POSIX paths
CID=$(docker create -w /c "alpine/helm:${HELM_VERSION:-3.16.4}" "$@")
trap 'docker rm -f "$CID" >/dev/null 2>&1 || true' EXIT
docker cp deployments/kubernetes/helm/. "$CID:/c"
docker start -a "$CID"
