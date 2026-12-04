#!/usr/bin/env bash
# Local Kubernetes dev cluster: k3d cluster chrome-cell-local with the operator, gateway and a
# small pool, all running the locally built :dev images. The gateway answers on
# http://127.0.0.1:${K3D_GATEWAY_PORT:-8081} without a token.
#
#   hack/k3d.sh up     create (or update) the cluster and install the platform
#   hack/k3d.sh down   delete the cluster
#
# The cluster's kubeconfig goes to .cache/k3d/chrome-cell-local.kubeconfig; ~/.kube/config and
# the current context are never touched.
set -euo pipefail

# shellcheck source=hack/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CLUSTER=chrome-cell-local
PORT="${K3D_GATEWAY_PORT:-8081}"
# 127.0.0.1, not localhost: the port is published on IPv4 loopback only, and `localhost` may
# resolve to [::1] where another local server can hold the same port.
URL="http://127.0.0.1:$PORT"
KUBECONFIG_FILE="$REPO_ROOT/.cache/k3d/$CLUSTER.kubeconfig"

up() {
  require_images cell gateway operator
  local existed=0
  k3d_exists "$CLUSTER" && existed=1
  k3d_up "$CLUSTER" "$KUBECONFIG_FILE" "$PORT"
  k3d_import "$CLUSTER"
  install_platform "$KUBECONFIG_FILE" "$REPO_ROOT/hack/k3d/platform" "$REPO_ROOT/hack/k3d/pool.yaml"
  if ((existed)); then
    # The :dev tags did not change, so only a restart picks up freshly imported images.
    log "restarting the operator and gateway on the new images"
    kubectl --kubeconfig "$KUBECONFIG_FILE" -n chrome-cell rollout restart \
      deployment/chrome-cell-controller-manager deployment/chrome-cell-gateway >/dev/null
    kubectl --kubeconfig "$KUBECONFIG_FILE" -n chrome-cell rollout status \
      deployment/chrome-cell-gateway --timeout=180s >/dev/null
  fi

  cat <<EOF

chrome-cell is running in k3d cluster $CLUSTER.

  Dashboard and API   $URL
  kubectl             export KUBECONFIG=${KUBECONFIG_FILE#"$REPO_ROOT"/}
                      kubectl -n chrome-cell get browserpools,pods

Try it:
  curl -s -X POST $URL/v1/sessions          # lease a cell
  CHROME_CELL_URL=$URL uv run examples/python/playwright_connect.py

Cells already running keep their old image until they are recycled (release a session or
delete the pod). Delete the cluster with: make k3d-down
EOF
}

case "${1:-}" in
  up) up ;;
  down) k3d_down "$CLUSTER" "$KUBECONFIG_FILE" ;;
  *) die "usage: $0 up|down" ;;
esac
