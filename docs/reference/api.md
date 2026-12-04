# HTTP API reference

The gateway listens on port 8080 (`LISTEN_PORT`). Request and response bodies are JSON with camelCase fields. Every `GET` route also answers `HEAD`.

Examples use `http://localhost:8080` and omit the auth header. Ids are shortened for reading.

## Authentication

Until the gateway has learned its cells, every route except `/healthz` and `/readyz` answers 503 `not_ready`, the dashboard and `/metrics` included. In Kubernetes mode that means the first pod list has arrived. In static mode every hostname in `CELLS` must also have resolved once. After that, requests whose socket peer is any of a cell's addresses (every pod IP, IPv4-mapped IPv6 included) are refused with 403 `forbidden` on every route except `/healthz`, with or without a token. The gateway checks the peer address only, never forwarded headers.

With `GATEWAY_TOKEN` set, every route except `/`, `/static/*`, `/healthz`, `/readyz` and `/metrics` requires a credential:

| Route | Accepted credentials |
| --- | --- |
| `/v1/**` (except the DevTools zone below), `/json/version` | `Authorization: Bearer <token>` or `?token=<token>` |
| `/desktop/<cell>/**` | The above, or a desktop ticket for that cell |
| `/v1/sessions/<id>/devtools/**` | The above, or a DevTools ticket for that session |

A ticket is the cookie `chrome_cell_ticket`. It is never the token: it is signed with a key derived from the token (HMAC-SHA256), names one zone and one session, and expires after 12 hours. In the two ticket zones:

- A `GET` or `HEAD` that is not a WebSocket upgrade and carries `?token=` is answered with `303 See Other` to the same URL without `token` (other query parameters, such as `ws=`, are kept), plus `Set-Cookie: chrome_cell_ticket=<ticket>; HttpOnly; Path=<zone>`. The zone is `/desktop/<cell>/` or `/v1/sessions/<id>/devtools/`, behind any `PUBLIC_URL` path prefix. Over https the cookie adds `Secure; SameSite=None`, over http `SameSite=Lax`. On a desktop with no session, no ticket is issued and the request gets the route's own answer (409 `cell_not_leased`).
- A desktop ticket is valid only while the session it was issued for holds that cell. A DevTools ticket is valid only for its session id. WebSockets check this against the source of truth on every upgrade. Ticket-authenticated HTTP checks it at most every 2 seconds per session, so a ticket stops working within about 2 seconds of its session ending, even on a replica whose view lags.
- A WebSocket upgrade, or a method other than `GET`, `HEAD` and `OPTIONS`, authenticated by the ticket alone must carry an `Origin` header equal to the gateway's origin. Otherwise it gets 401.
- No `Cookie` header is forwarded to the cell. Responses from the cell never carry `Set-Cookie` or `Service-Worker-Allowed`: the gateway strips them. A request with `Service-Worker: script` gets 403 `forbidden` and never reaches the cell.

A failed check answers 401 `unauthorized` with `WWW-Authenticate: Bearer`. Without a token there is no auth and no ticket. A token that is set but empty is a startup error.

## Objects

### Session

