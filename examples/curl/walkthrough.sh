#!/usr/bin/env bash
# A walk through the gateway's REST API with curl: health, cells, a session's whole life.
#
#   CHROME_CELL_URL=http://localhost:8080 CHROME_CELL_TOKEN=... examples/curl/walkthrough.sh
set -euo pipefail

BASE="${CHROME_CELL_URL:-http://localhost:8080}"
BASE="${BASE%/}"
AUTH=()
if [[ -n "${CHROME_CELL_TOKEN:-}" ]]; then
  AUTH=(-H "Authorization: Bearer $CHROME_CELL_TOKEN")
fi

# Prints the request, then its response body and status.
call() {
  local method="$1" path="$2"
  shift 2
  printf '\n$ curl -X %s %s%s %s\n' "$method" "$BASE" "$path" "$*" >&2
  curl -sS --fail-with-body -X "$method" ${AUTH[@]+"${AUTH[@]}"} -w '\n[HTTP %{http_code}]\n' \
    "$@" "$BASE$path"
}

call GET /healthz
call GET /v1/cells

# Lease any idle cell for five minutes, waiting up to ten seconds for one.
created="$(call POST /v1/sessions -H 'Content-Type: application/json' \
  -d '{"holder":"curl-walkthrough","ttlSeconds":300,"wait":10,"metadata":{"task":"demo"}}')"
echo "$created"
session="$(sed -n 's/.*"id": *"\([^"]*\)".*/\1/p' <<<"$created" | head -n 1)"
[[ -n "$session" ]] || { echo "no session id in the response" >&2; exit 1; }

call GET "/v1/sessions/$session"
# Chrome's discovery JSON, rewritten to point at the gateway.
call GET "/v1/sessions/$session/json/version"
call POST "/v1/sessions/$session/keepalive"
# A human takes over; agent CDP calls are held until the lock is handed back.
call PUT "/v1/sessions/$session/lock" -H 'Content-Type: application/json' -d '{"holder":"me"}'
call DELETE "/v1/sessions/$session/lock"
call GET /v1/sessions
call DELETE "/v1/sessions/$session"
