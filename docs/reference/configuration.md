# Configuration reference

## Gateway

The gateway reads its settings from the environment once at startup. An empty value counts as unset. An invalid value prints `chrome-cell-gateway: invalid configuration: <reason>` and exits with code 2.

| Variable | Default | Notes |
| --- | --- | --- |
| `LISTEN_HOST` | `0.0.0.0` | Address to listen on. |
| `LISTEN_PORT` | `8080` | 1 to 65535. |
| `GATEWAY_TOKEN` | unset | Shared token for the API, CDP, live view, desktop and DevTools. It also derives the key that signs ticket cookies. Unset: no auth at all. Set but empty (or only whitespace): a startup error. |
| `PUBLIC_URL` | unset | The URL clients use to reach the gateway, for example `https://browsers.example.com`. Absolute `http` or `https`, may include a path prefix, no query or fragment. Used for returned URLs, cookie paths and the `Origin` check. Unset: derived per request from `X-Forwarded-Proto`, `X-Forwarded-Host` and `Host`. |
| `CELLS` | unset | Comma-separated cell hostnames. Set: static mode, every cell in pool `default`, leases in memory, one gateway only. Unset: Kubernetes mode. Entries must be unique hostnames (letters, digits, `.`, `-`, `_`). |
| `CELL_CDP_PORT` | `9223` | Port of each cell's CDP forwarder. |
| `CELL_VNC_PORT` | `3000` | Port of each cell's KasmVNC web server. |
| `POD_NAMESPACE` | the service account's namespace | Kubernetes mode. The namespace whose cell pods the gateway leases. |
| `CELL_SELECTOR` | `app.kubernetes.io/name=chrome-cell` | Kubernetes mode. Label selector for cell pods. Equality-based only: `k=v`, `k==v`, `k!=v`, `k`, `!k`, comma-separated. |
| `DEFAULT_TTL_SECONDS` | `300` | TTL of sessions that do not set `ttlSeconds`, and of every `/v1/connect` session. 0 to 315360000. 0 means never expire. |
| `MAX_WAIT_SECONDS` | `300` | Upper bound for any acquire's `wait`. |
| `CONNECT_WAIT_SECONDS` | `30` | Default `wait` for `/v1/connect`. Must not exceed `MAX_WAIT_SECONDS`. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |

Kubernetes mode also reads `KUBERNETES_SERVICE_HOST` and `KUBERNETES_SERVICE_PORT` (set by Kubernetes) and the service account's token and CA under `/var/run/secrets/kubernetes.io/serviceaccount/`. It only runs inside a pod. It rereads the token every 60 seconds and after any 401.

Fixed values, not configurable:

| What | Value |
| --- | --- |
| Messages held per agent connection while a human has the lock | 10,000 messages or 64 MiB |
| WebSocket ping interval to clients and cells | 30 s, answer within 15 s |
| Upstream handshake timeout (CDP, desktop) | 10 s |
| Reaper interval | 5 s |
| Static mode probe of each cell's `/json/version` | every 5 s, 2 s timeout |
| Time a `DELETE /v1/sessions/{id}` waits before answering 503 | 10 s |
| Request body limit | 1 MiB |
| Lame-duck period after SIGTERM (Kubernetes mode only), `/readyz` answers 503 | 5 s |
| Shutdown, signal to exit, worst case | 24 s (lame duck 5, socket closes 2, handlers 6 plus 6 to unwind, releases 5) |
| Time a closing WebSocket gets before its connection is cut | about 2 s |
| HTTP proxy to a cell (desktop, DevTools files) with no data | 60 s, then cut |
| Ticket cookie lifetime | 12 h |
| Ticket ownership check (shared per session) | at most every 2 s |

The gateway image runs as uid and gid 10001, exposes 8080, and works with a read-only root filesystem. Its entry point is `python -m chrome_cell_gateway`.

## Cell image

`ghcr.io/peterrauscher/chrome-cell`. Every variable has its default applied where it is used, so an empty value behaves like an unset one (except `DISPLAY`, which belongs to the base image).

