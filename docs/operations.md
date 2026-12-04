# Operations

## Sizing

### Cells

Each cell is one Chrome with its desktop. A BrowserPool's default resources are:

| | CPU | Memory |
| --- | --- | --- |
| Requests | 500m | 2Gi |
| Limits | 2 | 4Gi |

Setting `spec.cell.resources` replaces the whole default, so set requests and limits together.

- An idle cell used 227 to 271 MiB of memory in the cell image's own tests (arm64, Docker). Real pages use far more. Size for the sites your agents visit.
- `/dev/shm` is a memory-backed `emptyDir` of `shmSize` (default 1Gi). Memory written there counts against the pod's memory.
- The browser differs by architecture. On amd64 the image installs Google Chrome (158 when this was written). On arm64 it installs Debian's Chromium (156), whose wrapper script adds its own switches: it adds `--disable-dev-shm-usage` when `/dev/shm` has less than 3.8 GB free (so with the default 1Gi, shared memory goes to `/tmp`), and it sets Debian's Google API keys and flags such as `--disable-pings` and `--enable-remote-extensions`. Test on the architecture you deploy.
- The image is about 3.5 GB unpacked on arm64 (3.7 GB on amd64) and 1.2 to 1.4 GB compressed. Every node pulls it once. With `imagePullPolicy: IfNotPresent` (the default) later cells start from the cached copy.
- With Compose, give each cell `shm_size: 1g` or more. Docker's default of 64 MB is too small for Chrome.

### Gateway and operator

| Component | Requests | Limits | Replicas |
| --- | --- | --- | --- |
| Gateway | 100m CPU, 128Mi | 1 CPU, 512Mi | 2 |
| Operator | 10m CPU, 64Mi | 500m CPU, 256Mi | 1 (leader election) |

The gateway's memory grows with open connections. Each agent connection can hold up to 64 MiB of messages while a human has the lock. Each session with an open live view has one screencast per gateway replica, which every viewer on that replica shares.

## Measured numbers

These come from the repository's end-to-end suite and the cell image's acceptance tests, run on one Apple-silicon laptop: k3d (one node) or Docker Compose under OrbStack, arm64 images, the small test pools from `test/e2e/k8s/pools.yaml`. They are what one machine showed in the final runs (two per target), not a benchmark. Ranges are the spread between runs. Kubernetes pod timestamps have 1 s resolution.

| What | Where | Value |
| --- | --- | --- |
| Cell boot, pod created to Ready | k3d | at install: 2 to 2.5 s p50, 3 s max. On recycle: 1 to 2 s p50 |
| Ephemeral recycle, session released to a new idle cell | k3d | 1.8 to 2.8 s p50 |
| Persistent recycle, session released to the same cell idle again | k3d | 3.4 s (one earlier run: 4.7 s) |
| Release to the next waiting acquire | k3d | 2.2 to 2.4 s |
| Scale-up, 1 warm cell to 3 leased cells | k3d | 4.0 to 4.4 s |
| Acquire answered (granted or refused), p50 / p95 | k3d, 2-cell pool, a burst of 16 and 4 churning clients | 25.5 to 36.7 ms / 40 to 57 ms |
| Acquire granted, p50 | k3d | 13 to 17 ms (4 samples per run) |
| Release to idle (browser restart) | Compose | 1.29 s |
| Release to the next waiting acquire | Compose | 1.30 s |
| Acquire answered, p50 / p95 | Compose, 2 cells, a burst of 24 and 8 churning clients | 1.6 to 2.0 ms / 14.8 to 15.7 ms |
| Acquire granted, p50 | Compose | 7.4 to 8.1 ms |
| Take control to agent paused, same and cross replica | both | under the 2 s resolution of the probe |
| Stack setup | both | Compose stack up in 8 s. k3d cluster, image import and pools Ready in about 85 s |
| Cold start of a cell container to CDP ready | Docker, arm64 | 0.6 s (amd64 under emulation: 3.6 to 5.4 s) |
| Browser back after a crash (`kill -9`) | Docker, arm64 | 1.2 s, without a container restart |
| Idle memory per cell | Docker, arm64 | 227 to 271 MiB |

The "granted" latencies rest on a handful of samples per run, so the "answered" numbers are the firmer ones. In a real cluster, recycle and boot times also include pulling the image the first time on each node, and for persistent pools on network storage, detaching and attaching the volume.

