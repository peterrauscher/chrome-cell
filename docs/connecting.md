# Connecting agents

Every agent talks to the gateway, never to a cell. Examples below use `localhost:8080`, the Compose default. Runnable versions are in [`examples/`](../examples/).

## Three ways in

| Method | Session lifetime | Use it when |
| --- | --- | --- |
| `ws://<gateway>/v1/connect` | Exactly as long as the WebSocket stays open | One script, one browser, no bookkeeping |
| `http://<gateway>` (HTTP discovery) | Same as `/v1/connect` | Your client only accepts an HTTP CDP endpoint, for example Playwright MCP |
| `POST /v1/sessions`, then `cdpUrl` | Until you release it or the TTL runs out | Jobs that reconnect, hand off to humans, or need metadata |

### Acquire on connect

```text
ws://localhost:8080/v1/connect?pool=agents&holder=my-agent&wait=60
```

All query parameters are optional:

| Parameter | Default | Meaning |
| --- | --- | --- |
| `pool` | any pool | Lease only from this pool. |
| `cell` | any cell | Lease this cell. |
| `holder` | empty | Stored as the session's `holder`. |
| `wait` | `CONNECT_WAIT_SECONDS` (30) | Seconds to wait for a free cell, capped at `MAX_WAIT_SECONDS`. |

Any other parameter (except `token`) is rejected with 400. The session uses the gateway's `DEFAULT_TTL_SECONDS`, and the gateway renews it for as long as the socket is attached. When the socket closes, for any reason, the gateway releases the cell. When the gateway itself shuts down (for example during a rolling update), it closes these sockets with code 1001 and releases their cells. See [Gateway restarts](#gateway-restarts).

If no cell frees up within `wait`, the upgrade is refused with HTTP 503 before any WebSocket exists. Clients report this as a failed handshake.

### HTTP discovery

Some clients take an HTTP URL and read `/json/version` to find the WebSocket. The gateway answers that at its root and under `/v1/connect`:

```bash
curl -s localhost:8080/json/version
```

```json
{
  "Browser": "chrome-cell",
  "Protocol-Version": "1.3",
  "webSocketDebuggerUrl": "ws://localhost:8080/v1/connect"
}
```

`GET /v1/connect/json/version` returns the same. Query parameters on the discovery request are copied onto the returned URL, except `token`. So `http://localhost:8080` behaves like `ws://localhost:8080/v1/connect`.

### Explicit sessions

```bash
curl -s -X POST localhost:8080/v1/sessions -H 'Content-Type: application/json' \
  -d '{"pool":"agents","holder":"my-agent","ttlSeconds":900,"wait":30,"metadata":{"task":"checkout"}}'
```

The response carries `cdpUrl` (`ws://localhost:8080/v1/sessions/<id>/cdp`). Connect any number of clients to it, one after another or at the same time. Disconnecting does not end the session. Release it when you are done:

```bash
curl -X DELETE localhost:8080/v1/sessions/<id>
```

Clients that want an HTTP endpoint can use `http://localhost:8080/v1/sessions/<id>`. The gateway serves Chrome's `/json/version`, `/json/list` and `/json` under it, with every URL rewritten to point back at the gateway. Playwright requests `<endpoint>/json/version/`, which works too.

