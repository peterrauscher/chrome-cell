# Quickstart

This runs chrome-cell on one machine with Docker Compose: two cells and one gateway. It takes you through a token, the dashboard, a session over the REST API, a human takeover and cleanup.

You need Docker with the Compose plugin, `make`, `curl` and `jq`. The Playwright step uses [uv](https://docs.astral.sh/uv/).

## Start the stack with a token

```bash
git clone https://github.com/peterrauscher/chrome-cell.git
cd chrome-cell
export GATEWAY_TOKEN="$(openssl rand -hex 32)"
make up
```

`make up` runs `docker compose up --detach --wait`. The first run builds `ghcr.io/peterrauscher/chrome-cell:dev` from `cell/` and `ghcr.io/peterrauscher/chrome-cell-gateway:dev` from `gateway/`. It returns once both cells answer CDP and the gateway is healthy. Later runs reuse those images, so after pulling new commits run `make build` first.

Compose passes `GATEWAY_TOKEN` from your shell to the gateway only when it is set. Without it the gateway accepts every request. A token that is set but empty stops the gateway at startup, so it cannot silently run without auth. The gateway's port is published on 127.0.0.1 only. Set `GATEWAY_BIND=0.0.0.0` to reach it from other machines (set a token first), and `GATEWAY_PORT` to use a port other than 8080. If `localhost:8080` reaches something else on your machine, use `127.0.0.1:8080`.

The stack is defined in [`docker-compose.yml`](../docker-compose.yml):

- `cell-0` and `cell-1` run the cell image with `CHROME_EPHEMERAL_PROFILE=1`, so every browser start begins with an empty profile. They publish no host ports, and each shares a network only with the gateway, so the cells cannot reach each other.
- `gateway` runs in static mode with `CELLS=cell-0,cell-1`. All cells belong to the pool `default`.

On startup the gateway restarts both browsers before it hands out either cell, because it cannot know what an earlier gateway left in them.

## Open the dashboard

Open the dashboard with the token in the URL once:

```bash
open "http://localhost:8080/?token=$GATEWAY_TOKEN"   # or paste the URL into a browser
```

The dashboard moves the token into the tab's session storage and removes it from the address bar. Without the token in the URL, it asks for it.

You see pool `default` with `cell-0` and `cell-1`, both idle.

## Lease a cell over the REST API

```bash
export CC=http://localhost:8080
AUTH="Authorization: Bearer $GATEWAY_TOKEN"

curl -s -H "$AUTH" "$CC/v1/cells" | jq

SESSION_JSON="$(curl -s -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"holder":"quickstart","ttlSeconds":600,"wait":10}' "$CC/v1/sessions")"
echo "$SESSION_JSON" | jq
SESSION="$(echo "$SESSION_JSON" | jq -r .id)"
```

The response is the session:

```json
{
  "id": "cell-0.6un0-qpJZKv6ymQvaTsasQ",
  "cell": "cell-0",
  "pool": "default",
  "holder": "quickstart",
  "lock": "agent",
  "lockHolder": "",
  "createdAt": "2026-12-04T12:00:00Z",
  "expiresAt": "2026-12-04T12:10:00Z",
  "ttlSeconds": 600,
  "metadata": {},
  "cdpUrl": "ws://localhost:8080/v1/sessions/cell-0.6un0-qpJZKv6ymQvaTsasQ/cdp",
  "liveUrl": "http://localhost:8080/?session=cell-0.6un0-qpJZKv6ymQvaTsasQ",
  "desktopUrl": "http://localhost:8080/desktop/cell-0/"
}
```

The session lasts until you release it or until 600 seconds pass with nothing attached. The dashboard now shows `cell-0` as leased by `quickstart`.

## Drive it with Playwright

Save as `drive.py`:

```python
import os

from playwright.sync_api import sync_playwright

headers = {"Authorization": f"Bearer {os.environ['GATEWAY_TOKEN']}"}
cdp_url = f"ws://localhost:8080/v1/sessions/{os.environ['SESSION']}/cdp"

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp(cdp_url, headers=headers)
    page = browser.contexts[0].new_page()
    page.goto("https://example.com")
    input("Take control in the dashboard, then press Enter: ")
    print(page.evaluate("document.title"))
```

```bash
SESSION="$SESSION" uv run --with playwright python drive.py
```

Closing this script does not end the session. Only `DELETE /v1/sessions/{id}` or the TTL does. You can attach again with the same `cdpUrl`.

## Take control

Open the session's `liveUrl` (or click the leased cell in the dashboard) and click **Take control**. The page view gets an orange frame and the header says "Human in control".

Now press Enter in the terminal. `page.evaluate` does not return: the gateway holds every message the agent sends while a human has the lock. Click and type in the page. Then click **Hand back to agent**. The held message reaches the browser and the title prints.

The same lock is available over the API, for an agent that asks a person for help:

```bash
curl -s -X PUT -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"holder":"me"}' "$CC/v1/sessions/$SESSION/lock" | jq .lock    # "human"
curl -s -X DELETE -H "$AUTH" "$CC/v1/sessions/$SESSION/lock" | jq .lock  # "agent"
```

**Open desktop** opens the whole browser through KasmVNC in a new tab, including other tabs and dialogs. It works only while the cell is leased. [human-in-the-loop.md](human-in-the-loop.md) covers both views.

## Release the cell

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE -H "$AUTH" "$CC/v1/sessions/$SESSION"   # 204
curl -s -H "$AUTH" "$CC/v1/cells/cell-0" | jq .state
```

The release closes every socket of the session, then restarts the cell's browser. The cell reports `unready` until the new browser answers, then `idle`. The next session on `cell-0` starts with no tabs, cookies or storage from this one.

## Try acquire-on-connect

`/v1/connect` leases a cell for exactly as long as one WebSocket stays open:

```bash
CHROME_CELL_URL=$CC CHROME_CELL_TOKEN=$GATEWAY_TOKEN uv run examples/python/playwright_connect.py
```

More clients are in [connecting.md](connecting.md) and [`examples/`](../examples/).

## Clean up

```bash
make down
```

`make down` stops and removes the containers. `make clean` also removes Compose volumes, the e2e `artifacts/` directory, `.cache/` (local k3d kubeconfigs) and `operator/dist/`.

## Next

- [Concepts](concepts.md) explains sessions, TTLs and recycling.
- [Kubernetes](kubernetes.md) runs the same API on a cluster, with autoscaling and persistent profiles.
