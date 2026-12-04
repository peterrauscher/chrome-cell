# chrome-cell-operator

Kubernetes operator for chrome-cell. A `BrowserPool` (group `chrome-cell.peterrauscher.dev`,
version `v1alpha1`, short name `bpool`) runs a pool of browser cells: one Pod per cell, created
and deleted by the operator itself, behind a headless Service. The operator sizes the pool (fixed,
or from the number of leased cells), recreates cells the gateway deletes when a session ends, and
rolls out template changes one cell at a time.

The operator never deletes or replaces a leased cell. A leased cell can still go away in four
deliberate cases:

- a liveness-probe restart of a hung browser's container;
- deleting the BrowserPool: owner references garbage-collect all of its cells, leased ones
  included (the profile claims stay);
- an eviction of a leased cell that is not Ready (the PodDisruptionBudget lets unhealthy pods go,
  so a drain cannot hang on a dead browser);
- involuntary disruptions such as a node failure.

Known gap: the PodDisruptionBudget covers cells that are leased when an eviction is checked. An
eviction of an idle cell that the API server has already admitted can race a lease written in the
same instant and delete the newly leased cell; the window is the eviction handler's own time
between reading the pod and deleting it. Closing it would take an admission webhook.

`kubectl delete -k config/default` (or `make undeploy`) deletes namespace `chrome-cell`, and with
it every profile claim.

The gateway leases a cell by annotating its pod; the operator only checks whether that annotation
is present. The label and annotation keys both sides use live in `api/v1alpha1/cell_contract.go`.

`config/` holds everything installable: `kubectl apply -k config/default` installs the CRD, the
operator, the gateway, and the cells' NetworkPolicy and PodDisruptionBudget into namespace
`chrome-cell`. Create a pool from `config/samples/` afterwards.

- The NetworkPolicy admits ingress to 9223 and 3000 from the gateway and from pods labeled
  `chrome-cell.access/cdp: "true"`. Egress is DNS to kube-dns plus public addresses only: pages
  cannot reach the gateway, the Kubernetes API, cloud metadata or anything else on private,
  loopback, link-local, CGNAT or ULA ranges. Those exceptions are address ranges, not your
  cluster: if its pod or Service CIDRs lie outside them (public IPv4, global IPv6), add them to the
  except lists (`k8s/homelab/cells-cluster-cidrs.yaml`). Standard NetworkPolicy does not restrict
  traffic to the pod's own node. Open a LAN range in an overlay
  (`k8s/homelab/cells-lan-egress.yaml` shows how).
- The PodDisruptionBudget refuses evictions of Ready cells labeled `leased=true`. It uses an
  integer `minAvailable` no pool can reach rather than `maxUnavailable: 0`: with `maxUnavailable`
  the disruption controller counts expected pods through the BrowserPool scale subresource
  (`spec.replicas`), which autoscaled pools ignore.

## Make targets

| target | does |
| --- | --- |
| `make manifests generate` | regenerate the CRD, RBAC Role and deepcopy code from the markers in `api/` and `internal/controller/` |
| `make test` | regenerate, `go fmt`, `go vet`, then unit and envtest tests (downloads envtest binaries into `bin/`) |
| `make lint` / `make lint-fix` | golangci-lint, built with the `logcheck` plugin from `.custom-gcl.yml`. With a Go 1.27 host toolchain run `GOTOOLCHAIN=go1.26.0 bin/golangci-lint run`: golangci-lint v2.13 cannot read Go 1.27 export data |
| `make build` / `make run` | build `bin/manager` / run against the current kubeconfig (set `WATCH_NAMESPACE`) |
| `make docker-build IMG=…` | build the image (default `ghcr.io/peterrauscher/chrome-cell-operator:dev`) |
| `make docker-buildx IMG=…` | build and push linux/amd64 + linux/arm64, cross-compiled |
| `make install` / `make uninstall` | apply / delete the CRD only |
| `make deploy IMG=…` / `make undeploy` | apply / delete `config/default` with that operator image |
| `make build-installer IMG=…` | render `config/default` into `dist/install.yaml` |

`make deploy` and `make build-installer` rewrite the image in `config/manager/kustomization.yaml`.

## How a reconcile works

`internal/controller/` splits deciding from doing:

- `cells.go` reads pods through the cell contract: ordinal, leased, ready, idle, terminating,
  finished.
- `plan.go` (`planPool`) is a pure function of the pool, its pods, the current template hash and
  the time. It returns the desired size, the ordinals to create, the conditional deletes, the
  pending scale-down and the rollout state.
- `children.go` renders the headless Service (server-side apply, field owner
  `chrome-cell-operator`), the cell pod template and its hash, and per-cell profile claims.
  `cell_security.go` holds the cell's security posture (Pod Security "baseline": seccomp
  RuntimeDefault, no privilege escalation, a minimal capability set, `fsGroupChangePolicy:
  OnRootMismatch`) and what `spec.cell.chromeSandbox: true` changes (Chrome's sandbox on, seccomp
  Unconfined).
- `status.go` derives status and conditions from the same observations and plan.
- `browserpool_controller.go` is the thin shell: list cells, plan, apply the Service, create
  cells, patch status, issue the deletes, emit events.

