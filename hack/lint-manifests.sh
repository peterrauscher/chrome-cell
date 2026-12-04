#!/usr/bin/env bash
# Render every kustomization with the operator's pinned kustomize (operator/bin/kustomize, see
# `make -C operator kustomize`). Fails on the first one that does not build.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
KUSTOMIZE="$PWD/operator/bin/kustomize"

render() {
  echo "kustomize build $1"
  "$KUSTOMIZE" build "$2" >/dev/null
}

for dir in operator/config/default operator/config/samples hack/k3d/platform \
  test/e2e/k8s/platform; do
  render "$dir" "$dir"
done

# The homelab overlay reads a git-ignored token file that each install creates. Render a copy
# with a placeholder token instead of writing into the real overlay.
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
mkdir -p "$scratch/k8s" "$scratch/operator"
cp -R operator/config "$scratch/operator/config"
cp -R k8s/homelab "$scratch/k8s/homelab"
printf 'lint-placeholder' >"$scratch/k8s/homelab/gateway-token"
render k8s/homelab "$scratch/k8s/homelab"
