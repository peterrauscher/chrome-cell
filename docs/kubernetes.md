# Kubernetes

On Kubernetes, an operator runs pools of cells from `BrowserPool` objects, and the gateway runs as a Deployment that any number of replicas can serve. Everything installs into the namespace `chrome-cell`.

## Install

From a clone of this repository:

```bash
kubectl apply -k operator/config/default
kubectl wait --for=condition=Established crd/browserpools.chrome-cell.peterrauscher.dev
kubectl -n chrome-cell rollout status deployment/chrome-cell-controller-manager
kubectl -n chrome-cell rollout status deployment/chrome-cell-gateway
```

The operator and gateway images are `ghcr.io/peterrauscher/chrome-cell-operator:latest` and `ghcr.io/peterrauscher/chrome-cell-gateway:latest`. CI publishes `:latest` (and a tag per commit SHA) for all three images on every push to `main`. A `v*` git tag publishes images with that tag and a GitHub release whose `install.yaml` pins them. No release has been tagged yet, so for now install from a clone. Once there is one:

```bash
kubectl apply -f https://github.com/peterrauscher/chrome-cell/releases/download/<tag>/install.yaml
```

The cluster needs a CNI that enforces NetworkPolicy for the cell isolation described below to take effect.

### What gets installed

`operator/config/default` renders these objects, all in namespace `chrome-cell` except the cluster-scoped ones:

| Object | Purpose |
| --- | --- |
| Namespace `chrome-cell` | Labeled `pod-security.kubernetes.io/enforce: baseline`. |
| CustomResourceDefinition `browserpools.chrome-cell.peterrauscher.dev` | The `BrowserPool` kind, short name `bpool`. |
| Deployment `chrome-cell-controller-manager` | The operator. One replica, with leader election. It watches only its own namespace. |
| Deployment `chrome-cell-gateway`, Service `chrome-cell-gateway` (port 8080) | The gateway, 2 replicas spread across nodes. |
| ServiceAccounts `chrome-cell-controller-manager`, `chrome-cell-gateway` | Identities for the two Deployments. |
| Role `chrome-cell-manager-role` and binding | Operator: pods (get, list, watch, create, delete), persistentvolumeclaims (get, create), services (get, list, watch, create, patch), browserpools and their status, events. |
| Role `chrome-cell-gateway` and binding | Gateway: pods (get, list, watch, patch, delete). |
| Roles `chrome-cell-browserpool-{admin,editor,viewer}-role` | For granting people access to BrowserPools. Not bound to anyone. |
| Role `chrome-cell-leader-election-role` and binding | Operator leader election. |
| ClusterRoles `chrome-cell-metrics-auth-role`, `chrome-cell-metrics-reader`, binding | Authentication and authorization for the operator's metrics endpoint. |
| Service `chrome-cell-controller-manager-metrics-service` | Operator metrics on 8443 (HTTPS). |
| NetworkPolicy `chrome-cell-cells` | Ingress: cells accept traffic on 9223 and 3000 only from gateway pods and from pods labeled `chrome-cell.access/cdp: "true"`. Egress: DNS to `kube-dns` in `kube-system`, and public addresses only. Private, loopback, link-local and CGNAT ranges and IPv6 ULA are blocked. See [Cell egress](#cell-egress). |
| PodDisruptionBudget `chrome-cell-leased-cells` | Refuses voluntary evictions of leased cells. See [Node drains](#node-drains). |

No Secret is installed, so the gateway runs without a token until you create one (see [Gateway token](#gateway-token)).

`operator/config/prometheus` adds a ServiceMonitor for the operator's metrics, and `operator/config/network-policy` restricts who can scrape them. Neither is part of the default install.

## Create a pool

BrowserPools must live in namespace `chrome-cell`: the operator and the gateway watch only that namespace. A pool's name must be a DNS label of at most 52 characters that starts with a letter, because it names the cells, a headless Service and the profile claims.

Every field is in the [BrowserPool reference](reference/browserpool.md). Samples are in [`operator/config/samples/`](../operator/config/samples/).

### Fixed size

```yaml
apiVersion: chrome-cell.peterrauscher.dev/v1alpha1
kind: BrowserPool
metadata:
  name: fixed
  namespace: chrome-cell
spec:
  replicas: 3
  cell:
    image: ghcr.io/peterrauscher/chrome-cell:latest
```

`spec.replicas` defaults to 1 and can be 0 to pause a pool. `kubectl -n chrome-cell scale bpool fixed --replicas=5` works, through the scale subresource.

### Autoscaled

```yaml
apiVersion: chrome-cell.peterrauscher.dev/v1alpha1
kind: BrowserPool
metadata:
  name: agents
  namespace: chrome-cell
spec:
  autoscaling:
    minReplicas: 1
    maxReplicas: 20
    minIdle: 2
    scaleDownDelaySeconds: 120
  cell:
    image: ghcr.io/peterrauscher/chrome-cell:latest
    env:
    - name: TZ
      value: UTC
```

With `autoscaling` set, `spec.replicas` is ignored and the target size is:

```text
target = clamp(leased + minIdle, minReplicas, maxReplicas)
```

Demand is the number of leased cells. `minIdle` must be at least 1, so a pool always grows as its cells are leased, up to `maxReplicas`. Requests waiting for a cell are not counted: a burst larger than `minIdle` waits for new cells to boot ([measured times](operations.md#measured-numbers)).

### Persistent profiles

```yaml
apiVersion: chrome-cell.peterrauscher.dev/v1alpha1
kind: BrowserPool
metadata:
  name: profiles
  namespace: chrome-cell
spec:
  replicas: 3
  cell:
    image: ghcr.io/peterrauscher/chrome-cell:latest
    profile:
      size: 5Gi
      # storageClassName: fast-local
```

Each cell gets a PersistentVolumeClaim `config-<pool>-<ordinal>` (here `config-profiles-0` to `config-profiles-2`), mounted at `/config`. The operator creates a claim if it is missing and never deletes one. Deleting and recreating a pool with the same name reuses its claims. If you delete a claim while its cell is down, the cell waits until the claim is gone, then gets a new, empty one. Meanwhile the pool's `Ready` condition shows reason `ProfileClaimTerminating`.

The operator labels each cell `chrome-cell.peterrauscher.dev/profile: persistent` (or `ephemeral`). An acquire that names neither a pool nor a cell never gets a persistent cell. Agents must ask for this pool (`"pool": "profiles"`) or a cell in it. The gateway checks the pod itself too: a cell that mounts a PersistentVolumeClaim, or has no `ephemeral` label, counts as persistent.

The operator re-checks the claims of persistent cells that are not ready on every pass. A missing claim is recreated. A claim in phase `Lost` (its volume is gone) is reported as `Ready` reason `ProfileClaimLost` with a Warning event, and nothing is deleted ([operations.md](operations.md#a-persistent-cell-stays-pending-with-profileclaimlost)).

`profile` is immutable: you cannot add, remove or change it on an existing pool. Create a new pool instead.

On storage that binds a volume to one node (for example local-path), a recreated cell lands on the same node. On network block storage the volume may have to detach and attach again, which adds to the time before the cell is ready.

### Watch it

```bash
kubectl -n chrome-cell get bpool
```

```text
NAME     DESIRED   READY   LEASED   IDLE   AGE
agents   3         3       1        2      5m
```

`kubectl -n chrome-cell describe bpool agents` shows the `Ready` and `UpToDate` conditions and the pool's events. When a cell cannot be created, `Ready` turns `False` with the cause (for example `CreateFailed` with the API server's message) and a `Warning` event with the same reason is recorded. The [BrowserPool reference](reference/browserpool.md#conditions) lists every reason.

## How scaling and rollouts behave

The operator creates and deletes cell pods itself. It never uses a StatefulSet or Deployment for them.

- Growing is immediate. Missing cells are created at the lowest free ordinals, planned from a fresh list of the pool's pods read from the API server, so a stale cache cannot create a cell twice. In a persistent pool, an ordinal whose old pod is still terminating waits for it, so a persistent cell always comes back under its own name and volume. An ephemeral pool does not wait: its replacement takes the next free ordinal.
- Shrinking waits until the target has stayed below the current size for `scaleDownDelaySeconds` (default 60), then shrinks to the highest target seen in that window. Lowering `maxReplicas` takes effect at once.
- An ephemeral pool removes any unleased cell: unready cells before idle ones, cells on an outdated template before current ones, and higher ordinals first.
- A persistent pool keeps its cells at ordinals `0..N-1`, because a cell's ordinal is its profile's identity. When it shrinks, it removes cells from the highest ordinal down, whatever their readiness or template, and stops at the first leased one without ever removing a lower cell instead. The pool stays larger until that session ends, because the release deletes the pod and the operator does not recreate an ordinal above the desired size.
- Leased cells are never removed. If only leased cells are above the target, the pool stays larger until their sessions end.
- Every delete is conditional on the pod's `uid` and `resourceVersion` as the operator saw them, with no lease. If a gateway leases the cell in between, the lease write changes the `resourceVersion`, the delete fails, and the cell survives. The operator then plans again.
- Pods that reach phase `Failed` or `Succeeded` are deleted and recreated, unless leased. The gateway releases a leased one.

A change to `spec.cell` changes the pool's template hash. The operator then replaces outdated cells one at a time:

- It replaces unready outdated cells first, then idle ones from the highest ordinal down.
- It starts the next replacement only when no cell is missing or terminating and every cell on the new template is Ready. A template that never becomes ready stops the proactive replacement after one cell.
- A leased outdated cell is left alone. When its session ends, the release deletes the pod and the operator recreates it on the new template.

`UpToDate` is `False` with reason `RolloutInProgress` while replacing, and `OutdatedCellsLeased` when only leased cells remain outdated.

The one-at-a-time rule applies only to proactive replacement. Cells recreated after a release, or added by a scale-up, always use the current template. A broken template therefore still spreads through a busy pool as sessions end. The `Ready` and `UpToDate` conditions show it. Roll the spec back to fix it.

When a session ends, the gateway deletes the cell's pod and the operator creates a replacement. No event is recorded for this, since it happens on every release.

A cell image tag that does not change (such as `:latest`) does not trigger a rollout, and with `imagePullPolicy: IfNotPresent` a node keeps its cached copy. Pin a tag or digest in `spec.cell.image` and change it to roll out a new image.

## Node drains

The gateway labels a pod `chrome-cell.peterrauscher.dev/leased: "true"` in the same write that leases it. The PodDisruptionBudget `chrome-cell-leased-cells` selects those pods with `minAvailable: 1000000`, a number no pool reaches, so the eviction API refuses to evict any Ready leased cell. (`maxUnavailable: 0` would not work here: Kubernetes would read the expected pod count from the BrowserPool's `spec.replicas`, which an autoscaled pool ignores.) So:

- `kubectl drain` evicts idle cells at once. The operator recreates them on other nodes.
- It keeps retrying leased cells until their sessions end. A released cell's replacement is scheduled on another node, because the drained node is cordoned. Use `--timeout` if you cannot wait.
- A leased cell that is not Ready can still be evicted (`unhealthyPodEvictionPolicy: AlwaysAllow`), so a dead browser cannot hold up a drain.
- An eviction of an idle cell that the API server has already admitted can race a lease written in the same instant. The window is the eviction handler's own time between reading the pod and deleting it. If it hits, that session loses its cell.
- A session with `ttlSeconds: 0` that nobody releases blocks a drain of its node indefinitely.
- A persistent cell on node-local storage (such as local-path) cannot move. Its replacement stays Pending until the node is uncordoned.

The PDB guards against evictions only. Deleting a pod, a pool or the namespace directly, or a node failing, ends the sessions on it.

In a persistent pool, a pod stuck terminating on an unreachable node keeps its ordinal, and the pool stays one cell short until that pod is force-deleted. (Its volume could not move anyway.) An ephemeral pool creates a replacement under another ordinal.

## When a leased cell can still go away

The operator never deletes or replaces a leased cell, and the gateway does so only to end the lease. A leased cell can still be lost in these cases:

- The liveness probe restarts the container of a browser that stopped answering for about a minute. The pod and the lease remain, but the browser starts over.
- Deleting the BrowserPool garbage-collects all its cells, leased ones included.
- A leased cell that is not Ready can be evicted. So can an idle cell whose eviction the API server admitted in the same instant that a gateway leased it (see [Node drains](#node-drains)).
- Involuntary disruptions: a node failure, the kernel's OOM killer, a pod evicted by the kubelet under node pressure. The gateway's reaper releases a lease on a pod that stopped for good.

Profile claims survive all of these.

## Gateway replicas and rollouts

Leases live on the cell pods, so any gateway replica can serve any session, and the gateway Deployment can be scaled or rolled freely. What a gateway restart does to connections:

- On SIGTERM the replica first spends 5 seconds as a lame duck: it serves everything normally, but `/readyz` answers 503. Its readiness probe runs every 2 seconds and fails on the first 503, so the Service stops sending it new connections within that window.
- Then it answers every request except `/healthz` with 503 `shutting_down` (`Retry-After: 1`, `Connection: close`), fails acquires still waiting for a cell the same way, and closes every open WebSocket, including one caught mid-upgrade, with code 1001. Clients retry and reach another replica ([connecting.md](connecting.md#gateway-restarts)).
- The process exits within 24 seconds of the signal, inside the Deployment's 30-second `terminationGracePeriodSeconds`. `/healthz` stays 200 until the end, so the liveness probe never cuts the shutdown short.
- Sessions from `/v1/connect` on that replica are released, because their lifetime is the socket.
- Sessions from `POST /v1/sessions` stay leased. Clients reconnect to `cdpUrl` and reach another replica.

## Exposing the gateway

The Service `chrome-cell-gateway` is ClusterIP on port 8080. Pick one way to reach it from outside the cluster.

### Port-forward

```bash
kubectl -n chrome-cell port-forward svc/chrome-cell-gateway 8080:8080
```

### NodePort (the homelab overlay)

[`k8s/homelab/`](../k8s/homelab/) is an example overlay for a home cluster: the platform, a persistent pool of five cells named `chrome-cell-0` to `chrome-cell-4`, and a NodePort Service on port 30080. It requires a token:

```bash
t=$(openssl rand -base64 32) && test -n "$t" && \
  printf %s "$t" > k8s/homelab/gateway-token && test -s k8s/homelab/gateway-token
kubectl apply -k k8s/homelab
kubectl apply -k k8s/homelab   # a second time, see below
```

The token file is git-ignored, and the build fails while it is missing. On a fresh cluster the first apply creates everything except the BrowserPool, because kubectl looks up the BrowserPool kind before its new CRD is served ("no matches for kind BrowserPool"). The second apply creates the pool. The gateway is then at `http://<node-ip>:30080`.

The overlay also carries an optional patch, [`cells-lan-egress.yaml`](../k8s/homelab/cells-lan-egress.yaml), that lets cells reach sites on your LAN. Edit its CIDR, then uncomment it in `kustomization.yaml`. See [Cell egress](#cell-egress).

### Ingress or a load balancer

The gateway speaks plain HTTP and WebSocket on 8080. In front of it:

- Terminate TLS at the proxy.
- Pass WebSocket upgrades through on every path. Agents, the dashboard's live view and the desktop all use them.
- Keep the idle timeout above 30 seconds. The gateway pings every WebSocket every 30 seconds, so longer timeouts are never reached on a healthy connection.
- Set `PUBLIC_URL` on the gateway to the URL clients use, for example `https://browsers.example.com`. The gateway uses it to build `cdpUrl`, `liveUrl` and `desktopUrl`, to scope the desktop cookie, and to check the `Origin` of cookie-authenticated requests. Without it the gateway derives its URL from `X-Forwarded-Proto` and `X-Forwarded-Host` (first value of each), then from `Host`. A path prefix is allowed (`https://example.com/browsers`), if the proxy strips it before forwarding.
- Do not enable request body compression toward the gateway. The JSON API rejects compressed bodies with 400.

`PUBLIC_URL` goes on the gateway Deployment, for example with a kustomize patch:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: chrome-cell-gateway
  namespace: chrome-cell
spec:
  template:
    spec:
      containers:
      - name: gateway
        env:
        - name: PUBLIC_URL
          value: https://browsers.example.com
```

## Gateway token

The gateway reads its token from the Secret `chrome-cell-gateway`, key `token`. The Secret is optional in the default install: without it the gateway accepts every request. A Secret whose `token` is empty stops the gateway at startup instead of turning auth off. Create the Secret and restart the gateway:

```bash
kubectl -n chrome-cell create secret generic chrome-cell-gateway \
  --from-literal=token="$(openssl rand -base64 32 | tr -d '\n')"
kubectl -n chrome-cell rollout restart deployment/chrome-cell-gateway
```

Rotating works the same way: update the Secret, restart the Deployment. The gateway reads the token only at startup. To make a missing Secret stop the gateway from starting, patch the env entry to `optional: false`, as [`k8s/homelab/gateway-token-required.yaml`](../k8s/homelab/gateway-token-required.yaml) does.

## Reaching cells directly

The NetworkPolicy lets pods labeled `chrome-cell.access/cdp: "true"` in namespace `chrome-cell` reach the cells' CDP (9223) and desktop (3000) ports. Such pods bypass the gateway: no leases, no locks, no token. Use this only for tools that manage cells themselves.

## Cell egress

Cells load pages from anywhere, so the shipped NetworkPolicy keeps them away from your cluster and network. A cell may resolve names through `kube-dns` in `kube-system` and connect to any public address. It cannot reach private ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16), CGNAT (100.64.0.0/10), loopback, link-local (including cloud metadata at 169.254.169.254) or IPv6 ULA and link-local. In a cluster whose networks use those ranges, that rules out the gateway, the Kubernetes API, other pods and services, and your LAN.

The gateway also refuses every request whose source address is any of a cell pod's addresses, with 403 `forbidden` (only `/healthz` stays open). That holds even if you open egress to the gateway.

The exceptions assume your cluster's networks are private. If your pod or Service CIDRs, node addresses or internal endpoints lie outside those ranges (public IPv4, global IPv6), add them to the policy's `except` lists. [`k8s/homelab/cells-cluster-cidrs.yaml`](../k8s/homelab/cells-cluster-cidrs.yaml) is an example patch, commented out in the homelab overlay. Standard NetworkPolicy also does not restrict traffic from a pod to its own node.

- If your cluster DNS is not labeled `k8s-app: kube-dns` in `kube-system`, or you run NodeLocal DNSCache on a link-local address, add an egress rule for it. Without one, cells cannot resolve names.
- To let cells browse sites on your LAN, add an egress rule for that range in an overlay, as narrow as you can. It also exposes the nodes on that range to every page a cell loads, including any NodePort, and lets pages served from that range reach the cell's own file-manager socket ([security.md](security.md#known-gaps)). [`k8s/homelab/cells-lan-egress.yaml`](../k8s/homelab/cells-lan-egress.yaml) is an example JSON patch.

## Upgrading

Pull the new revision and apply again:

```bash
git pull
kubectl apply -k operator/config/default
```

This updates the CRD, the operator and the gateway in place. Gateway pods restart with the effects listed in [Gateway replicas and rollouts](#gateway-replicas-and-rollouts). Cells change only if the rendered cell template changes, and then roll as described above. Change `spec.cell.image` in each pool to move cells to a new cell image.

The API version is `v1alpha1`. Read the release notes before upgrading across a change to the CRD.

## Uninstalling

Deleting a BrowserPool deletes its cell pods through their owner reference, including leased ones, and ends their sessions. Its profile claims stay.

```bash
kubectl -n chrome-cell delete bpool agents
```

Removing the whole platform deletes the namespace, and with it every profile claim in it:

```bash
kubectl delete -k operator/config/default
```

What happens to the data on those volumes then depends on each PersistentVolume's reclaim policy. To keep the profiles, leave the namespace in place: delete the pools (`kubectl -n chrome-cell delete bpool --all`) and the two Deployments instead.

## Local cluster with k3d

`make k3d-up` creates a one-node k3d cluster named `chrome-cell-local` from your local `:dev` images. It needs Docker, [k3d](https://k3d.io) and `kubectl`.

```bash
make build     # cell, gateway and operator images, tagged :dev
make k3d-up
export KUBECONFIG=.cache/k3d/chrome-cell-local.kubeconfig
kubectl -n chrome-cell get bpool,pods
```

- The gateway answers on <http://127.0.0.1:8081> without a token. `K3D_GATEWAY_PORT` picks another port. The port is published on IPv4 loopback only, so use `127.0.0.1`: `localhost` may resolve to `::1`.
- The pool `local` ([`hack/k3d/pool.yaml`](../hack/k3d/pool.yaml)) is ephemeral and autoscaled from 1 to 4 cells with one idle cell, with small resource requests.
- The kubeconfig is written to `.cache/k3d/chrome-cell-local.kubeconfig`. Your `~/.kube/config` and current context are not touched.
- Run `make build && make k3d-up` again after a change. The operator and gateway restart on the new images. Cells already running keep the old image until they are recycled.
- `make k3d-down` deletes the cluster.

## Migrating from the static manifests

Before the operator, this repository installed a StatefulSet of five cells from `k8s/base` with a viewport gateway on NodePort 30080. `k8s/homelab` replaces that install. Retire the old objects first: the old NetworkPolicy would otherwise keep the desktops open to every pod, and the old NodePort Service holds port 30080.

```bash
kubectl -n chrome-cell delete statefulset chrome-cell
kubectl -n chrome-cell delete deployment viewport-gateway
kubectl -n chrome-cell delete service viewport-gateway viewport-gateway-ui \
  chrome-cell chrome-cell-cdp \
  chrome-cell-0-ui chrome-cell-1-ui chrome-cell-2-ui chrome-cell-3-ui chrome-cell-4-ui
kubectl -n chrome-cell delete networkpolicy chrome-cell
kubectl -n chrome-cell delete configmap chrome-cell
kubectl -n chrome-cell delete secret chrome-cell-ui
```

Then create the token file and apply `k8s/homelab` twice, as in [NodePort](#nodeport-the-homelab-overlay). The profile volumes `config-chrome-cell-0` to `config-chrome-cell-4` stay. The new pool is named `chrome-cell`, so its cells mount the same claims and keep their logins.

These commands are also at the top of [`k8s/homelab/kustomization.yaml`](../k8s/homelab/kustomization.yaml).