| Variable | Default | Notes |
| --- | --- | --- |
| `CHROME_PROFILE_DIR` | `/config/chrome` | Chrome's `--user-data-dir`. Must be a dedicated directory below `/config`: absolute, no `.` or `..`, no trailing slash, every component starting with a letter or digit followed by letters, digits, `.`, `_` or `-`, and not under `/config/ssl` or `/config/Downloads`. A bad value is logged and retried every 30 seconds, and Chrome does not start. Reserved in BrowserPools. |
| `CHROME_EPHEMERAL_PROFILE` | `0` | `1` deletes the profile directory and `~/Downloads` before every Chrome start. Reserved in BrowserPools (the operator sets it from `spec.cell.profile`). |
| `CDP_PORT` | `9222` | Chrome's DevTools port, on loopback. Reserved in BrowserPools. |
| `CDP_PROXY_PORT` | `9223` | Port the forwarder exposes CDP on. Reserved in BrowserPools. |
| `LAUNCH_URL` | `about:blank` | Page Chrome opens on start. Surrounding whitespace is trimmed, and empty means `about:blank`. A value starting with `-` is refused (logged, retried every 30 seconds), because Chrome would read it as a switch. |
| `CHROME_SANDBOX` | `0` | `1` turns Chrome's sandbox on. Needs seccomp `Unconfined` (Docker: `--security-opt seccomp=unconfined`) and unprivileged user namespaces on the host. Reserved in BrowserPools (use `chromeSandbox`). |
| `CHROME_FLAGS` | empty | Extra Chrome flags, split on any whitespace Chromium trims (space, tab, newline, `\v`, `\f`, `\r`). No quoting, no glob expansion. Entries for switches the cell owns (`--user-data-dir`, `--remote-debugging-address`, `--remote-debugging-port`, `--remote-allow-origins`, `--no-sandbox`, with one or two leading dashes) and a bare `--` are dropped, each with a log line. |
| `TITLE` | `chrome-cell` | Title of the KasmVNC page. |
| `S6_KILL_GRACETIME` | `500` | Milliseconds the supervisor waits for leftover processes on stop. |

From the LinuxServer base image:

| Variable | Default | Notes |
| --- | --- | --- |
| `SUBFOLDER` | `/` | Path KasmVNC serves under. The gateway expects `/desktop/<cell>/`. Reserved in BrowserPools. |
| `PUID`, `PGID` | `911` | Uid and gid of the browser user `abc`. The operator sets 1000. |
| `TZ` | | Time zone, for example `UTC` or `America/Los_Angeles`. |
| `DISABLE_IPV6` | | When set, the CDP forwarder listens on IPv4 only. |

The base image has other options. `CUSTOM_PORT` and `CUSTOM_HTTPS_PORT` are reserved in BrowserPools because the Service, probes and NetworkPolicy depend on the fixed ports. `PASSWORD` and `CUSTOM_USER` are reserved because they turn on basic auth in the desktop, which the gateway's proxy cannot answer.

Chrome starts with `--no-first-run`, `--no-default-browser-check`, `--disable-search-engine-choice-screen`, `--hide-crash-restore-bubble`, `--password-store=basic`, `--disable-background-timer-throttling`, `--disable-backgrounding-occluded-windows`, `--disable-renderer-backgrounding` and `--disable-hang-monitor`, then the accepted `CHROME_FLAGS`, then the switches the cell owns (`--user-data-dir`, `--remote-debugging-address=127.0.0.1`, `--remote-debugging-port`, and `--no-sandbox --test-type` while the sandbox is off), then `LAUNCH_URL`. A managed policy blocks pages on public origins from loopback and local addresses (`LoopbackNetworkBlockedForUrls`, `LocalNetworkBlockedForUrls`) and turns off the password manager, translation, address and card autofill, and the Privacy Sandbox prompt.

On amd64 the image installs Google Chrome (158 when this was written). On arm64 it installs Debian's Chromium (156). Debian's wrapper script adds its own switches on arm64, among them `--disable-pings`, `--enable-remote-extensions`, and `--disable-dev-shm-usage` when `/dev/shm` has less than 3.8 GB free. It also reorders arguments, which is why the cell drops `CHROME_FLAGS` entries for its own switches instead of relying on order.

On every start, before the base image's init steps run as root, the cell rebuilds `/defaults` from a root-owned copy in the image. It then checks 16 fixed paths under `/config` that those steps write, removes any symlink among them, and logs each one. Nothing else under `/config` is touched. [security.md](../security.md#what-still-runs-as-root-at-start) lists what still runs as root.

### Environment the operator sets on cells

In this order, before the pool's `spec.cell.env`:

| Variable | Value |
| --- | --- |
| `POD_NAME` | The pod's name (from `metadata.name`). |
| `SUBFOLDER` | `/desktop/$(POD_NAME)/` |
| `CHROME_SANDBOX` | `1` with `chromeSandbox: true`, else `0`. |
| `CHROME_EPHEMERAL_PROFILE` | `0` with `profile` set, else `1`. |
| `PUID`, `PGID` | `1000`, unless the pool's `env` sets them. |

### Compose

[`docker-compose.yml`](../../docker-compose.yml) reads these from your shell:

