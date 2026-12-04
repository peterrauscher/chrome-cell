# shellcheck shell=bash
# Shared helpers for hack/k3d.sh and the e2e scripts. Source it; it defines functions only.
#
# Every kubectl call goes through an explicit kubeconfig file. Nothing here reads or changes
# ~/.kube/config or the current context.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE_REPO="ghcr.io/peterrauscher/chrome-cell"
TAG="${TAG:-dev}"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# Fails unless every named component image (cell, gateway, operator) exists locally.
require_images() {
  local component ref
  for component in "$@"; do
    ref="$(image_ref "$component")"
    docker image inspect "$ref" >/dev/null 2>&1 || die "missing image $ref; run 'make build' first"
  done
}

image_ref() {
  case "$1" in
    cell) echo "${IMAGE_REPO}:${TAG}" ;;
    *) echo "${IMAGE_REPO}-$1:${TAG}" ;;
  esac
}

random_token() {
  od -An -N16 -tx1 /dev/urandom | tr -d ' \n'
}

# Seconds since the epoch, for timing phases.
now() { date +%s; }

k3d_exists() { k3d cluster get "$1" >/dev/null 2>&1; }

# k3d_up NAME KUBECONFIG HOST_PORT: a one-node cluster whose NodePort 30080 is published on
# HOST_PORT. Leaves the default kubeconfig untouched and writes the cluster's own to KUBECONFIG.
k3d_up() {
  local name="$1" kubeconfig="$2" host_port="$3"
  if ! k3d_exists "$name"; then
    log "creating k3d cluster $name (gateway on 127.0.0.1:$host_port)"
    # No ingress, service load balancer or metrics-server: the platform uses none of them. The
    # gateway port is published on loopback only; the dev cluster runs without a token.
    k3d cluster create "$name" \
      --servers 1 --agents 0 --no-lb \
      --kubeconfig-update-default=false --kubeconfig-switch-context=false \
      --k3s-arg "--disable=traefik@server:0" \
      --k3s-arg "--disable=servicelb@server:0" \
      --k3s-arg "--disable=metrics-server@server:0" \
      --port "127.0.0.1:${host_port}:30080@server:0:direct" \
      --wait --timeout 180s
  fi
  mkdir -p "$(dirname "$kubeconfig")"
  k3d kubeconfig get "$name" >"$kubeconfig"
  chmod 600 "$kubeconfig"
}

k3d_down() {
  local name="$1" kubeconfig="$2"
  if k3d_exists "$name"; then
    log "deleting k3d cluster $name"
    k3d cluster delete "$name"
  fi
  rm -f "$kubeconfig"
}

# k3d_import NAME: loads the local cell, gateway and operator images into the cluster.
k3d_import() {
  local name="$1"
  # The k3d manifests (hack/k3d, test/e2e/k8s) reference :dev. Importing another tag would leave
  # the cluster pulling or running different images than the ones just built.
  [[ "$TAG" == dev ]] || die "the k3d manifests run :dev images; build without TAG=$TAG"
  log "importing ${TAG} images into $name"
  k3d image import --cluster "$name" \
    "$(image_ref cell)" "$(image_ref gateway)" "$(image_ref operator)"
}

# install_platform KUBECONFIG PLATFORM_DIR POOLS: applies the platform kustomization, waits for
# the operator and gateway, then creates the pools. Pools are applied separately because
# kubectl cannot create a BrowserPool in the same apply that creates its CRD.
install_platform() {
  local kubeconfig="$1" platform="$2" pools="$3"
  local -a kc=(kubectl --kubeconfig "$kubeconfig")
  log "installing the platform from ${platform#"$REPO_ROOT"/}"
  "${kc[@]}" apply -k "$platform" >/dev/null
  "${kc[@]}" wait --for=condition=Established --timeout=60s \
    crd/browserpools.chrome-cell.peterrauscher.dev >/dev/null
  "${kc[@]}" -n chrome-cell rollout status deployment/chrome-cell-controller-manager --timeout=180s
  "${kc[@]}" -n chrome-cell rollout status deployment/chrome-cell-gateway --timeout=180s
  log "creating pools from ${pools#"$REPO_ROOT"/}"
  "${kc[@]}" apply -f "$pools" >/dev/null
  wait_pools_ready "$kubeconfig" 300
}

# Waits until every BrowserPool reports Ready=True.
wait_pools_ready() {
  local kubeconfig="$1" timeout="$2"
  kubectl --kubeconfig "$kubeconfig" -n chrome-cell wait browserpools --all \
    --for=condition=Ready --timeout="${timeout}s"
}
