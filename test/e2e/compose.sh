#!/usr/bin/env bash
# End-to-end run against the Docker Compose quickstart stack: bring it up with a token, run the
# suite, collect logs, tear it down. Artifacts land in artifacts/e2e/compose/.
#
#   test/e2e/compose.sh [pytest args...]
#
# KEEP=1 leaves the stack up afterwards. E2E_GATEWAY_PORT (default 38200) picks the host port.
# Uses the existing :dev images (TAG to override); run `make build` first.
set -euo pipefail

# shellcheck source=hack/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../hack/lib.sh"

PROJECT=cc-e2e
PORT="${E2E_GATEWAY_PORT:-38200}"
ARTIFACTS="$REPO_ROOT/artifacts/e2e/compose"
COMPOSE=(docker compose -p "$PROJECT" -f "$REPO_ROOT/docker-compose.yml")

require_images cell gateway
rm -rf "$ARTIFACTS"
mkdir -p "$ARTIFACTS"

# The gateway port is published on 127.0.0.1 only (GATEWAY_BIND); `localhost` may try [::1] first.
export E2E_TARGET=compose E2E_GATEWAY_URL="http://127.0.0.1:$PORT"
E2E_TOKEN="$(random_token)"
export E2E_TOKEN GATEWAY_TOKEN="$E2E_TOKEN" GATEWAY_PORT="$PORT"
export E2E_POOL=default E2E_POOL_SIZE=2
export E2E_ARTIFACTS="$ARTIFACTS" E2E_COMPOSE_PROJECT="$PROJECT" TAG

finish() {
  local status=$?
  log "collecting logs into ${ARTIFACTS#"$REPO_ROOT"/}/logs"
  (cd "$REPO_ROOT/test/e2e" && uv run --frozen python -m support.collect) || true
  if [[ "${KEEP:-0}" == 1 ]]; then
    log "KEEP=1: stack $PROJECT left up at $E2E_GATEWAY_URL (token: $E2E_TOKEN)"
  else
    "${COMPOSE[@]}" down --volumes --remove-orphans --timeout 10 >/dev/null 2>&1 || true
  fi
  log "compose e2e finished in $(($(now) - STARTED)) s (exit $status)"
  exit "$status"
}

STARTED="$(now)"
trap finish EXIT

# A previous run that was killed may have left the project behind.
"${COMPOSE[@]}" down --volumes --remove-orphans --timeout 10 >/dev/null 2>&1
log "starting compose project $PROJECT on $E2E_GATEWAY_URL"
"${COMPOSE[@]}" up --detach --wait --wait-timeout 180 --no-build --pull never
E2E_SETUP_SECONDS=$(($(now) - STARTED))
export E2E_SETUP_SECONDS
log "stack up in $E2E_SETUP_SECONDS s"

cd "$REPO_ROOT/test/e2e"
uv run --frozen pytest --junitxml="$ARTIFACTS/junit.xml" "$@"
