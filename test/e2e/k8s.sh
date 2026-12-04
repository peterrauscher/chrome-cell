#!/usr/bin/env bash
# End-to-end run against Kubernetes: create the k3d cluster chrome-cell-e2e, import the local
# images, install the platform from test/e2e/k8s/, run the suite, collect logs and events, delete
# the cluster. Artifacts land in artifacts/e2e/k8s/.
#
#   test/e2e/k8s.sh [pytest args...]
#
# KEEP=1 leaves the cluster up afterwards. E2E_GATEWAY_PORT (default 38300) picks the host port.
# Uses the existing :dev images (TAG to override); run `make build` first.
set -euo pipefail

# shellcheck source=hack/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../hack/lib.sh"

CLUSTER=chrome-cell-e2e
PORT="${E2E_GATEWAY_PORT:-38300}"
ARTIFACTS="$REPO_ROOT/artifacts/e2e/k8s"
KUBECONFIG_FILE="$REPO_ROOT/.cache/e2e/$CLUSTER.kubeconfig"
MANIFESTS="$REPO_ROOT/test/e2e/k8s"

require_images cell gateway operator
rm -rf "$ARTIFACTS"
mkdir -p "$ARTIFACTS"

# k3d publishes the gateway's NodePort on 127.0.0.1 only; `localhost` may try [::1] first.
export E2E_TARGET=k8s E2E_GATEWAY_URL="http://127.0.0.1:$PORT"
export E2E_POOL=basic E2E_POOL_SIZE=2
export E2E_ARTIFACTS="$ARTIFACTS" E2E_KUBECONFIG="$KUBECONFIG_FILE" E2E_NAMESPACE=chrome-cell TAG

finish() {
  local status=$?
  if k3d_exists "$CLUSTER" && [[ -f "$KUBECONFIG_FILE" ]]; then
    log "collecting logs and events into ${ARTIFACTS#"$REPO_ROOT"/}/logs"
    (cd "$REPO_ROOT/test/e2e" && E2E_TOKEN="${E2E_TOKEN:-}" uv run --frozen python -m support.collect) || true
  fi
  if [[ "${KEEP:-0}" == 1 ]]; then
    log "KEEP=1: cluster $CLUSTER left up at $E2E_GATEWAY_URL (KUBECONFIG=$KUBECONFIG_FILE)"
  else
    k3d_down "$CLUSTER" "$KUBECONFIG_FILE" >/dev/null 2>&1 || true
  fi
  log "k8s e2e finished in $(($(now) - STARTED)) s (exit $status)"
  exit "$status"
}

STARTED="$(now)"
trap finish EXIT

# Every run starts from a fresh cluster, also after a killed run.
k3d_down "$CLUSTER" "$KUBECONFIG_FILE"
k3d_up "$CLUSTER" "$KUBECONFIG_FILE" "$PORT"
log "cluster up after $(($(now) - STARTED)) s"
k3d_import "$CLUSTER"
log "images imported after $(($(now) - STARTED)) s"
install_platform "$KUBECONFIG_FILE" "$MANIFESTS/platform" "$MANIFESTS/pools.yaml"
log "platform installed and pools ready after $(($(now) - STARTED)) s"
E2E_SETUP_SECONDS=$(($(now) - STARTED))
export E2E_SETUP_SECONDS

E2E_TOKEN="$(kubectl --kubeconfig "$KUBECONFIG_FILE" -n chrome-cell get secret chrome-cell-gateway \
  -o jsonpath='{.data.token}' | base64 --decode)"
export E2E_TOKEN

cd "$REPO_ROOT/test/e2e"
uv run --frozen pytest --junitxml="$ARTIFACTS/junit.xml" "$@"
