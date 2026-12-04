# chrome-cell-operator

Kubernetes operator for chrome-cell. A `BrowserPool` (group `chrome-cell.peterrauscher.dev`,
version `v1alpha1`, short name `bpool`) runs a pool of browser cells: one Pod per cell, created
and deleted by the operator itself, behind a headless Service. The operator sizes the pool (fixed,
or from the number of leased cells), recreates cells the gateway deletes when a session ends, and
rolls out template changes one cell at a time. It never deletes a leased cell.

The gateway leases a cell by annotating its pod; the operator only checks whether that annotation
is present. The label and annotation keys both sides use live in `api/v1alpha1/cell_contract.go`.

`config/` holds everything installable: `kubectl apply -k config/default` installs the CRD, the
operator, the gateway, and the cells' NetworkPolicy and PodDisruptionBudget into namespace
`chrome-cell`. Create a pool from `config/samples/` afterwards.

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
  RuntimeDefault, no privilege escalation, a minimal capability set) and what
  `spec.cell.chromeSandbox: true` changes (Chrome's sandbox on, seccomp Unconfined).
- `status.go` derives status and conditions from the same observations and plan.
- `browserpool_controller.go` is the thin shell: list cells, plan, apply the Service, create
  cells, issue the deletes, patch status, emit events.

Every delete carries the observed pod's `uid` and `resourceVersion` and targets a pod observed
without a lease. The gateway's lease patch changes the resourceVersion, so a lease written in the
meantime makes the delete fail and the cell survives. That conditional delete is the operator's
whole compare-and-swap; no other controller acts on its behalf. A write that loses a race (a
conflicting delete, a create of a name that exists, a status conflict) requeues the pool after a
second.

Sizing:

- Target: `spec.replicas`, or `clamp(leased + minIdle, minReplicas, maxReplicas)` with
  `spec.autoscaling`.
- Desired size (`status.desiredReplicas`): growth is immediate. An autoscaled pool shrinks only
  after the target stayed below the desired size for `scaleDownDelaySeconds`, then to the highest
  target seen in that window. The window lives in `status.scaleDown`, so it survives restarts.
- Below the desired size: create pods at the lowest ordinals that are not live. An ordinal whose
  old pod is still terminating waits for it, so a persistent cell gets its own profile claim back.
- Above it: delete unleased cells, unready ones first, then idle ones from the highest ordinal
  down. With only leased cells left, the pool stays larger until sessions end.
- Pods in a terminal phase (`Failed`, `Succeeded`, for example after an eviction) are deleted if
  unleased and recreated.

Persistent pools create PVC `config-<cell>` before the cell, if it does not exist. The claim has no
owner and the operator never deletes it, so profiles outlive cells and pools.

Rollouts: each cell carries `chrome-cell.peterrauscher.dev/template-hash`, a hash of the rendered
pod template. A cell with another hash is outdated. The operator deletes one unleased outdated cell
(unready ones first, then the highest ordinal) and starts the next only when no cell is missing,
being created or deleted, or terminating, and every cell on the current template is Ready. A
broken template therefore stops the rollout after one cell. Leased outdated cells are replaced
when their session ends.

Cell changes that matter to the plan (lease presence, readiness, idleness, deletion, terminal
phase) reconcile the pool at once; lease renewals do not.

## Tests

`plan_test.go` table-tests the planning rules. The Ginkgo suite runs on envtest (a real API server
without scheduler, kubelet or garbage collector) and covers CRD defaults and validation, profile
claim reuse, Pod Security admission of the rendered cells, a conditional delete losing to a
concurrent lease, a create of an existing cell, scale-down order with status counts, and a
converged reconcile making no writes. End-to-end tests live in the repository's `test/e2e`.