| Variable | Default | Effect |
| --- | --- | --- |
| `GATEWAY_TOKEN` | unset | Passed to the gateway only when set in your shell. |
| `GATEWAY_BIND` | `127.0.0.1` | Host address the gateway's port is published on. `0.0.0.0` exposes it on every interface: set a token first. |
| `GATEWAY_PORT` | `8080` | Host port of the gateway. |
| `TAG` | `dev` | Tag of the cell and gateway images. |

Each cell sets `SUBFOLDER=/desktop/<service>/` and `CHROME_EPHEMERAL_PROFILE=1`, with `shm_size: 1g`, and sits on its own network that only the gateway joins. The gateway sets `CELLS=cell-0,cell-1`. To add a cell, add a service with its own `SUBFOLDER` and network, add that network to the gateway, and append the cell's name to `CELLS`.

## Ports

| Component | Port | Bound to | Purpose |
| --- | --- | --- | --- |
| Cell | 9222 | loopback | Chrome DevTools |
| Cell | 9223 (`cdp`) | all interfaces | CDP forwarder to 9222. Accepts IPv4 and IPv6. |
| Cell | 3000 (`ui-http`) | all interfaces | KasmVNC web server (nginx), no auth |
| Cell | 3001 (`ui-https`) | all interfaces | Same over https, no auth. The NetworkPolicy does not admit it. |
| Cell | 6901 | loopback | KasmVNC WebSocket backend |
| Cell | 6900 | all interfaces | The base image's `kclient` service. The NetworkPolicy does not admit it. |
| Gateway | 8080 (`http`) | all interfaces | API, CDP, dashboard, desktop proxy, metrics |
| Operator | 8081 | all interfaces | Health and readiness probes |
| Operator | 8443 | all interfaces | Metrics, HTTPS with authentication |

Chrome's DevTools rejects `Host` headers that are not an IP address or `localhost`. Anything that talks to port 9223 directly must send `Host: localhost` and no `Origin` header.

## Kubernetes labels and annotations

On cell pods:

| Key | Value | Set by | Purpose |
| --- | --- | --- | --- |
| `app.kubernetes.io/name` | `chrome-cell` | operator | Selects every cell. The gateway's default `CELL_SELECTOR`. |
| `app.kubernetes.io/instance` | pool name | operator | The cell's pool. |
| `app.kubernetes.io/managed-by` | `chrome-cell-operator` | operator | The operator's own objects. |
| `chrome-cell.peterrauscher.dev/template-hash` | 16 hex characters | operator | Template the pod was created from. Private to the operator. |
| `chrome-cell.peterrauscher.dev/profile` | `persistent` or `ephemeral` | operator | Whether the cell keeps its profile across sessions. The gateway treats a cell as ephemeral only if this label says `ephemeral` and the pod mounts no PersistentVolumeClaim. A missing or unknown label counts as persistent. The gateway gives persistent cells only to acquires that name their pool or cell. Not part of the template hash. |
| `chrome-cell.peterrauscher.dev/leased` (label) | `"true"` | gateway | Written with the lease, never removed. Selects leased cells for the PodDisruptionBudget. |
| `chrome-cell.peterrauscher.dev/lease` (annotation) | lease JSON | gateway | The session. Present means leased. |

The lease annotation is compact JSON:

```json
{"id":"agents-0.6un0-qpJZKv6ymQvaTsasQ","holder":"my-agent","lock":"agent","lockHolder":"","createdAt":"2026-12-04T12:00:00Z","expiresAt":"2026-12-04T12:05:00Z","ttlSeconds":300,"metadata":{}}
```

Only the gateway writes it. The operator only checks whether it is present.

On other pods:

| Key | Value | Purpose |
| --- | --- | --- |
| `app.kubernetes.io/name` | `chrome-cell-gateway` | Gateway pods. The cell NetworkPolicy admits them. |
| `chrome-cell.access/cdp` | `"true"` | Any pod in the namespace with this label can reach cells on 9223 and 3000 directly. |

Cell pods also get:

- Probes on `GET /json/version`, port `cdp`. See [operations.md](../operations.md#health-endpoints) for periods and thresholds.
- `terminationGracePeriodSeconds: 10`, no service account token, no service links, `fsGroup: 1000` with `fsGroupChangePolicy: OnRootMismatch` (a large persistent profile is not re-chowned on every start).
- A preferred anti-affinity that spreads a pool's cells across nodes.
- Volumes: `/dev/shm` as a memory `emptyDir` of `shmSize`, and `/config` as an `emptyDir` or the profile claim.
- One container, named `chrome`.