## Scaling model

- The gateway scales horizontally. Leases live on the cell pods, so any replica can serve any request. Each replica keeps its own watch on every cell pod in the namespace, so API server watch traffic grows with the number of replicas.
- The operator runs one active replica. It reconciles a pool when its pods change in ways that matter (lease added or removed, readiness, termination), not on lease renewals.
- A pool holds at most 1000 cells (`replicas` and `maxReplicas` are capped at 1000).
- Static mode (Compose) is one gateway with a fixed list of cells. Two gateways sharing `CELLS` break every guarantee, because each keeps leases in its own memory.

### API server writes per session

In Kubernetes every session costs one pod's life cycle:

| Step | Writes |
| --- | --- |
| Acquire | 1 pod patch (lease annotation and `leased` label). On a conflict the gateway reads the cell again and retries, up to 8 times per cell, then moves to the next idle cell. |
| While attached | 1 pod patch per renewal, about every third of the TTL (every 100 s with the default 300 s). |
| Take control, hand back | 1 pod patch each. |
| Release | 1 pod delete. |
| Recreate | 1 pod create by the operator. For persistent pools, also 1 read of the profile claim (and a create if it is missing). The scheduler and kubelet then write the binding and status updates of a new pod. |
| Pool status | 1 status patch on the BrowserPool when its counts change, and one before any batch of deletes. |

