# chrome-cell documentation

Start with the [quickstart](quickstart.md) if you have not run chrome-cell yet.

## Using it

- [Quickstart](quickstart.md): run two cells and a gateway with Docker Compose, lease a cell, take control, clean up.
- [Concepts](concepts.md): cells, pools, sessions, locks, TTLs, recycling and profiles.
- [Connecting agents](connecting.md): `/v1/connect`, HTTP discovery and explicit sessions, client recipes, auth, waiting, errors.
- [Human in the loop](human-in-the-loop.md): the dashboard, taking control, the desktop, embedding, DevTools.

## Running it

- [Kubernetes](kubernetes.md): install, BrowserPools, scaling and rollouts, drains, exposure, tokens, upgrades, k3d, migration from the static manifests.
- [Operations](operations.md): sizing, the scaling model, metrics, logs, health checks, troubleshooting.
- [Security](security.md): threat model, default hardening, knobs and known gaps.

## Reference

- [HTTP API](reference/api.md): every route, object, error and close code, and the cast protocol.
- [BrowserPool](reference/browserpool.md): every field, status, conditions and events.
- [Configuration](reference/configuration.md): gateway and cell environment variables, ports, labels and annotations.

## Contributing

- [Architecture](architecture.md): how leases, releases and the operator keep sessions safe, and the designs that were rejected.
- [Development](development.md): layout, make targets, tests, e2e artifacts, CI and releases.
- [CONTRIBUTING.md](../CONTRIBUTING.md) and [SECURITY.md](../SECURITY.md).
