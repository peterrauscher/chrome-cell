# Contributing

## Setup

Install Docker, [uv](https://docs.astral.sh/uv/), Go at the version in `operator/go.mod`, and ShellCheck. For the Kubernetes end-to-end suite, also k3d and `kubectl`. [docs/development.md](docs/development.md) lists what each tool is for and how the tests are organized.

```bash
make build   # the three images, tagged :dev
make up      # the Compose stack on http://localhost:8080
```

## Before you open a pull request

```bash
make lint
make test
make build && make e2e
```

Run `make e2e-k8s` as well if you changed the operator, the gateway's Kubernetes store, or anything under `operator/config/`. After changing the BrowserPool types or kubebuilder markers, run `make -C operator manifests generate` and commit the result. CI runs all of these on every pull request.

The pull request template asks what you changed, how you verified it, and which contracts you touched: the cell image's environment and ports, the lease annotation and labels, the gateway API, or the BrowserPool CRD. Changes to those need matching changes on the other side and in `docs/reference/`.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org): `feat(gateway): ...`, `fix(operator): ...`, `docs: ...`, `ci: ...`. Scopes in use are `cell`, `gateway`, `operator` and `dashboard`. Mark breaking changes with `!` and a `BREAKING CHANGE:` footer.

## Design

[docs/architecture.md](docs/architecture.md) explains why leases live on pods, why a release deletes the pod and why the operator issues only conditional deletes. Read it before changing anything in the lease or release paths. It also records the designs that were tried and rejected, and why.

## Security issues

Do not open a public issue. See [SECURITY.md](SECURITY.md).