Every field of the request body is described in the [API reference](reference/api.md#post-v1sessions).

## Client recipes

### Playwright (Python)

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("ws://localhost:8080/v1/connect")
    page = browser.contexts[0].new_page()
    page.goto("https://example.com")
    browser.close()
```

`browser.contexts[0]` is the browser's default context. `browser.close()` disconnects, which releases a `/v1/connect` cell. Full example: [`examples/python/playwright_connect.py`](../examples/python/playwright_connect.py). A session with a human handoff: [`examples/python/session_handoff.py`](../examples/python/session_handoff.py).

### Playwright (Node)

```js
import { chromium } from "playwright-core";

const browser = await chromium.connectOverCDP("ws://localhost:8080/v1/connect");
const page = await browser.contexts()[0].newPage();
await page.goto("https://example.com");
await browser.close();
```

`playwright-core` is enough: no browser download. Full example: [`examples/node/playwright.mjs`](../examples/node/playwright.mjs).

### Puppeteer

```js
import puppeteer from "puppeteer-core";

const browser = await puppeteer.connect({
  browserWSEndpoint: "ws://localhost:8080/v1/connect",
  defaultViewport: null,
});
const page = await browser.newPage();
await page.goto("https://example.com");
await browser.disconnect();
```

Use `browser.disconnect()`, not `browser.close()`. The gateway releases and recycles the cell when the socket closes. Full example: [`examples/node/puppeteer.mjs`](../examples/node/puppeteer.mjs).

### Playwright MCP

Point `--cdp-endpoint` at the gateway's root URL:

```json
{
  "mcpServers": {
    "chrome-cell": {
      "command": "npx",
      "args": ["-y", "@playwright/mcp@0.0.86", "--cdp-endpoint", "http://localhost:8080"],
      "env": {
        "PLAYWRIGHT_MCP_CDP_HEADERS": "Authorization: Bearer change-me"
      }
    }
  }
}
```

Drop the `env` block when the gateway has no token. The MCP server leases a cell when it first opens the browser and releases it when its connection closes. [`examples/node/mcp-check.mjs`](../examples/node/mcp-check.mjs) starts this server the way an MCP client does and checks a page snapshot (`cd examples/node && npm ci && npm run mcp`).

### Other CDP clients

Anything that speaks the Chrome DevTools Protocol over WebSocket works with `/v1/connect` or a session's `cdpUrl`. The gateway relays frames unchanged in both directions, with no size limit while the agent holds the lock. Tools such as browser-use that take a CDP URL should work the same way, but nothing in this repository tests them.

### curl

[`examples/curl/walkthrough.sh`](../examples/curl/walkthrough.sh) runs a session's whole life through the REST API.

## Authentication

When the gateway has a token (`GATEWAY_TOKEN`), every request except `/`, `/static/*`, `/healthz`, `/readyz` and `/metrics` needs it. Send it one of two ways:

| Form | Example | Works for |
| --- | --- | --- |
| Header | `Authorization: Bearer <token>` | REST calls, and WebSockets from clients that can set headers |
| Query | `?token=<token>` | WebSockets from clients that cannot set headers |

Per client:

```python
# Playwright, Python
p.chromium.connect_over_cdp(url, headers={"Authorization": f"Bearer {token}"})
```

```js
// Playwright, Node
await chromium.connectOverCDP(url, { headers: { Authorization: `Bearer ${token}` } });
// Puppeteer
await puppeteer.connect({ browserWSEndpoint: url, headers: { Authorization: `Bearer ${token}` } });
```

```bash
# Playwright MCP
PLAYWRIGHT_MCP_CDP_HEADERS="Authorization: Bearer $TOKEN"
# A raw WebSocket client
wscat -c "ws://localhost:8080/v1/connect?token=$TOKEN"
```

URLs the gateway returns never contain the token. That matters for HTTP discovery: `connect_over_cdp("http://gateway/v1/sessions/<id>?token=...")` passes the discovery request, then fails with 401 on the WebSocket URL it read back. Use the header for HTTP discovery, or connect to the `ws://` URL with `?token=` directly.

The token is never forwarded to a cell, and the gateway's access log omits query strings. Browsers that open a desktop or DevTools page get a per-session ticket cookie instead of the token, and that cookie is never accepted for `/v1` API calls. Requests that come from a cell's own address are refused with 403 `forbidden`, token or not. See [security.md](security.md).

## Waiting for capacity

An acquire that finds no idle cell can wait for one:

- `POST /v1/sessions` takes `"wait": <seconds>` in the body. The default is 0: answer at once.
- `/v1/connect` takes `?wait=<seconds>`. The default is `CONNECT_WAIT_SECONDS` (30).
- Both are capped at `MAX_WAIT_SECONDS` (300).

The gateway wakes waiting acquires when a cell changes state, so a waiter gets a cell as soon as one is idle. When the wait runs out:

| Request | Response |
| --- | --- |
| Any cell, or a pool | 503 `no_capacity` with `Retry-After: 2` |
| A named `cell` that stays busy | 409 `cell_busy` |
| A `cell` the gateway does not know | 404 `cell_not_found`, without waiting |

A pool name the gateway has never seen is treated like an empty pool: it waits, then answers `no_capacity`. A typo in `pool` therefore looks like a full pool. An acquire that names neither `pool` nor `cell` only considers ephemeral cells. If it ends in `no_capacity` while idle persistent cells exist, the message says that persistent pools must be requested by name.

An acquire whose client goes away while it waits is cancelled and leaves no lease behind. If the client disconnects at the moment the lease lands, the gateway releases that lease in the background. The one gap is a client that disconnects after the 201 response has left the gateway: that session lives until its TTL runs out, and forever with `ttlSeconds: 0`.

In Kubernetes an autoscaled pool keeps at least `minIdle` cells warm beyond the leased ones, up to `maxReplicas`. When acquires arrive faster than new cells boot, a waiting acquire gets a cell as soon as one has started, so give `wait` enough time for a cell to boot. [operations.md](operations.md#measured-numbers) has measured boot and recycle times.

## Keeping a session alive

- Stay attached. An open CDP connection renews the lease automatically.
- Between connections, call `POST /v1/sessions/{id}/keepalive`. It moves `expiresAt` to now plus the TTL.
- Set `"ttlSeconds": 0` for a session that never expires. You must then release it yourself. Until you do it holds the cell, and in Kubernetes it blocks node drains (see [kubernetes.md](kubernetes.md#node-drains)).

## What the agent sees during human control

When a human takes control, the agent's connection stays open but its commands stop reaching the browser. A call such as `page.evaluate(...)` waits until the human hands back, then completes. Events from the browser still reach the agent, so it can observe what the human does.

Plan for this:

- Client-side timeouts keep running. A Playwright action with a 30-second timeout fails if the human takes longer. Use generous timeouts for steps where a human may step in, or check the lock first.
- Read the lock with `GET /v1/sessions/{id}` (`"lock": "human"`). The Python handoff example polls it after asking for help.
- Do not stream large amounts of traffic while paused. More than 10,000 held messages or 64 MiB closes the agent connection with code 1013.

## Gateway restarts

A gateway replica that gets SIGTERM (a rolling update, a scale-down, a node drain) shuts down in two steps:

1. In Kubernetes mode it first keeps serving normally for 5 seconds, with only `/readyz` answering 503, so the Service stops sending it new connections.
2. Then it answers every HTTP request except `/healthz` with 503 `shutting_down`, `Retry-After: 1` and `Connection: close`. That includes WebSocket upgrades and acquires that are still waiting for a cell. Open WebSockets, and one caught mid-upgrade, are closed with code 1001. The process exits within 24 seconds of the signal.

With Compose (static mode) there is no 5-second phase: the gateway goes straight to step 2. No request and no socket is left hanging in either mode.

Treat 503 `shutting_down`, close code 1001 and a refused connection as "try again on a new connection":

- A REST call answered with 503 `shutting_down` (including `POST /v1/sessions`) did nothing on the stopping replica. Retry it after `Retry-After` seconds. Behind a Service or load balancer, the retry reaches another replica.
- With `/v1/connect`, the session ended with the socket. Connect again: a new cell is leased, and the old browser's state is gone.
- With an explicit session, the lease survives. Reconnect to the same `cdpUrl` after about a second.
- Do not treat other failures the same way. `no_capacity` is a real answer. A read timeout means the request may have taken effect, so retrying it blindly can, for example, lease a second cell.

With Compose there is only one gateway, so a restart means waiting for it to come back.

## WebSocket pings

Every WebSocket the gateway serves to a client (CDP, live view, desktop) gets a ping every 30 seconds and must answer within 15 seconds, or the gateway closes it. Without this, a crashed client on a half-open connection would keep its lease alive forever. When the gateway closes a socket (a release, a shutdown) and the client has stopped reading, the gateway cuts the connection about 2 seconds later, so a stuck client cannot hold up a release.

Playwright, Puppeteer and browsers answer pings on their own. Some libraries answer only while your code is reading from the socket. A Python aiohttp client that holds a connection open without reading gets dropped. Keep a reader running, or use a library that answers pings in the background.

## Close codes

The gateway closes an agent's CDP WebSocket with:

| Code | Meaning |
| --- | --- |
| 1000 | The session ended: released, expired, or its cell changed hands. |
| 1001 | The gateway is shutting down. A `/v1/connect` session is released. An explicit session stays leased: reconnect to its `cdpUrl`. See [Gateway restarts](#gateway-restarts). |
| 1011 | The connection to the browser was lost. |
| 1013 | Too much traffic was held while a human had the lock. |

Other codes Chrome sends are passed through.

## Common errors

Errors are JSON: `{"error": {"code": "...", "message": "..."}}`. For a WebSocket, the status arrives as a failed handshake.

| Status and code | Usual cause |
| --- | --- |
| 401 `unauthorized` | Missing or wrong token, or a token in the query string of an HTTP discovery URL (see above). |
| 403 `forbidden` | The request came from a cell's own address. Cells may not use the gateway. |
| 400 `invalid_request` | Unknown field in the body, unknown query parameter on `/v1/connect`, a plain HTTP request to a WebSocket endpoint, or a compressed body. |
| 404 `session_not_found` | The session was released or expired, or the id is malformed. |
| 404 `cell_not_found` | The named `cell` does not exist. |
| 409 `cell_busy` | The named `cell` stayed leased for the whole wait. |
| 502 `upstream_unavailable` | The cell's browser did not answer, for example while it restarts. |
| 503 `no_capacity` | No idle cell matched within `wait`. Retry after `Retry-After` seconds. |
| 503 `not_ready` | The gateway has not learned its cells yet. Until then every route except `/healthz` and `/readyz` answers this, the dashboard and `/metrics` included. With Compose that lasts until every cell hostname has resolved once. |
| 503 `store_unavailable` | The Kubernetes API failed, or a release is still in progress (it continues in the background). |
| 503 `shutting_down` | This gateway replica is stopping and did nothing with the request. Retry after `Retry-After` seconds: another replica serves you. See [Gateway restarts](#gateway-restarts). |

The full list is in the [API reference](reference/api.md#errors).