```json
{
  "id": "cell-0.6un0-qpJZKv6ymQvaTsasQ",
  "cell": "cell-0",
  "pool": "default",
  "holder": "my-agent",
  "lock": "agent",
  "lockHolder": "",
  "createdAt": "2026-12-04T12:00:00Z",
  "expiresAt": "2026-12-04T12:05:00Z",
  "ttlSeconds": 300,
  "metadata": {"task": "demo"},
  "cdpUrl": "ws://localhost:8080/v1/sessions/cell-0.6un0-qpJZKv6ymQvaTsasQ/cdp",
  "liveUrl": "http://localhost:8080/?session=cell-0.6un0-qpJZKv6ymQvaTsasQ",
  "desktopUrl": "http://localhost:8080/desktop/cell-0/"
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `id` | string | `<cell>.<nonce>`, the nonce being 22 URL-safe base64 characters. |
| `cell`, `pool` | string | The leased cell and its pool. |
| `holder` | string | From the acquire request. Empty if none was given. |
| `lock` | `"agent"` or `"human"` | Who drives. |
| `lockHolder` | string | Holder of the human lock. Empty under `agent`. `"human"` when the lock was taken without a holder. |
| `createdAt` | string | RFC 3339, UTC, whole seconds. |
| `expiresAt` | string or null | RFC 3339, UTC, whole seconds, rounded up. `null` when `ttlSeconds` is 0. |
| `ttlSeconds` | integer | 0 means never expires. |
| `metadata` | object | String values only. |
| `cdpUrl`, `liveUrl`, `desktopUrl` | string | Built from `PUBLIC_URL`, or from the request's `X-Forwarded-Proto`, `X-Forwarded-Host` and `Host`. Never contain the token. |

### Cell

```json
{"name": "cell-1", "pool": "default", "state": "idle", "ready": true, "profile": "ephemeral", "session": null}
```

| Field | Type | Notes |
| --- | --- | --- |
| `name` | string | Pod name (Kubernetes) or hostname (static mode). |
| `pool` | string | `default` in static mode. |
| `state` | `"idle"`, `"leased"` or `"unready"` | See [concepts](../concepts.md#cell-states). |
| `ready` | boolean | The browser answers its readiness check. |
| `profile` | `"ephemeral"` or `"persistent"` | `ephemeral` only if the pod label `chrome-cell.peterrauscher.dev/profile` says `ephemeral` and the pod mounts no PersistentVolumeClaim. Anything else, a missing label included, is `persistent`. Always `ephemeral` in static mode. |
| `session` | Session or null | The session holding the cell. `null` while idle, unready, or when its lease annotation cannot be parsed. |

## Health and metrics

### `GET /healthz`

Always `200 {"ok": true}`. No auth.

### `GET /readyz`

`200 {"ok": true}` once the gateway has learned its cells (static mode: every cell hostname has resolved once), else `503 {"ok": false}`. Also `503 {"ok": false}` from the moment the gateway gets SIGTERM, so load balancers stop sending it traffic during its lame-duck period (see [Shutdown](#shutdown)). No auth. Requests from a cell's address get 403 once the gateway knows its cells.

### `GET /metrics`

Prometheus text format. No auth. Metrics are listed in [operations.md](../operations.md#metrics).

### `GET /`, `GET /static/*`

The dashboard. No auth. `/?session=<id>` opens a session, `/?session=<id>&embed=1` the embeddable view. See [human-in-the-loop.md](../human-in-the-loop.md).

## Cells

### `GET /v1/cells`

```json
{"cells": [ {"name": "cell-0", "pool": "default", "state": "leased", "ready": true, "session": {"id": "cell-0.6un0-qpJZKv6ymQvaTsasQ"}} ]}
```

All cells, sorted by pool, then by name in natural order (`pool-2` before `pool-10`). Each `session` is a full Session object, shortened here.

### `GET /v1/cells/{name}`

One Cell. 404 `cell_not_found` if the gateway does not know the name.

## Sessions

### `POST /v1/sessions`

Acquire a cell. Every field is optional, and an empty body is the same as `{}`.

```json
{
  "pool": "agents",
  "cell": "agents-3",
  "ttlSeconds": 900,
  "wait": 30,
  "holder": "my-agent",
  "lock": "agent",
  "metadata": {"task": "checkout"}
}
```

| Field | Type | Default | Validation |
| --- | --- | --- | --- |
| `pool` | string | any pool | 1 to 253 characters |
| `cell` | string | any cell | 1 to 253 characters |
| `ttlSeconds` | integer | `DEFAULT_TTL_SECONDS` (300) | 0 to 315360000 |
| `wait` | number | 0 | 0 or more, capped at `MAX_WAIT_SECONDS` |
| `holder` | string | `""` | 1 to 253 characters |
| `lock` | string | `"agent"` | `"agent"` or `"human"` |
| `metadata` | object | `{}` | String values only, at most 16384 bytes as JSON |

The gateway picks the lowest idle cell (by pool name, then natural order of name) that matches `pool` and `cell`, and writes the lease. A request that names neither `pool` nor `cell` only considers cells whose `profile` is `ephemeral`. With no idle match it waits up to `wait` seconds for one. If the client goes away while waiting, the acquire is cancelled. If it goes away as the lease lands, the gateway releases that lease in the background.

| Status | Body |
| --- | --- |
| 201 | The Session. |
| 400 `invalid_request` | Not a JSON object, an unknown field, a failed validation, or a `Content-Encoding` other than `identity`. |
| 404 `cell_not_found` | `cell` names a cell the gateway does not know. Answered without waiting. |
| 409 `cell_busy` | `cell` was not idle within `wait`. |
| 413 `request_too_large` | Body over 1 MiB. |
| 503 `no_capacity` | No matching idle cell within `wait`, including for a pool that has no cells. If the request named neither pool nor cell and idle persistent cells exist, the message adds that persistent pools must be requested by name. `Retry-After: 2`. |
| 503 `not_ready` | The gateway has not learned its cells yet. `Retry-After: 1`. |
| 503 `store_unavailable` | The Kubernetes API failed, or the lease write could not be confirmed. `Retry-After: 1`. |
| 503 `shutting_down` | The replica is stopping, also for a request that was already waiting for a cell. No lease was written. `Retry-After: 1`. |

### `GET /v1/sessions`

```json
{"sessions": [ {"id": "cell-0.6un0-qpJZKv6ymQvaTsasQ", "cell": "cell-0", "lock": "agent"} ]}
```

Every live session, as full Session objects (shortened here), sorted like cells.

### `GET /v1/sessions/{id}`

The Session. 404 `session_not_found` if it ended, never existed, or the id is malformed. A session this replica has not seen yet, such as one another replica created a moment ago, is read from the source of truth.

### `DELETE /v1/sessions/{id}`

Release the session. Its sockets are closed on every replica and its cell is recycled (Kubernetes: the pod is deleted, static mode: the browser is restarted).

| Status | Body |
| --- | --- |
| 204 | Released. |
| 404 `session_not_found` | Already ended. |
| 503 `store_unavailable` | The release did not finish within 10 seconds. A release is always running in the background when you get this, and it continues until it succeeds or the lease is gone. A malformed id answers 404 at once. |

### `POST /v1/sessions/{id}/keepalive`

Sets `expiresAt` to now plus `ttlSeconds`. No body. Returns 200 with the Session, or 404 `session_not_found`.

### `PUT /v1/sessions/{id}/lock`

A human takes control. Optional body `{"holder": "<name>"}` (1 to 253 characters, no other fields). Returns 200 with the Session, now `"lock": "human"`, and `lockHolder` set to `holder` or `"human"`. From now on the gateway holds every message agents send to this browser.

### `DELETE /v1/sessions/{id}/lock`

Hand back to the agent. Returns 200 with the Session, now `"lock": "agent"`. Held messages are delivered in order.

Lock and keepalive read the lease from the source of truth before writing, so they answer with the current state even right after another replica changed it. They return 404 `session_not_found` for an ended session and 503 `store_unavailable` if the lease kept changing under them.

## Browser connections

All of these are WebSockets unless noted. Before the upgrade they can fail with an HTTP error: 400 for a plain HTTP request, 401, 404 `session_not_found`, 502 `upstream_unavailable` when the cell's browser does not answer within 10 seconds, or 503 `shutting_down` when this replica is stopping (retry: another replica serves you). A socket upgraded while shutdown begins is closed with 1001 at once.

### `GET /v1/sessions/{id}/cdp`

Browser-level CDP for the session's cell. The gateway confirms from the source of truth that the session still holds this pod, then relays frames both ways unchanged. While `lock` is `human`, frames from the client are held (see [Close codes](#close-codes)). An attached socket renews the lease.

### `GET /v1/sessions/{id}/json`, `/json/list`, `/json/version` (HTTP)

Chrome's discovery JSON for the session's browser, each also with a trailing slash. `/json` is the same as `/json/list`. Every `webSocketDebuggerUrl` and `devtoolsFrontendUrl` is rewritten to the gateway:

```json
[
  {
    "id": "ABC",
    "type": "page",
    "title": "about:blank",
    "url": "about:blank",
    "webSocketDebuggerUrl": "ws://localhost:8080/v1/sessions/cell-0.6un0.../devtools/page/ABC",
    "devtoolsFrontendUrl": "http://localhost:8080/v1/sessions/cell-0.6un0.../devtools/inspector.html?ws=localhost:8080/v1/sessions/cell-0.6un0.../devtools/page/ABC"
  }
]
```

`/json/version` returns Chrome's version object with `webSocketDebuggerUrl` set to the session's `cdpUrl`. Playwright's `connect_over_cdp("http://localhost:8080/v1/sessions/<id>")` uses it.

### `/v1/sessions/{id}/devtools/{path}` (any method)

- As a WebSocket: target-level CDP for one page, with the same pause rules and lease renewal as `/cdp`.
- Over HTTP: Chrome's bundled DevTools frontend, served from the cell. This path is a ticket zone (see [Authentication](#authentication)). Open it in its own tab, never in an iframe of another page on the gateway's origin. Service-worker script requests get 403 `forbidden`.

### `GET /v1/connect`

Acquire on connect. Leases a cell, relays browser-level CDP, and releases the cell when the socket closes.

| Query parameter | Default | Notes |
| --- | --- | --- |
| `pool` | any | 1 to 253 characters |
| `cell` | any | 1 to 253 characters |
| `holder` | `""` | 1 to 253 characters |
| `wait` | `CONNECT_WAIT_SECONDS` (30) | Seconds, capped at `MAX_WAIT_SECONDS` |
| `token` | | Auth only |

The TTL is `DEFAULT_TTL_SECONDS`, renewed while connected. Errors before the upgrade are those of `POST /v1/sessions`: no idle cell within `wait` answers 503 `no_capacity`. Any other parameter is 400.

### `GET /json/version`, `GET /v1/connect/json/version` (HTTP)

Each also with a trailing slash. For clients that discover the WebSocket over HTTP:

```json
{"Browser": "chrome-cell", "Protocol-Version": "1.3", "webSocketDebuggerUrl": "ws://localhost:8080/v1/connect"}
```

Query parameters of the request are copied to `webSocketDebuggerUrl`, except `token`.

### `GET /v1/sessions/{id}/cast`

The live view: a screencast of the session's page, plus control and input. See [Cast protocol](#cast-protocol).

### `/desktop/{cell}/{path}` (any method)

Reverse proxy, HTTP and WebSocket, to the cell's KasmVNC at `http://<cell>:3000/desktop/<cell>/<path>`. This path is a ticket zone. `/desktop/{cell}` without the trailing slash belongs to the zone too: a `GET` with `?token=` answers 303 to `/desktop/{cell}/` with the ticket set, and other slashless requests get 308 to `/desktop/{cell}/`, query kept. Service-worker script requests get 403 `forbidden`. An HTTP response that sends nothing for 60 seconds, headers included, is cut off.

| Status | Body |
| --- | --- |
| 404 `cell_not_found` | Unknown cell. |
| 409 `cell_not_leased` | The cell has no session. Acquire it first. |
| 502 `upstream_unavailable` | The cell has no address yet or its desktop did not answer. |
| 401 `unauthorized` | Besides the usual causes, a ticket whose session no longer holds this cell. |

Desktop WebSockets are bound to the session that held the cell when they opened, and closed when it ends.

## Cast protocol

`GET /v1/sessions/{id}/cast` upgrades to a WebSocket of JSON text frames. The gateway runs one screencast per session per replica and shares it among viewers.

### Server to client

```json
{"type": "hello", "session": {"id": "cell-0.6un0...", "lock": "agent"}}
{"type": "session", "session": {"id": "cell-0.6un0...", "lock": "human", "lockHolder": "dashboard"}}
{"type": "frame", "data": "<base64 JPEG>", "metadata": {"offsetTop": 0, "pageScaleFactor": 1, "deviceWidth": 1024, "deviceHeight": 681, "scrollOffsetX": 0, "scrollOffsetY": 0, "timestamp": 1764849600.1}}
{"type": "error", "error": {"code": "invalid_request", "message": "unknown message type 'zoom'"}}
```

- `hello` comes first, with the full Session.
- `session` arrives on every change of the session, such as a lock change or a renewal. A newer one replaces an unsent older one.
- `frame` carries one JPEG (quality 60, at most 1920×1080) and CDP's `Page.screencastFrame` metadata. A viewer gets only the newest frame: a slow viewer skips frames.
- `error` answers a message the gateway could not apply.

The screencast shows the most recently created page. When that page closes it moves to another page.

### Client to server

```json
{"type": "lock", "holder": "alice"}
{"type": "unlock"}
{"type": "input", "kind": "mouse", "event": "mousePressed", "x": 120, "y": 340, "button": "left", "clickCount": 1, "modifiers": 0}
{"type": "input", "kind": "key", "event": "keyDown", "key": "a", "code": "KeyA", "text": "a", "modifiers": 0}
```

- `lock` and `unlock` work like `PUT` and `DELETE /v1/sessions/{id}/lock`. `holder` is optional.
- `input` is applied only while `lock` is `human`. Otherwise it is dropped without an error.

Mouse input (`kind: "mouse"`):

| Field | Type | Notes |
| --- | --- | --- |
| `event` | string | `mouseMoved`, `mousePressed`, `mouseReleased` or `mouseWheel` |
| `x`, `y` | number | Required, finite. Page coordinates as CDP's `Input.dispatchMouseEvent` takes them. |
| `button` | string | `none` (default), `left`, `right`, `middle`, `back`, `forward`. Wheel events always use `none`. |
| `clickCount` | integer | 1 to 100, default 1. Used for press and release. |
| `modifiers` | integer | Bit mask 0 to 15: Alt 1, Ctrl 2, Meta 4, Shift 8. |
| `deltaX`, `deltaY` | number | Wheel only, default 0. |

Key input (`kind: "key"`):

| Field | Type | Notes |
| --- | --- | --- |
| `event` | string | `keyDown`, `keyUp` or `char` |
| `key`, `code` | string | DOM `KeyboardEvent.key` and `.code`, at most 64 characters |
| `text` | string | Text to type, at most 64 characters. Defaults to `key` for printable keys. |
| `modifiers` | integer | As for mouse. With Ctrl, Alt or Meta held, a key types no text. |
| `vk` | integer | Windows virtual key code, 0 to 255. Derived from `key` and `code` when absent. |

`char` types `text` (or `key`) as is. Enter types `"\r"`. Named keys such as Tab and arrows act through their key code and type nothing.

### Cast errors and closing

Before the upgrade: 400 for a plain HTTP request, 401, 404 `session_not_found`, 502 `upstream_unavailable`, 503 `shutting_down`.

After it, see the close codes below. A viewer that lets more than 32 control messages pile up unsent is closed with 1013.

## Close codes

| Code | CDP and DevTools sockets | Cast | Desktop |
| --- | --- | --- | --- |
| 1000 | Session ended or cell changed hands | Session ended | Session ended |
| 1001 | Gateway shutting down | Gateway shutting down | Gateway shutting down |
| 1011 | Browser connection lost | Browser connection lost (reconnect) | Desktop connection lost |
| 1013 | Over 10,000 messages or 64 MiB held while a human had the lock | Viewer too slow | |

CDP and desktop sockets pass other close codes through in both directions. Every client WebSocket is pinged every 30 seconds and closed if it does not answer within 15. When the gateway closes a socket and the peer does not complete the close within about 2 seconds (for example because it stopped reading), the gateway cuts the connection.

## Errors

Every error body is:

```json
{"error": {"code": "no_capacity", "message": "no idle cell in pool agents"}}
```

| Status | Code | Meaning | Headers |
| --- | --- | --- | --- |
| 400 | `invalid_request` | Malformed body or query, unknown field, plain HTTP to a WebSocket route, compressed body, or no usable public URL in the request headers | |
| 401 | `unauthorized` | Missing or wrong token, an invalid or out-of-zone ticket, or a ticket-only request from another origin | `WWW-Authenticate: Bearer` |
| 403 | `forbidden` | The request came from a cell's address | |
| 404 | `session_not_found` | The session ended, never existed, or the id is malformed | |
| 404 | `cell_not_found` | Unknown cell | |
| 404 | `not_found` | Unknown route | |
| 405 | `method_not_allowed` | Wrong method for the route | `Allow` |
| 409 | `cell_busy` | The requested cell stayed leased for the whole wait | |
| 409 | `cell_not_leased` | Desktop requested for a cell with no session | |
| 413 | `request_too_large` | Body over 1 MiB | |
| 500 | `internal` | A bug. The gateway logs it. | |
| 502 | `upstream_unavailable` | The cell's CDP or desktop endpoint did not answer | |
| 503 | `no_capacity` | No matching idle cell within `wait` | `Retry-After: 2` |
| 503 | `not_ready` | The gateway has not learned its cells yet. Every route except `/healthz` and `/readyz` answers this until then. | `Retry-After: 1` |
| 503 | `store_unavailable` | Kubernetes API failure, a write that kept conflicting, or a release still running after 10 seconds | `Retry-After: 1` |
| 503 | `shutting_down` | This replica is stopping. Every request except `/healthz` gets this once shutdown began, waiting acquires included, and nothing was done. Retry on a new connection: another replica serves you. | `Retry-After: 1`, `Connection: close` |

Other HTTP errors raised by the server framework use the code `http_error`.

## Shutdown

On SIGTERM or SIGINT:

1. `/readyz` turns 503 at once. In Kubernetes mode the gateway otherwise keeps serving for 5 seconds (the lame duck). Static mode skips this step. A second signal cuts the lame duck short.
2. Every request except `/healthz` is answered with 503 `shutting_down`, `Retry-After: 1` and `Connection: close`. Acquires still waiting for a cell end with the same error. Open WebSockets are closed with 1001, and a WebSocket caught mid-upgrade is closed with 1001 right after the upgrade.
3. The server stops listening. Handlers still running get 6 seconds, then are cancelled. Releases in progress get 5 more seconds.

The process exits within 24 seconds of the first signal. `/healthz` answers 200 until then.
