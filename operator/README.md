# chrome-cell-operator

Kubernetes operator for chrome-cell. A `BrowserPool` (group `chrome-cell.peterrauscher.dev`,
version `v1alpha1`, short name `bpool`) runs a pool of browser cells as a StatefulSet behind a
headless Service. The operator sizes the pool (fixed, or from the number of leased cells), shrinks
it only past cells no session holds, and rolls out template changes one idle cell at a time.

The gateway leases cells by annotating their pods; the operator only reads those leases. The
annotation and label keys both sides use live in `api/v1alpha1/cell_contract.go`.

`config/` holds everything installable: `kubectl apply -k config/default` installs the CRD, the
operator, the gateway and the cell NetworkPolicy into namespace `chrome-cell`. Create a pool from
`config/samples/` afterwards.

## Make targets

| target | does |
| --- | --- |
| `make manifests generate` | regenerate the CRD, RBAC Role and deepcopy code from the markers in `api/` and `internal/controller/` |
| `make test` | regenerate, `go fmt`, `go vet`, then unit and envtest tests (downloads envtest binaries into `bin/`) |
| `make lint` / `make lint-fix` | golangci-lint, built with the `logcheck` plugin from `.custom-gcl.yml` |
| `make build` / `make run` | build `bin/manager` / run against the current kubeconfig (set `WATCH_NAMESPACE`) |
| `make docker-build IMG=…` | build the image (default `ghcr.io/peterrauscher/chrome-cell-operator:dev`) |
| `make install` / `make uninstall` | apply / delete the CRD only |
| `make deploy IMG=…` / `make undeploy` | apply / delete `config/default` with that operator image |
| `make build-installer IMG=…` | render `config/default` into `dist/install.yaml` |

`make deploy` and `make build-installer` rewrite the image in `config/manager/kustomization.yaml`.

## How a reconcile works

`internal/controller/` splits deciding from doing:

- `cells.go` reads pods through the cell contract: ordinal, leased, draining, ready, idle, removable.
- `plan.go` (`planPool`) is a pure function of the pool, its StatefulSet and its pods. It returns
  the target size, the StatefulSet size to apply now, the cells to drain or undrain, the next
  rollout step and the pending scale-down.
- `children.go` renders the headless Service and the StatefulSet as server-side apply
  configurations. `cell_security.go` holds the cell's security posture (Pod Security "baseline":
  seccomp RuntimeDefault, no privilege escalation, a minimal capability set) and what
  `spec.cell.chromeSandbox: true` changes (Chrome's sandbox on, seccomp Unconfined).
- `status.go` derives status and conditions from the same observations and plan.
- `browserpool_controller.go` is the thin shell: read, plan, apply the children (field owner
  `chrome-cell-operator`), perform the plan's pod writes, patch status, emit events.

Sizing rules:

- Target: `spec.replicas`, or `clamp(leased + minIdle, minReplicas, maxReplicas)` with
  `spec.autoscaling`.
- Growth is immediate. Shrinking removes trailing ordinals only. A trailing cell is first
  annotated `draining` with a resourceVersion-guarded patch (only while it has no lease); a later
  reconcile lowers the StatefulSet past drained cells after re-reading them from the API server.
  A leased trailing cell stops the shrink and sets `ScaleDownBlocked`.
- Autoscaled pools wait `scaleDownDelaySeconds` before shrinking, then shrink to the highest target
  seen during the wait. The wait is recorded in `status.scaleDown`, so it survives restarts.
- Cells that are draining but needed again are undrained.

Rollouts: the StatefulSet uses `OnDelete`. A cell whose `controller-revision-hash` differs from the
StatefulSet's `status.updateRevision` is outdated. The operator drains one idle (or unready)
outdated cell, deletes it in the next reconcile with uid and resourceVersion preconditions, and
starts the next only when every kept cell exists and every updated cell is ready. Leased cells are
never touched.

Cell pod changes that matter to the plan (lease presence, draining, readiness, deletion, revision)
trigger a reconcile of their pool; lease renewals do not.

## Tests

`plan_test.go` table-tests the planning rules. The Ginkgo suite runs on envtest (a real API server,
no controllers or kubelet) and covers CRD defaults and validation, server-side apply idempotence,
the drain race against a concurrent lease, and the drain-then-shrink flow with status. End-to-end
tests live in the repository's `test/e2e`.
