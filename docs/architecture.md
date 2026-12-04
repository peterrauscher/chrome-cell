# Architecture

This page is for contributors and for anyone who wants to know why chrome-cell is built the way it is. Most of it is about one rule:

> A leased cell is never deleted, replaced, reset, or handed to a second session by anything except the release of that lease.

Every mechanism below exists to keep that rule true when several gateway replicas, the operator, the kubelet and the network all act at once.

## Components

```mermaid
flowchart TB
    subgraph clients["Clients"]
        agent["Agents (CDP)"]
        human["Dashboard (cast, desktop)"]
    end
    subgraph gateway["Gateway replica (any number)"]
        api["REST API"]
        proxy["CDP proxy with pause buffer"]
        cast["Screencast hub"]
        desk["Desktop reverse proxy"]
        store["Cell store: watch cache + direct reads"]
        reaper["Reaper and renewers"]
    end
    kube[("Kubernetes API")]
    operator["Operator"]
    cells["Cell pods"]
    agent --> proxy
    human --> cast
    human --> desk
    human --> api
    agent --> api
    api --> store
    reaper --> store
    store -- "list/watch, get, patch, delete" --> kube
    operator -- "list/watch, create, conditional delete" --> kube
    proxy --> cells
    cast --> cells
    desk --> cells
```

- The cell image ([`cell/`](../cell/)) is Chrome plus a KasmVNC desktop under s6 supervision. It knows nothing about leases.
- The gateway ([`gateway/chrome_cell_gateway/`](../gateway/chrome_cell_gateway/)) is a Python aiohttp service. It owns leases, proxies every connection to cells, and serves the dashboard.
- The operator ([`operator/`](../operator/)) is a kubebuilder controller in Go. It owns the number and shape of cell pods. Its internals are described in [`operator/README.md`](../operator/README.md).

The gateway and the operator never talk to each other. They coordinate only through the cell pods in the Kubernetes API.

## The lease is a pod annotation

A session is the annotation `chrome-cell.peterrauscher.dev/lease` on the cell's pod (format in [configuration.md](reference/configuration.md#kubernetes-labels-and-annotations)). There is no database and no gateway-side state that matters.

- Any replica can answer for any session. A session id is `<cell>.<nonce>`, so a replica that has not seen the session yet resolves it with one `GET` of the pod named in the id.
- Losing a replica loses nothing. Its sockets drop and clients reconnect elsewhere.
- The annotation dies with the pod. A lease cannot outlive the browser it refers to.

The operator reads only whether the annotation is present. It never parses it. An expired lease still counts as leased until a gateway's reaper removes it, so the operator never acts on a guess about expiry.

## Compare-and-swap on resourceVersion

