# Development

## Repository layout

| Path | What |
| --- | --- |
| [`cell/`](../cell/) | The cell image: `Dockerfile` and `root/`, the files copied into the image (s6 services, Chrome launcher, Chrome policy). |
| [`gateway/`](../gateway/) | The gateway, a Python 3.12 aiohttp service. Package in `chrome_cell_gateway/` (routes in `web/`, settings in `config.py`, errors in `errors.py`, dashboard in `static/`), tests in `tests/`. |
| [`operator/`](../operator/) | The BrowserPool operator, Go and kubebuilder. `operator/config/` holds everything installable, including the gateway's Deployment. See [`operator/README.md`](../operator/README.md). |
| [`k8s/homelab/`](../k8s/homelab/) | An example overlay: five persistent cells and a NodePort. |
| [`hack/`](../hack/) | Scripts for the local k3d cluster and the linters. |
| [`test/e2e/`](../test/e2e/) | The end-to-end suite, run against Compose or k3d. |
| [`examples/`](../examples/) | Client examples. |
| [`docs/`](.) | This documentation. |
| [`docker-compose.yml`](../docker-compose.yml) | The single-host stack: two cells and a gateway. |
| [`.github/workflows/`](../.github/workflows/) | CI, image publishing and releases. |

## Prerequisites