Every delete carries the observed pod's `uid` and `resourceVersion` and targets a pod observed
without a lease. The gateway's lease patch changes the resourceVersion, so a lease written in the
meantime makes the delete fail and the cell survives. That conditional delete is the operator's
whole compare-and-swap; no other controller acts on its behalf.

Order within a pass: creates, then the status patch under an optimistic lock, then the deletes.
Creates are planned from an authoritative list of the pool's pods (one uncached list, only when
the cached view asks for a create), so a cell created moments ago and not yet in the cache is
counted and its ordinal taken. When deletes follow, the status patch is sent even if status did
not change, so a plan made from a stale cached pool (an old desired size or scale-down window) or
by a second leader conflicts there and its deletes are skipped. A write that loses a race (a
conflicting delete or status patch, a create of a name that turns out to be this pool's cell)
re-plans after a second.

A cell that cannot be created does not stop the pass; the deletes and the status patch still go
through. The first rejected create ends the creates of that pass.

| cause | `Ready` reason | handling |
| --- | --- | --- |
| API server rejects the pod or claim (Pod Security, quota, ...) | `CreateFailed` | Warning event, error returned for backoff |
| a pod the pool does not own holds the cell's name, or the pool's own pod lost its cell labels | `CellNameTaken` | Warning event, retry in 30 s |
| the cell's profile claim is being deleted | `ProfileClaimTerminating` | Warning event, retry in 30 s; then a new, empty claim |
| the cell's profile claim is `Lost` | `ProfileClaimLost` | Warning event, retry in 30 s; nothing is deleted |

The Warning event is emitted once per distinct message. On every pass a persistent pool also
re-checks the claim of each unleased cell that is not Ready: a missing claim is recreated (a cell
Pending on it then starts), a `Lost` or terminating one is reported as above.

Sizing:

- Target: `spec.replicas`, or `clamp(leased + minIdle, minReplicas, maxReplicas)` with
  `spec.autoscaling`.
- Desired size (`status.desiredReplicas`): growth is immediate. An autoscaled pool shrinks only
  after the target stayed below the desired size for `scaleDownDelaySeconds`, then to the highest
  target seen in that window; a lowered `maxReplicas` applies at once. The window lives in
  `status.scaleDown`, so it survives restarts.
- Below the desired size: create pods at the lowest ordinals that are not live. In a persistent
  pool an ordinal whose old pod is still terminating waits for it, so the cell gets its own
  profile claim back. An ephemeral pool takes the next free ordinal instead.
- Above it, ephemeral pools: delete unleased cells, unready ones first, then idle ones; within
  each, outdated cells first, then the highest ordinal. With only leased cells left, the pool
  stays larger until sessions end.
- Above it, persistent pools: a cell's ordinal is its profile's identity, so the pool keeps
  ordinals `0..N-1`. It removes cells from the highest ordinal down, whatever their readiness or
  template, and stops at the first leased one; it never removes a lower cell to get around it.
  A shrinking persistent pool may therefore stay larger until its top cells are released: the
  release deletes the pod, and the ordinal is not recreated above the desired size.
- Pods in a terminal phase (`Failed`, `Succeeded`, for example after an eviction) are deleted if
  unleased and recreated.

Persistent pools create PVC `config-<cell>` before the cell, if it does not exist. The claim has no
owner and the operator never deletes it, so profiles outlive cells and pools.

Every cell carries `chrome-cell.peterrauscher.dev/profile: persistent` or `ephemeral`; the gateway
never gives a persistent cell to a request that names neither a pool nor a cell, and treats a cell
without the label as ephemeral. The label is pod metadata, outside the template hash, so adding it
rolled no cell: a persistent pool created before it existed needs its idle cells deleted once.

Rollouts: each cell carries `chrome-cell.peterrauscher.dev/template-hash`, a hash of the rendered
pod template. A cell with another hash is outdated. The operator proactively deletes one unleased
outdated cell (unready ones first, then the highest ordinal) and starts the next only when no cell
is missing, being created or deleted, or terminating, and every cell on the current template is
Ready. That gate stops *proactive* replacement after one cell when a template is broken. It does
not stop the broken template from spreading: cells recreated after a session ends and cells added
by a scale-up always use the current template, so a busy pool degrades as sessions end. `Ready` and
`UpToDate` show it; the fix is to roll the spec back. Leased outdated cells are replaced when their
session ends.

Cell changes that matter to the plan (lease presence, readiness, idleness, deletion, terminal
phase) reconcile the pool at once; lease renewals do not.

Events (on the pool): `ReplacingCell`, `RecreatingCell` (terminal phase), `RemovedCell`
(scale-down), the Warning events above, and `ScaledUp`/`ScaledDown` for fixed pools only (an
autoscaled pool resizes with every lease; `status.desiredReplicas` carries that).

## Tests

`plan_test.go` table-tests the planning rules. `children_test.go` pins the rendered template with a
golden hash: a rendering change rolls every idle cell, so update the hash only on purpose. The
Ginkgo suite runs on envtest (a real API server without scheduler, kubelet, garbage collector or
disruption controller) and covers CRD defaults and validation, profile claim reuse and a claim
being deleted, Pod Security admission of the rendered cells and a rejected create, a foreign pod
holding a cell's name, a conditional delete losing to a concurrent lease, deletes skipped after a
stale read, scale-down order with status counts, and a converged reconcile making no writes.
End-to-end tests (including the PodDisruptionBudget and egress policy) live in the repository's
`test/e2e`.
