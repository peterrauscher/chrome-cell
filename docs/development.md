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
make e2e                 # Compose, on http://localhost:38200 with a random token
make e2e-k8s             # k3d cluster chrome-cell-e2e, on http://localhost:38300
make e2e E2E_ARGS='-k lock'
```

- `make e2e` starts the Compose file as project `cc-e2e` with a fresh token, runs the suite and removes the stack.
- `make e2e-k8s` creates the k3d cluster `chrome-cell-e2e`, imports the images, installs the platform from `test/e2e/k8s/` (with a token and three pools: `basic`, `elastic`, `persistent`), runs the suite and deletes the cluster.
- `KEEP=1` leaves the stack or cluster running afterwards. `E2E_GATEWAY_PORT` changes the host port. `TAG` picks other images.

Scenarios marked for one target are deselected on the other. The Kubernetes-only scenarios cover install convergence, pod security, the NetworkPolicy, eviction of leased cells, recycling, autoscaling up and down, scale-down and rollouts that spare a leased cell, persistent profiles across recycling, and sessions across gateway replicas. The Compose-only scenarios cover browser restarts on release and the per-cell networks (`test_compose_isolation.py`).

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