The pod churn on release is the main cost, and it is deliberate: deleting the pod is what guarantees the next session a clean browser and cuts every connection of the old one (see [architecture.md](architecture.md#release-deletes-the-pod)). A workload with many short sessions creates and deletes pods at that rate.

## Metrics

The gateway serves Prometheus metrics at `GET /metrics` on port 8080. The endpoint needs no token. No ServiceMonitor for the gateway is shipped. Scrape the gateway pods or the `chrome-cell-gateway` Service yourself.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `chrome_cell_cells` | gauge | `pool`, `state` | Cells by state (`idle`, `leased`, `unready`), as this replica sees them. |
| `chrome_cell_sessions_acquired_total` | counter | `pool`, `result` | Acquire attempts. `result` is `ok`, the error code (such as `no_capacity`), `cancelled` when the client went away while waiting, or `error` for anything unexpected. |
| `chrome_cell_sessions_released_total` | counter | `pool`, `reason` | Sessions this replica ended. `reason` is `api`, `expired` or `disconnect`. |
| `chrome_cell_acquire_seconds` | histogram | | Time from acquire request to lease or failure, waiting included. Buckets from 0.01 to 300 s. |
| `chrome_cell_cdp_connections` | gauge | | Agent CDP WebSockets open on this replica. |

The `pool` label on acquire metrics is the pool of the leased cell on success. On failure it is the requested pool if the gateway knows it, `unknown` if it does not, and empty when no pool was requested.

Every replica reports `chrome_cell_cells` for every cell, so aggregate with `max`, not `sum`. Counters are per replica: sum them.

```promql
# Idle cells per pool
max by (pool) (chrome_cell_cells{state="idle"})

# Acquires that failed, per pool and reason
sum by (pool, result) (rate(chrome_cell_sessions_acquired_total{result!="ok"}[5m]))

# 95th percentile acquire time
histogram_quantile(0.95, sum by (le) (rate(chrome_cell_acquire_seconds_bucket[5m])))

# Sessions that ended by expiry: usually agents that crashed or never released
sum by (pool) (increase(chrome_cell_sessions_released_total{reason="expired"}[1h]))

# Agent connections across the gateway
sum(chrome_cell_cdp_connections)
```

The operator exposes the standard controller-runtime metrics over HTTPS on port 8443, through the Service `chrome-cell-controller-manager-metrics-service`. Reading them needs a token for a ServiceAccount bound to the ClusterRole `chrome-cell-metrics-reader`. `operator/config/prometheus` has a ServiceMonitor for them.

The BrowserPool status is the operator's view of each pool:

```bash
kubectl -n chrome-cell get bpool -o custom-columns=NAME:.metadata.name,DESIRED:.status.desiredReplicas,READY:.status.readyReplicas,LEASED:.status.leasedReplicas,IDLE:.status.idleReplicas
```

## Logs

The gateway writes one JSON object per line to stdout, with `ts`, `level`, `logger`, `msg`, and context fields such as `session`, `cell`, `pool` and `reason`. Messages worth searching for:

| Message | Meaning |
| --- | --- |
| `gateway started` | Startup, with `mode` (`static` or `kubernetes`) and `auth`. |
| `shutting down` | SIGTERM or SIGINT arrived. Fields: `signal`, `lameDuckSeconds` (5 in Kubernetes mode, 0 in static mode). `stopped` follows when the process is done. |
| `session acquired` | A lease was written. Fields: `session`, `cell`, `pool`, `holder`, `ttlSeconds`. |
| `session released` | A lease ended. `reason` is `api`, `expired` or `disconnect`. |
| `socket attached`, `socket detached` | A CDP, live view or desktop WebSocket opened or closed. `closeCode` on detach. |
| `release failed, retrying` | A release hit an error and will retry. |
| `lease renewal failed, retrying` | A renewal hit an error. The lease may expire if this persists. |
| `claim outcome unknown, checking` | A lease write timed out or failed after sending. The gateway checks whether it landed. |

Access log lines (`msg: "request"`) carry method, path, status and duration. Query strings are never logged, so `?token=` never reaches the log. `/healthz`, `/readyz` and `/metrics` requests log at DEBUG. Set `LOG_LEVEL` to change the level.

The cell logs come from the base image's init and from its services. Lines from Chrome's supervisor start with `[svc-chrome]`, for example `ignoring CHROME_FLAGS entry <arg>` when a flag tries to set a switch the cell owns, or a `CHROME_PROFILE_DIR` or `LAUNCH_URL` value it refuses (`...; retrying in 30 s`). At start, `[init-chrome-cell-harden] removed symlink <path>` reports a symlink at one of the paths root writes, which the cell removed first. `cannot remove symlink <path>, which root would follow; refusing to start` means the cell stays down. In Kubernetes the cell container is named `chrome`:

```bash
kubectl -n chrome-cell logs agents-0 -c chrome
kubectl -n chrome-cell logs deployment/chrome-cell-controller-manager
kubectl -n chrome-cell logs deployment/chrome-cell-gateway
```

## Health endpoints

| Component | Endpoint | Meaning |
| --- | --- | --- |
| Gateway | `GET /healthz` | Always 200 `{"ok": true}` while the process runs, shutdown included. Used for liveness. |
| Gateway | `GET /readyz` | 200 once the cell list has loaded, else 503. In static mode that is after the first probe of every cell, whether or not they are up. 503 again from the moment the gateway gets SIGTERM. |
| Operator | `GET :8081/healthz`, `GET :8081/readyz` | controller-runtime health and readiness. |
| Cell | `GET :9223/json/version` | 200 when Chrome answers. Readiness, startup and liveness probes all use it. |

Cell probes in Kubernetes:

| Probe | Period | Timeout | Failures | Effect |
| --- | --- | --- | --- | --- |
| Startup | 1 s | 1 s | 180 | Up to 3 minutes to boot. |
| Readiness | 3 s | 3 s | 3 | A cell whose CDP endpoint is dead leaves the idle set after about 9 s. A browser busy for a few seconds stays Ready. |
| Liveness | 10 s | 5 s | 6 | A hung browser gets its container restarted after about a minute. |

With Compose, the gateway itself probes every cell's `/json/version` every 5 seconds.

Gateway probes in Kubernetes:

| Probe | Period | Timeout | Failures | Effect |
| --- | --- | --- | --- | --- |
| Readiness (`/readyz`) | 2 s | 1 s | 1 | A replica that got SIGTERM leaves the Service within its 5-second lame-duck period. |
| Liveness (`/healthz`) | 10 s | 3 s | 3 | A hung gateway is restarted. `/healthz` stays 200 during shutdown, so liveness never cuts it short. |

## Troubleshooting

### Acquires answer 503 `no_capacity`

No idle cell matched within `wait`.

1. `GET /v1/cells` shows each cell's state and `profile`. Check the `pool` you asked for exists and has idle cells. An unknown pool name also answers `no_capacity`. An acquire with neither `pool` nor `cell` never gets a persistent cell: if only persistent cells are idle, it waits and fails, and the error message says so.
2. `kubectl -n chrome-cell get bpool` shows desired, ready, leased and idle counts. If `LEASED` equals `DESIRED` at `maxReplicas`, the pool is full. Raise `maxReplicas` or release sessions.
3. If `DESIRED` is above `READY`, new cells are not starting. `kubectl -n chrome-cell describe bpool <pool>` shows a `Ready` condition with reason `CreateFailed`, `CellNameTaken`, `ProfileClaimTerminating` or `ProfileClaimLost` when the operator cannot create or start a cell, with the cause in its message. After the first rejected create in a pass, the operator stops creating and retries with backoff. Otherwise look for Pending pods (`kubectl -n chrome-cell get pods`), which usually means the cluster lacks CPU or memory for the cell requests.
4. Look for sessions nobody uses: `GET /v1/sessions`, sorted by `createdAt`. A session with `ttlSeconds: 0` never expires.
5. Autoscaled pools keep `minIdle` cells warm. A burst of more acquires than that waits for new cells to boot, so give `wait` a few seconds ([measured numbers](#measured-numbers)), or raise `minIdle`.

### A cell stays `unready`

- `kubectl -n chrome-cell describe pod <cell>` shows probe failures, image pulls and scheduling.
- `kubectl -n chrome-cell logs <cell> -c chrome` shows Chrome's supervisor:
  - `[svc-chrome] profile ... is unusable: <reason>; retrying in 30 s`: the profile volume is full, read-only or not writable by the browser user.
  - `[svc-chrome] no window manager on display ... after 60 s; retrying`: the desktop did not start. A pool env that sets `DISPLAY` to an empty string causes this.
- A pool with a template that never gets ready stops its proactive rollout after one cell, but cells recreated after releases still use the broken template. `kubectl describe bpool` shows `UpToDate` with reason `RolloutInProgress` and "waiting for cell ...". Roll `spec.cell` back.
- With Compose, a released cell stays `unready` until a new browser answers. If it never does, check `make logs` for that cell. The gateway retries every 5 seconds.

### The desktop answers 409 `cell_not_leased`

The desktop is served only for leased cells. Lease the cell first, for example with the dashboard's **Open** button or `POST /v1/sessions` with `"cell"`. Right after a cell becomes ready, its desktop can answer 502 for a moment, because KasmVNC starts slightly after Chrome. Reload.

### Requests answer 401

- REST and CDP need `Authorization: Bearer <token>` or `?token=<token>`. Cookies do not work for `/v1`.
- An HTTP discovery URL with `?token=` fails at the WebSocket step, because returned URLs never contain the token. Send the header instead. See [connecting.md](connecting.md#authentication).
- A desktop or DevTools page authenticates with a per-session ticket cookie. A desktop ticket stops working within about 2 seconds of its session ending, never works on another cell's desktop, and every ticket expires after 12 hours. Open the page again from the dashboard (or with `?token=`) to get a fresh one.
- A desktop or DevTools WebSocket authenticated by the ticket must come from the gateway's own origin. Behind a proxy, set `PUBLIC_URL` to the URL users open. Otherwise the gateway computes its origin from forwarded headers, and a mismatch rejects the socket with 401.
- After rotating the Secret, restart the gateway Deployment. It reads the token at startup. Rotating also invalidates every ticket, since their signing key comes from the token.

### Requests answer 403 `forbidden`

The request came from the address of a cell. The gateway refuses every request from a cell except `/healthz`, so a compromised browser cannot use the API. It judges the socket's peer address only, never forwarded headers. Cell addresses are pod IPs in Kubernetes and the resolved `CELLS` hostnames in static mode.

### The agent hangs

Almost always a human holds the lock. `GET /v1/sessions/{id}` shows `"lock": "human"` and `lockHolder`. The agent's calls complete when the lock returns to `agent`. Hand back from the dashboard, or `DELETE /v1/sessions/{id}/lock`.

If the agent's connection closed with code 1013, it sent more than 10,000 messages or 64 MiB while paused.

### A pool does not scale down

- Shrinking waits `scaleDownDelaySeconds` after the target drops. `status.scaleDown` shows when the wait started and the size it will shrink to.
- Leased cells are never removed. Find long-lived sessions with `GET /v1/sessions`.
- A persistent pool shrinks only from its highest ordinal and stops at the first leased cell, even if lower cells are idle. It shrinks further once that session ends.
- `minReplicas` and `minIdle` set a floor: the pool keeps `leased + minIdle` cells, at least `minReplicas`. Lowering `maxReplicas` applies at once, without the delay.
- A cell whose lease annotation cannot be parsed counts as leased until the gateway's reaper clears it, within about 5 seconds. If it persists, check that a gateway is running.

### Image pull errors

`kubectl describe pod` shows `ErrImagePull` or `ImagePullBackOff`.

- Check `spec.cell.image` and that the node can reach `ghcr.io`.
- For a private registry, add `spec.cell.imagePullSecrets`.
- With k3d, run `make build` before `make k3d-up`, which imports the local `:dev` images into the cluster.

### A sandboxed pool creates no cells

A pool with `spec.cell.chromeSandbox: true` runs its cells with seccomp `Unconfined`, which the `baseline` Pod Security level of namespace `chrome-cell` forbids. The API server rejects every cell pod the operator tries to create, so the pool has no cells. The pool's `Ready` condition is `False` with reason `CreateFailed` and a message that mentions PodSecurity, and a `Warning` event with the same reason is recorded on the pool.

Either turn the sandbox off, or allow privileged pods in the namespace:

```bash
kubectl label namespace chrome-cell pod-security.kubernetes.io/enforce=privileged --overwrite
```

That applies to every pod in the namespace. Read [security.md](security.md#chrome-sandbox) first. The nodes must also allow unprivileged user namespaces.

### Pages cannot reach a site, or no name resolves

In Kubernetes the cell NetworkPolicy allows DNS to `kube-dns` in `kube-system` and connections to public addresses only. Sites on private addresses (your LAN, other services in the cluster) are blocked on purpose. If no name resolves at all, your cluster DNS probably runs under another label or on a link-local address (NodeLocal DNSCache). [kubernetes.md](kubernetes.md#cell-egress) explains how to add a rule for either.

### A cell is not created because its name is taken

The pool's `Ready` condition shows reason `CellNameTaken`. Either a pod that is not one of the pool's cells has the name `<pool>-<ordinal>`, and you delete that pod. Or a pod of the pool lost one of its cell labels (`app.kubernetes.io/name`, `app.kubernetes.io/instance`, `app.kubernetes.io/managed-by`), and you restore them or delete the pod. The operator checks again every 30 seconds.

### A persistent cell stays Pending with `ProfileClaimLost`

The cell's profile claim is in phase `Lost`: its PersistentVolume is gone. The operator reports it, records a Warning event, retries every 30 seconds, and deletes nothing. Restore the volume if you can. To start over with an empty profile instead, delete the claim and the cell's pod: the operator waits for the claim to go (`ProfileClaimTerminating`), then creates a new claim and pod, and the cell's logins are gone. The operator re-checks the claims of unready persistent cells on every pass, and recreates a claim that has disappeared.

### The gateway exits at startup

It prints `chrome-cell-gateway: invalid configuration: <reason>` and exits with code 2. Common causes: `GATEWAY_TOKEN` set but empty (unset it to run without auth), `DEFAULT_TTL_SECONDS` above 315360000, an empty or duplicate entry in `CELLS`, `CONNECT_WAIT_SECONDS` above `MAX_WAIT_SECONDS`, a `PUBLIC_URL` with a query string, a set-based `CELL_SELECTOR`, or Kubernetes mode outside a pod (no `CELLS` and no `KUBERNETES_SERVICE_HOST`).

### Requests answer 503 `shutting_down`

The replica that answered is stopping, for example during a rolling update. It did nothing with the request. Retry after a second: the Service sends the retry to another replica ([connecting.md](connecting.md#gateway-restarts)). If you see it outside rollouts, check what is sending the gateway SIGTERM (`kubectl -n chrome-cell get events`). If clients keep reaching a stopping replica, check that the gateway's readiness probe still runs every 2 seconds with a failure threshold of 1, as shipped.

### Requests answer 503 `not_ready` or `store_unavailable`

`not_ready` means the gateway has not learned its cells yet. Until it has, it answers every route except `/healthz` and `/readyz` with 503 `not_ready`, the dashboard and `/metrics` included, because it cannot yet tell which addresses belong to cells. In Kubernetes this resolves within seconds of startup, once the first pod list arrives. In static mode it lasts until every hostname in `CELLS` has resolved once, so a cell container that is stopped or misnamed keeps the whole gateway not ready. Check `docker compose ps` and the gateway's logs.

`store_unavailable` means the Kubernetes API failed or kept conflicting, or that a release is taking longer than 10 seconds. In that last case a release is always still running in the background and will finish. Check the gateway's logs and the API server's health.