| Tool | Needed for |
| --- | --- |
| Docker with Compose | Building images, `make up`, both e2e suites |
| [uv](https://docs.astral.sh/uv/) | Gateway tests and lint, the e2e suites, the Python examples. It installs the pinned Python 3.12 itself. |
| Go, at the version in `operator/go.mod` (1.26) | Operator tests, lint and `make lint-manifests` (which builds kustomize) |
| [k3d](https://k3d.io) and `kubectl` | `make k3d-up` and `make e2e-k8s` |
| [ShellCheck](https://www.shellcheck.net) | `make lint-shell` |
| Node.js and npm | The Node examples |

The operator's Makefile downloads its own tools (controller-gen, kustomize, golangci-lint, setup-envtest and the envtest binaries) into `operator/bin/`.

## Make targets

Run `make help` for the full list.

| Target | Does |
| --- | --- |
| `make build` | Build the cell, gateway and operator images, tagged `TAG` (default `dev`). Also `build-cell`, `build-gateway`, `build-operator`. |
| `make up`, `make down`, `make logs` | Start, stop and follow the Compose stack on <http://localhost:8080>. |
| `make k3d-up`, `make k3d-down` | Create or delete the local k3d cluster `chrome-cell-local` from the `:dev` images (gateway on <http://127.0.0.1:8081>, `K3D_GATEWAY_PORT` to change). |
| `make test` | Gateway and operator unit tests (`test-gateway`, `test-operator`). |
| `make e2e` | End-to-end suite against the Compose stack. Uses the built images, never builds. |
| `make e2e-k8s` | End-to-end suite against a throwaway k3d cluster. Uses the built images. |
| `make lint` | Every linter: `lint-gateway` (ruff), `lint-operator` (golangci-lint), `lint-e2e` (ruff), `lint-shell` (ShellCheck), `lint-manifests` (renders every kustomization). |
| `make fmt` | Format the Go and Python sources. |
| `make install-yaml` | Render `operator/dist/install.yaml` with the operator and gateway images pinned to `IMAGE_TAG` (default `latest`). |
| `make clean` | Remove the Compose stack with its volumes, `artifacts/`, `.cache/` and `operator/dist/`. |

Variables: `TAG` (local image tag, default `dev`), `IMAGE_REPO` (default `ghcr.io/peterrauscher/chrome-cell`), `IMAGE_TAG` (for `install-yaml`), `E2E_ARGS` (extra pytest arguments for the e2e suites, for example `E2E_ARGS='-k lock'`).

## Tests

### Gateway unit tests

```bash
make test-gateway        # cd gateway && uv run --frozen pytest -q
```

They run in a few seconds against two fakes: a fake Kubernetes API (`tests/fake_kube.py`) that can inject faults per request, drop watches and change a pod right before a patch, and a fake cell (`tests/fake_cell.py`) that behaves like Chrome's DevTools endpoints, including restarting on `Browser.close` and flooding a socket on request. The tests focus on allocation and compare-and-swap, the lease state machine, the pause buffer, auth and tickets, the cell peer guard, liveness against frozen peers (`tests/test_liveness.py`) and the cast input mapping.

### Operator tests

```bash
make test-operator       # make -C operator test
```

This regenerates the CRD and RBAC from the code markers, runs `go fmt` and `go vet`, then the unit tests (`plan_test.go` drives the pure planner) and envtest specs against a real API server and etcd, including Pod Security admission. After changing types or markers, commit the regenerated files: CI fails if `make -C operator manifests generate` leaves a diff.

### End-to-end suites

Both suites drive a running stack the way an agent harness does, with Playwright, raw CDP and the REST API. They use your local images and never build, so run `make build` first.

```bash
make build
make e2e                 # Compose, on http://127.0.0.1:38200 with a random token
make e2e-k8s             # k3d cluster chrome-cell-e2e, on http://127.0.0.1:38300
make e2e E2E_ARGS='-k lock'
```

- `make e2e` starts the Compose file as project `cc-e2e` with a fresh token, runs the suite and removes the stack. It runs 35 scenarios in about 2.5 minutes on the machine in [operations.md](operations.md#measured-numbers).
- `make e2e-k8s` creates the k3d cluster `chrome-cell-e2e`, imports the images, installs the platform from `test/e2e/k8s/` (with a token and three pools: `basic`, `elastic`, `persistent`), runs the suite and deletes the cluster. It runs 47 scenarios in about 6 minutes, about 85 s of that for setup.
- `KEEP=1` leaves the stack or cluster running afterwards. `E2E_GATEWAY_PORT` changes the host port. `TAG` picks other images.

Scenarios marked for one target are deselected on the other, not skipped. Unmarked scenarios run on both.

### Running one scenario against a kept stack

1. Start the stack once and keep it: `KEEP=1 test/e2e/compose.sh -k health`. On exit the script prints the gateway URL and the token.
2. Run any scenario against it from `test/e2e/`, with the same variables the script sets:

   ```bash
   cd test/e2e
   E2E_TARGET=compose E2E_GATEWAY_URL=http://127.0.0.1:38200 E2E_TOKEN=<token> \
   E2E_POOL=default E2E_POOL_SIZE=2 E2E_ARTIFACTS=/tmp/e2e E2E_COMPOSE_PROJECT=cc-e2e \
     uv run pytest -k <name>
   ```

3. For k3d, keep the cluster with `KEEP=1 test/e2e/k8s.sh -k <expr>`, then use `E2E_TARGET=k8s E2E_GATEWAY_URL=http://127.0.0.1:38300 E2E_POOL=basic E2E_POOL_SIZE=2 E2E_KUBECONFIG=.cache/e2e/chrome-cell-e2e.kubeconfig E2E_NAMESPACE=chrome-cell` and the token from the `chrome-cell-gateway` Secret. Or run `test/e2e/k8s.sh -k <expr>` directly, which builds a fresh cluster each time.

Remove a kept stack with `docker compose -p cc-e2e down --volumes`, or a kept cluster with `k3d cluster delete chrome-cell-e2e`.

### What the scenarios prove

| Area | Scenarios | Target | Behavior proven |
| --- | --- | --- | --- |
| Health and auth | `test_health_ready_metrics`, `test_unauthenticated_requests_are_rejected`, `test_websocket_auth` | both | Probes and metrics answer without a token. Everything else needs it, the token does not work as a cookie, and WebSockets reject a missing token before the upgrade. |
| Tickets | `test_desktop_cookie_flow`, `test_desktop_ticket_is_bound_to_its_session`, `test_devtools_frontend` | both | `?token=` is traded for a ticket bound to one cell or session. It is refused on another cell, on another session's DevTools, on `/v1/**`, and after its session ends. Ticket sockets need the gateway's Origin. |
| Untrusted cells | `test_cells_are_untrusted_clients` | both | From inside a cell the API answers 403 even with the token (k3d: unreachable or 403). `/healthz` still answers. |
| Compose hardening | `test_cells_cannot_reach_each_other`, `test_gateway_port_is_loopback_only`, `test_empty_token_is_a_startup_error`, `test_shutdown_closes_late_sockets` | Compose | Cells cannot reach each other. The port is published on 127.0.0.1. An empty `GATEWAY_TOKEN` stops the gateway. A socket still upgrading at SIGTERM gets 503 or 1001, never stays open. |
| Human control | `test_human_lock_pauses_agent`, `test_cast_frames_and_human_input` | both | The lock holds the agent's in-flight call until hand-back. The cast streams frames, and its input reaches the page only under a human lock. |
| Desktop | `test_desktop_page_and_socket`, `test_desktop_requires_a_lease` | both | A leased cell serves KasmVNC and an RFB socket. An idle cell answers 409, an unknown one 404. |
| Sessions | `test_acquire_and_screenshot`, `test_acquire_on_connect`, `test_sessions_never_share_a_cell`, `test_concurrency_hammer`, `test_cells_api` | both | Explicit sessions and `/v1/connect` work with Playwright, over WebSocket and HTTP discovery. Concurrent acquires never share a cell. Cells report state, `profile` and session. |
| Capacity and lifetime | `test_capacity_exhaustion_and_wait`, `test_unknown_pool_has_no_capacity`, `test_renewal_rule`, `test_abandoned_wait_leaves_no_orphan` | both | A full pool answers `no_capacity` and a waiter gets the freed cell. Leases expire without an attached agent or a human-controlled cast, and outlive five TTLs with one. An abandoned wait leaves no session. |
| Recycling | `test_release_restarts_the_browser` (Compose), `test_released_cells_are_recycled`, `test_profile_survives_recycling`, `test_unscoped_acquires_skip_persistent_cells` (k3d) | per scenario | A release leaves no tabs, cookies or storage. Ephemeral pools return to their idle count, possibly under new names. A persistent cell comes back under its name with its cookies. Unscoped acquires never get persistent cells. |
| Gateway replicas | `test_sessions_resolve_on_any_replica`, `test_lock_across_replicas`, `test_gateway_pod_loss_keeps_session` | k3d | Any replica serves any session, and a lock through one pauses a socket on the other. Losing a gateway pod keeps the session: a REST call polled through the whole pod replacement only ever gets 200 or 503 `shutting_down`, and reconnecting works. |
| Platform | `test_install_converges`, `test_cell_pod_security`, `test_network_policy`, `test_cell_egress_is_public_only`, `test_cell_reaches_public_internet`, `test_failed_create_is_visible`, `test_minimum_wake_rule` | k3d | The install becomes Ready. Cells meet Pod Security. Only labeled pods reach cells, and cells reach DNS and public addresses only. A sandboxed pool shows `CreateFailed` without disturbing other pools. The CRD rejects a pool that could never offer a cell. |
| Scaling and safety | `test_leased_cells_resist_eviction`, `test_elastic_pool_grows_and_shrinks`, `test_leased_cell_survives_operator_and_gateway_churn`, `test_rollout_spares_leased_cell` | k3d | Evicting a leased cell answers 429. The autoscaled pool grows and shrinks. Through scale-down, a rollout and the loss of every gateway pod, a leased cell keeps its pod and CDP keeps working. A rollout finishes after the leased cell's release. |

`test_cell_reaches_public_internet` is skipped when the host is offline.

The suite's client follows the [gateway restart contract](connecting.md#gateway-restarts) in one place (`test/e2e/support/gateway.py`): it retries 503 `shutting_down`, and refused connections, on a fresh connection for up to 30 seconds. It never retries a read timeout or `no_capacity`, since those are real results.

### Reading e2e artifacts

Each run writes to `artifacts/e2e/compose/` or `artifacts/e2e/k8s/`, whether it passes or fails. CI uploads the same directory as the `e2e-compose` and `e2e-k8s` artifacts.

| File | Contents |
| --- | --- |
| `summary.md` | Start here: result counts, commit, setup time, a table of scenarios with outcome and duration, measurements, and the browser and image versions. |
| `report.json` | The same as data: scenarios, measurements, git state, image ids, Chrome versions, and on k8s the image each pod ran. |
| `junit.xml` | JUnit results for CI tooling. |
| `logs/` | Every component's log for the whole run. Compose: one file per service plus `ps.txt`. Kubernetes: one file per gateway, operator and cell pod, plus `events.txt` and `resources.yaml` (pools, Deployments, pods, Services, claims, PDBs, NetworkPolicies). |
| `logs/failures/<scenario>/` | The same logs, cut to the time window of one failed scenario. |
| `screenshots/` | Screenshots and cast frames some scenarios save. |

When a scenario fails, read its line under "Failures and skips" in `summary.md`, then its directory under `logs/failures/`.

## Local Kubernetes loop

```bash
make build && make k3d-up
export KUBECONFIG=.cache/k3d/chrome-cell-local.kubeconfig
```

Rerun both after a change: the operator and gateway restart on the new images. Cells pick up a new cell image when they are recycled. Details in [kubernetes.md](kubernetes.md#local-cluster-with-k3d).

## Continuous integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every pull request and every push to `main`:

| Job | Runs |
| --- | --- |
| `lint` | actionlint, then `make lint` |
| `test` | `make test`, then checks that generated operator files are committed |
| `e2e-compose` | Builds the `:dev` images, `make e2e`, uploads `artifacts/e2e/compose` |
| `e2e-k8s` | Installs k3d, builds the `:dev` images, `make e2e-k8s`, uploads `artifacts/e2e/k8s` |

## Releasing

- Every push to `main` runs [`image.yml`](../.github/workflows/image.yml), which builds the three images for linux/amd64 and linux/arm64 and pushes them to `ghcr.io/peterrauscher/` as `chrome-cell`, `chrome-cell-gateway` and `chrome-cell-operator`, tagged `latest` and with the short commit SHA. Builds carry provenance and an SBOM.
- Pushing a tag `vX.Y.Z` runs [`release.yml`](../.github/workflows/release.yml): it publishes the images tagged `vX.Y.Z` (and `vX.Y` unless the tag is a pre-release), renders `install.yaml` with `make install-yaml IMAGE_TAG=vX.Y.Z`, checks that it pins both images to that tag, and creates a GitHub release with `install.yaml` attached. A tag with a `-` suffix (`v1.2.0-rc.1`) becomes a pre-release.

```bash
git tag v0.1.0
git push origin v0.1.0
```

`install.yaml` pins the operator and gateway. Cell images are chosen per pool in `spec.cell.image`.
