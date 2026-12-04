# Concepts

## Cell

A cell is one headed Chrome browser in its own container, with a KasmVNC desktop around it. The image is `ghcr.io/peterrauscher/chrome-cell`. Chrome's DevTools port listens on loopback 9222 inside the container, and a forwarder exposes it on port 9223. KasmVNC serves the desktop on port 3000. A supervisor restarts Chrome within about a second if it exits, without restarting the container.

In Kubernetes a cell is a pod named `<pool>-<ordinal>`, for example `agents-0`. With Compose a cell is a container, and its name is the hostname listed in the gateway's `CELLS` variable.

A cell is ready when `GET http://<cell>:9223/json/version` answers 200.

## Pool

A pool is a set of identical cells.

- In Kubernetes a pool is a `BrowserPool` object. The operator creates its cells and sizes it, either to a fixed `replicas` count or from demand. See [kubernetes.md](kubernetes.md) and the [field reference](reference/browserpool.md).
- With Compose there is one pool, `default`, made of the cells in `CELLS`.

An acquire can name a pool, a specific cell, or neither. Among the idle cells that match, the gateway picks the lowest by pool name, then by ordinal (`pool-2` before `pool-10`). An acquire that names neither a pool nor a cell only gets cells with an ephemeral profile. Cells of persistent pools hold someone's logins, so they must be requested by `pool` or `cell`. Pass `pool` whenever more than one ephemeral pool exists and the choice matters.

## Session

A session is a lease on one cell. While it exists, no other session can get that cell, and the platform never deletes, replaces or resets it. A few events outside the platform's control can still end a leased cell, such as a node failure. [kubernetes.md](kubernetes.md#when-a-leased-cell-can-still-go-away) lists them.

A session has:

| Field | Meaning |
| --- | --- |
| `id` | `<cell>.<nonce>`, where the nonce is 22 URL-safe characters (128 random bits). The id names its cell, so any gateway replica can find the session with one read. |
| `holder` | Free text naming who holds it, for example your agent's name. |
| `lock` | `agent` or `human`: who may drive the browser right now. |
| `lockHolder` | Who took the human lock. Empty while the agent drives. |
| `ttlSeconds`, `expiresAt` | The time-to-live and when the lease expires unless renewed. |
| `metadata` | Your own string key-value pairs, up to 16 KiB. |
| `cdpUrl`, `liveUrl`, `desktopUrl` | Where to connect an agent, watch the session, and open its desktop. |

In Kubernetes the session is stored as the annotation `chrome-cell.peterrauscher.dev/lease` on the cell's pod. With Compose it lives in the gateway's memory. [architecture.md](architecture.md) explains why.

You get a session in one of two ways:

- `POST /v1/sessions` creates one that lasts until you release it or it expires.
- A WebSocket to `/v1/connect` creates one that lasts as long as that socket. Closing the socket releases it.

[connecting.md](connecting.md) compares the two.

```mermaid
stateDiagram-v2
    [*] --> AgentDriving: acquire
    [*] --> HumanDriving: acquire with lock human
    AgentDriving --> HumanDriving: take control (PUT lock)
    HumanDriving --> AgentDriving: hand back (DELETE lock)
    AgentDriving --> Ended: release, expiry, or connect socket closed
    HumanDriving --> Ended: release or expiry
    Ended --> [*]
```

## Lock

The lock says who drives the browser. It starts as `agent` unless the acquire asks for `human`.

While the lock is `human`:

- Messages from the agent to the browser are held by the gateway, in order. Nothing the agent sends reaches Chrome. Its pending calls do not return yet.
- Messages from the browser to the agent keep flowing. The agent still receives page events caused by the human.
- Input sent through the dashboard's live view reaches the page.

When the lock returns to `agent`, the held messages go to the browser in the order they were sent. The gateway holds at most 10,000 messages or 64 MiB per agent connection. One more closes that connection with WebSocket code 1013.

Input from the live view is dropped while the agent holds the lock. The desktop view ignores the lock: anyone using it can act while the agent drives.

## TTL and renewal

Every session has a TTL. The default is `DEFAULT_TTL_SECONDS` (300). `ttlSeconds` can be set per session from 0 to 315,360,000 (ten years). `0` means the session never expires.

A session expires at `expiresAt` unless something renews it:

- While an agent connection (CDP or DevTools WebSocket) is attached, the gateway it is attached to renews the lease about every third of the TTL.
- While the lock is `human` and a live view is open on the session, the gateway renews it too.
- `POST /v1/sessions/{id}/keepalive` renews it once.

Watching a session in the dashboard while the agent drives does not renew it. A crashed agent therefore frees its cell one TTL after its connection drops, even if someone has the dashboard open.

Every gateway replica runs a reaper every 5 seconds. It releases leases that have expired and are not kept alive, leases whose annotation cannot be parsed, and leases on pods that stopped for good (phase `Failed` or `Succeeded`).

## Release and recycling

A session ends in one of three ways: `DELETE /v1/sessions/{id}`, expiry, or the end of its `/v1/connect` socket. Every ending works the same way. Each gateway replica closes its sockets for that session (CDP, live view and desktop), then the cell is recycled:

- In Kubernetes the gateway deletes the cell's pod, and the operator creates a replacement. In an ephemeral pool the replacement takes the lowest free ordinal at once, so it may get a different name, and it starts with an empty profile. In a persistent pool the replacement waits until the old pod is gone, then comes back under the same name and mounts the same profile volume.
- With Compose the gateway tells Chrome to exit (`Browser.close`). The supervisor starts a new Chrome. The cell stays `unready` until a browser process that started after the release answers, so it is never offered with the old browser still running.

A release that fails on a transient error keeps retrying in the background until it succeeds or the lease is gone.

## Ephemeral and persistent profiles

The Chrome profile lives in `/config/chrome` inside the cell.

- Ephemeral (the default): the cell deletes the profile directory and `~/Downloads` before every Chrome start (`CHROME_EPHEMERAL_PROFILE=1`). In Kubernetes `/config` is also an `emptyDir` that goes away with the pod. Every session starts clean.
- Persistent (Kubernetes only, with `spec.cell.profile`): each cell gets a PersistentVolumeClaim named `config-<pool>-<ordinal>` mounted at `/config`. The claim outlives the pod and the pool, and the operator never deletes it. Logins and cookies survive from one session to the next on the same cell. The ordinal is the profile's identity, so a persistent pool keeps its cells at ordinals `0..N-1` and shrinks only from the top.

A persistent cell is shared state. Every session that lands on `agents-0` sees what earlier sessions on `agents-0` left in its profile. That is why an unscoped acquire never gets one. The gateway counts a cell as ephemeral only when its pod is labeled `chrome-cell.peterrauscher.dev/profile: ephemeral` and mounts no PersistentVolumeClaim. Anything else, a missing label included, counts as persistent. `GET /v1/cells` reports each cell's `profile` as `ephemeral` or `persistent`, and the dashboard marks persistent cells.

Some state lives outside the profile and survives an ephemeral reset when the container survives: Chrome's crash-report database under `/config/.config`, the NSS certificate store in `/config/.pki`, other files under `/config`, and any process started from the desktop. In Kubernetes the pod is replaced on release, so this only matters with Compose. Chrome writes cookies to disk about every 30 seconds. A clean stop flushes them, a hard kill (SIGKILL, OOM) loses the last ones.

## Cell states

`GET /v1/cells` reports each cell's `state`:

| State | Meaning |
| --- | --- |
| `idle` | Ready, not leased, not being deleted. An acquire can get it. In Kubernetes this also needs the pod to be `Running`, have an IP, and report `Ready`. |
| `leased` | A session holds it. `session` carries that session. A lease whose annotation cannot be parsed shows as `leased` with `session: null` until the reaper clears it. |
| `unready` | Anything else: starting, failing its readiness check, recycling after a release, or (Kubernetes) terminating. |

```mermaid
stateDiagram-v2
    [*] --> unready: pod or container starts
    unready --> idle: CDP answers 200
    idle --> leased: acquire
    idle --> unready: readiness check fails
    leased --> unready: release (Kubernetes deletes the pod, Compose restarts the browser)
    unready --> [*]: pod deleted (Kubernetes)
```

In Kubernetes a released cell's pod terminates and the operator creates a replacement, which starts again at `unready`. A persistent pool's replacement has the same name. An ephemeral pool's replacement takes the lowest free ordinal and may get a different name.