Every write the gateway makes to a lease is a JSON merge patch that carries the `metadata.resourceVersion` it read. If anything changed the pod since (another replica's lease, a status update from the kubelet), the API server answers 409. The gateway then reads the pod again and decides again.

Acquire picks the lowest idle cell and writes a new lease on it. On a conflict it re-reads that cell and checks every condition of the request again (still idle, still in the requested pool) before retrying, then moves on to the next candidate. Two replicas can try for the same cell, but only one write can win.

The lease and the label `chrome-cell.peterrauscher.dev/leased: "true"` go in the same patch. The PodDisruptionBudget selects on that label. Writing them separately would leave a window where a leased cell could be evicted.

The nonce is generated before the write. If the write times out or the caller goes away mid-request, the outcome is unknown: the API server may or may not have committed it. The gateway reads the pod and settles it with the nonce. If the lease is there, the session is returned, or released if the caller is gone. It checks again after 2, 10 and 30 seconds in case the write lands late. A claim is never left behind with no owner.

## Release deletes the pod

In Kubernetes, ending a session always deletes the cell's pod, with `uid` and `resourceVersion` preconditions from a read that showed exactly that lease.

1. Read the pod. If it no longer holds this lease, someone else ended it. Stop.
2. Close this replica's sockets for the session and wait until they are closed. Each close is bounded: a peer that does not complete it within about 2 seconds has its connection cut, so a client that stopped reading cannot hold up a release.
3. Delete the pod with the preconditions from step 1. On 409, go back to step 1. On a transient error, back off and retry from step 1 until it lands or the lease is gone.

The lease annotation stays on the terminating pod. A pod with a `deletionTimestamp` counts as gone for every purpose: not leased, not idle, not counted. Clearing the annotation first would let another replica lease the cell in the moment before the delete.

Deleting the pod is the data-plane fence. Every socket that any replica holds to that browser dies with the pod, so no command from the old session can reach the next one, even from a replica that has not yet noticed the release. The next session on that cell gets a new container from the same template. A persistent profile survives because it lives on a PersistentVolumeClaim that the new pod mounts again, not because the pod survives.

The cost is a pod restart per session (see [operations.md](operations.md#api-server-writes-per-session)). In exchange, the next session's browser starts in a new container, and there is no cleanup step that could fail.

## Authoritative read on attach

The gateway's cache of cell pods comes from a watch, and a watch can lag. Before any socket attaches to a cell (agent CDP, DevTools, live view, desktop), the gateway reads the pod directly from the API server and checks that the session still holds this exact pod `uid`. Only then does it connect upstream.

Sockets are registered under the cell's owner, the pair (pod uid, session id). When any replica observes the owner change, for whatever reason, it closes every socket it holds under the old owner. Watch events are ordered by `resourceVersion` per cell name across pod incarnations, so a late event about an old pod cannot evict the session of the new one.

## Cells are untrusted

Chrome runs without its own sandbox by default, so the gateway assumes any cell may be under a web page's control. Four rules follow:

- A request whose socket peer is any of a cell's addresses gets 403, on every route except `/healthz`. The gateway knows cell addresses from the pods (every pod IP) or by resolving `CELLS` (static mode), and never trusts forwarded headers for this. Until it knows them all, it serves nothing but `/healthz` and `/readyz` (503 `not_ready` elsewhere).
- Pages a cell serves (the KasmVNC desktop, Chrome's DevTools frontend) are proxied on the gateway's origin, so they must never see the gateway token. The dashboard opens them in `noopener` tabs instead of iframes, and the browser authenticates there with a ticket: an HMAC-signed cookie bound to one session and one zone, valid for 12 hours, that the gateway checks against the session that holds the cell, confirmed with the source of truth at most every 2 seconds. Every replica derives the signing key from the token, so tickets need no shared state.
- No `Cookie` header reaches a cell. `Set-Cookie` and `Service-Worker-Allowed` from a cell are dropped, and service-worker script requests are refused, so a cell cannot plant cookies or install a service worker on the gateway's origin. Tickets are scoped by path, so the origin is still shared ([known gap](security.md#known-gaps)).
- Persistent cells are treated as someone's data: an acquire that names neither a pool nor a cell only considers cells that are labeled `profile: ephemeral` and mount no PersistentVolumeClaim.

## Direct pod management and conditional deletes

The operator creates and deletes cell pods itself. Every delete it issues (scale-down, rollout, cleanup of finished pods) carries the `uid` and `resourceVersion` of a pod it observed with no lease. A gateway that leases the cell in the meantime changes the `resourceVersion`, the delete fails with 409, and the operator requeues and plans again. That conditional delete is the operator's whole compare-and-swap. No other controller acts on its decisions later.

Planning is a pure function, `planPool`, of the pool, its pods, the current template hash and the time. It decides the desired size, the ordinals to create and the conditional deletes. The controller only executes the plan. Tests cover the plan directly. When a plan contains creates, the controller lists the pool's pods again straight from the API server and plans from that list, so a stale cache cannot create a cell twice. The create loop stops at the first create the API server rejects.

The plan also depends on the pool's own status: the desired size and the scale-down window live there, so they survive an operator restart. Before it issues any delete, the controller writes the pool's status with an optimistic lock, even if nothing changed. A plan made from a stale cached copy of the pool, or by a second operator that still believes it leads, then fails that write, and its deletes are skipped.

New cells take the lowest free ordinals. In a persistent pool, an ordinal whose old pod is still terminating stays reserved until the pod is gone, so a released persistent cell comes back under its own name and its own volume, never under a new ordinal with a new empty profile. An ephemeral cell has nothing to re-attach, so its replacement takes the next free ordinal without waiting, which also keeps a pod stuck terminating on a dead node from holding the pool one cell short.

Shrinking differs by profile. An ephemeral pool removes any unleased cell, unready and outdated ones first. A persistent pool keeps its cells at ordinals `0..N-1`, because a cell's ordinal is its profile's identity. It removes cells from the highest ordinal down and stops at the first leased one, so it can stay larger than its target until that session ends.

## The template hash and rollouts

The operator renders the cell pod spec from `spec.cell` and hashes the rendered JSON (SHA-256, first 16 hex characters). The hash goes on each pod as the label `chrome-cell.peterrauscher.dev/template-hash`. It hashes what the operator renders, never a live pod, so defaults the API server fills in cannot make a cell look outdated.

A pod with a different hash is outdated. The operator replaces unleased outdated cells one at a time and starts the next only when nothing is missing or terminating and every cell on the new template is Ready. A broken template therefore stops the proactive replacement after one cell. That rule does not cover cells recreated after a release or added by a scale-up, which always use the current template, so a broken template still spreads through a busy pool as sessions end. Leased outdated cells are left alone. Their release deletes them, and the operator recreates them on the new template.

## Static mode

With Compose there is no Kubernetes API. The gateway runs in static mode (`CELLS` set):

- Leases live in the gateway's memory. The store is the authority, so it needs no compare-and-swap with anyone else.
- A release fences in one step: clear the lease and mark the cell unready. Then the gateway closes every socket of that session (CDP, live view, desktop), sends `Browser.close` to Chrome, and waits until a browser process that started after the fence answers `/json/version`. Only then is the cell idle again. If the old browser keeps answering, the close is resent. If no browser comes back within 30 seconds, the regular 5-second probe keeps trying, and the cell is never offered before then.
- On startup the gateway recycles every cell the same way, because it cannot know what an earlier gateway left in the browsers.

Static mode needs exactly one gateway. Two gateways sharing `CELLS` each think they own every cell.

## Alternatives we rejected

These designs were built and reviewed before the current one. Both failed review because they left windows in which a live session could be killed or could see another session's state. They are recorded here so they are not reintroduced.

### StatefulSet with a drain annotation

The first operator ran each pool as a StatefulSet. To shrink, it marked trailing pods with a `draining` annotation (so the gateway would not lease them), then lowered the StatefulSet's replica count. Releasing an ephemeral cell deleted its pod and the StatefulSet recreated it. A persistent pool could instead keep the pod and soft-reset it.

The review found that the drain annotation protected only the pod it was written on:

- The StatefulSet controller acted on the operator's decision later, on its own schedule. A resize computed from a stale cache could shrink the set past a cell that had been leased since, and the StatefulSet controller would delete it.
- After an ephemeral release, the StatefulSet could recreate the ordinal under the old replica count. The replacement had no drain annotation, so a gateway could lease it before the shrink removed it.
- Restoring demand cleared drains. During a leader handover, one reconcile could authorize a shrink while another cleared the drain, and a gateway could lease the pod before the resize landed.
- The StatefulSet controller's own pod deletes carry no `resourceVersion` precondition, so no annotation could make them conditional.
- A StatefulSet can only remove its highest ordinals, so an idle cell in the middle of an ephemeral pool could never be removed while a higher one was leased. (Persistent pools now shrink from the top on purpose, to keep ordinals tied to their profiles.)

Managing pods directly removes the second controller. The operator's decision and its delete are the same API call, conditional on the state it decided from.

### Retain and soft reset

The first gateway could end a session without deleting the pod: it closed the browser's tabs over CDP, cleared state and offered the same browser to the next session. The review found:

- A delayed release on one replica could reset the browser after another replica had already handed the cell to a new session. The compare-and-swap protected the annotation, not the tabs.
- Sockets of the old session on another replica stayed usable until that replica's watch caught up, so the old agent could keep driving the browser the new session had been given.
- A reset that failed half way still made the cell available, with the previous session's pages open.

Deleting the pod fixes all three at once. The pod's death cuts every connection, a new browser has nothing from the old one, and there is no partial reset to get wrong. Static mode, which has no pod to delete, restarts the browser process and fences the cell inside the single gateway that owns it.

## How this was reviewed

The design and code went through independent model reviews by a second model family: three full rounds, plus one interim round. The reviews removed the two designs above. Later rounds hardened what replaced them, for example proving a cell's profile from its pod, failing closed until the gateway knows every cell address, keeping root at cell start away from files the browser user can write, and keeping persistent ordinals contiguous. Some gaps were left open on purpose, each with a stated limit or workaround. [security.md](security.md#known-gaps) lists them.
