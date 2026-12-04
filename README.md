<img src="docs/assets/banner.webp" alt="chrome-cell: a grid of browser windows linked to one entry point, with a few highlighted as in use">

# chrome-cell

chrome-cell runs pools of real, headed Chrome browsers ("cells") that AI agents lease through one gateway. An agent connects with Playwright, Puppeteer or any other CDP client and gets a browser of its own. A person can watch any session live and take control of it, and the agent waits until they hand it back. It is for people who run browser agents on their own machines or clusters and want them to share a fleet of browsers safely. It runs on Docker Compose for one host, or on Kubernetes with an operator that scales the pools.

## Project status

chrome-cell is pre-release. CI publishes the three images to `ghcr.io/peterrauscher/` on every push to `main`, and no release with an `install.yaml` has been tagged yet. Until `main` has published them, run the Kubernetes path with images you build yourself (`make build && make k3d-up`). The Compose quickstart builds everything from source.

## What you get

- One WebSocket URL that any CDP client can use. `ws://<gateway>/v1/connect` leases a free cell when the client connects and releases it when the client disconnects.
- A session API for longer jobs: lease a cell, attach and detach as often as you like, hand it to a human, release it. Leases have a TTL and renew while a client is attached.
- A dashboard with a live view of every session. "Take control" pauses the agent's CDP traffic in order, lets you click and type in the page, and "Hand back" replays what the agent sent.
- A full desktop view (KasmVNC) of a leased cell for file pickers, dialogs and other tabs, and Chrome DevTools for the page, both through the gateway in their own browser tabs.
- A clean browser for every session. In Kubernetes the cell's pod is deleted and recreated when a session ends. With Compose the browser is restarted on an empty profile.
- Persistent profiles when you want them: a pool can keep each cell's Chrome profile on its own volume, so a login survives across sessions. Only requests that name that pool or cell get those cells.
- Autoscaling pools that size themselves from the number of leased cells. The operator never deletes, replaces or resets a cell that a session holds. A cell can still be lost to a liveness restart of a hung browser, deletion of its pool, eviction while not Ready, or a node failure.

## Quickstart

You need Docker with the Compose plugin and `make`. The agent example below uses [uv](https://docs.astral.sh/uv/) to fetch Playwright for Python.

```bash
git clone https://github.com/peterrauscher/chrome-cell.git
cd chrome-cell
make up
```

The first run builds the cell and gateway images from source. The cell image is large (about 1.2 GB compressed), so this takes a while. When `make up` returns, two cells and the gateway are running. The gateway listens on 127.0.0.1 only.

Open <http://localhost:8080>. The dashboard lists the two cells, both idle.

Connect an agent. Save this as `agent.py`:

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("ws://localhost:8080/v1/connect")
    page = browser.contexts[0].new_page()
    page.goto("https://example.com")
    input("Take control in the dashboard, then press Enter here: ")
    print(page.title())  # waits until you click "Hand back to agent"
```

```bash
uv run --with playwright python agent.py
```

No browser download is needed: Playwright is only the client here. In the dashboard, one cell is now leased and shows example.com. Click it, then click **Take control**. Press Enter in the terminal: the script blocks on `page.title()`. Click inside the page, scroll, then click **Hand back to agent**. The title prints and the script exits, which releases the cell.

Stop everything with `make down`. [docs/quickstart.md](docs/quickstart.md) walks through the same stack with a token, the REST API and cleanup.

<img src="docs/assets/dashboard-overview.png" alt="The chrome-cell dashboard overview: four cells in pool default, two leased with live thumbnails (one under human control), one idle with an Open button, one unready">

## Connect anything

Every client below reaches the same pool. With a token set on the gateway, add the header shown in [docs/connecting.md](docs/connecting.md#authentication). Runnable versions are in [examples/](examples/).

Playwright, Python:

```python
browser = p.chromium.connect_over_cdp("ws://localhost:8080/v1/connect")
```

Playwright, Node:

```js
const browser = await chromium.connectOverCDP("ws://localhost:8080/v1/connect");
```

Puppeteer:

```js
const browser = await puppeteer.connect({
  browserWSEndpoint: "ws://localhost:8080/v1/connect",
  defaultViewport: null,
});
// End with browser.disconnect(): the gateway releases the cell.
```

Playwright MCP, in your MCP client's config:

```json
{
  "mcpServers": {
    "chrome-cell": {
      "command": "npx",
      "args": ["-y", "@playwright/mcp@0.0.86", "--cdp-endpoint", "http://localhost:8080"]
    }
  }
}
```

Raw REST, for a session that outlives one connection:

```bash
curl -s -X POST localhost:8080/v1/sessions -H 'Content-Type: application/json' \
  -d '{"holder":"my-agent","ttlSeconds":600,"wait":30}'
# returns a session with cdpUrl, liveUrl and desktopUrl; release it with
# curl -X DELETE localhost:8080/v1/sessions/<id>
```

## Kubernetes in three steps

From a clone, with `kubectl` pointed at your cluster:

```bash
kubectl apply -k operator/config/default
```

This installs the BrowserPool CRD, the operator, two gateway replicas, a NetworkPolicy and a PodDisruptionBudget into namespace `chrome-cell`. It pulls the `:latest` images, which CI publishes from `main` (see [Project status](#project-status)).

Create a pool:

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
  cell:
    image: ghcr.io/peterrauscher/chrome-cell:latest
```

```bash
kubectl apply -f pool.yaml
kubectl -n chrome-cell port-forward svc/chrome-cell-gateway 8080:8080
```

Connect exactly as above. [docs/kubernetes.md](docs/kubernetes.md) covers tokens, exposing the gateway, persistent pools, upgrades and a local k3d cluster (`make k3d-up`).

## How it works

```mermaid
flowchart LR
    agent["Agent<br/>Playwright, Puppeteer, MCP"]
    human["Human<br/>dashboard"]
    subgraph ns["namespace chrome-cell"]
        gw["Gateway<br/>N stateless replicas"]
        op["Operator"]
        api[("Kubernetes API")]
        subgraph pool["BrowserPool agents"]
            c0["Cell pod agents-0<br/>Chrome + KasmVNC<br/>lease annotation"]
            c1["Cell pod agents-1"]
        end
    end
    agent -- "CDP over WebSocket" --> gw
    human -- "live view, input, desktop" --> gw
    gw -- "CDP :9223, desktop :3000" --> c0
    gw -- "lease: patch pod, release: delete pod" --> api
    op -- "create pods, conditional delete of idle pods" --> api
    api --- pool
```

A cell is one pod running Chrome and a KasmVNC desktop. A session is a lease on one cell, and the lease is an annotation on that cell's pod. The gateway writes it with a compare-and-swap on the pod's `resourceVersion`, so two replicas can never lease the same cell. Because the lease lives on the pod, the gateway keeps no state of its own: any replica can serve any request, and losing a replica loses no sessions.

The operator creates and deletes cell pods directly. Every delete it issues carries the pod's `uid` and `resourceVersion` from a moment it saw the pod without a lease. If a gateway leases the cell in between, the delete fails and the cell survives. Scale-down, rollouts and cleanup all go through that one rule, so the platform never kills a session in use. The exceptions are a liveness restart of a hung browser, deleting the pool, evicting a cell that is not Ready, and node failures ([details](docs/kubernetes.md#when-a-leased-cell-can-still-go-away)). Ending a session deletes the pod, and the operator creates a fresh replacement. [docs/architecture.md](docs/architecture.md) explains the design and the alternatives it replaced.

## Limits

- Chrome's own sandbox is off by default. The container is the sandbox. A page that exploits the renderer runs as the browser user inside the cell and can read everything in that browser. You can turn the sandbox on per pool at the cost of a weaker seccomp profile. See [docs/security.md](docs/security.md).
- This is not a hardened multi-tenant VM. One gateway token grants every session. Run it for agents and people you trust, against sites you are willing to load.
- The cell image is built on LinuxServer's KasmVNC base image, which is no longer rebuilt upstream (KasmVNC is frozen at 1.3.3). The image pins it by digest and applies Debian security updates itself.
- Docker Compose (static mode) supports exactly one gateway. A release there restarts the browser inside the same container, so files outside the profile can carry over to the next session.
- A page served from a private address (your LAN, an intranet) can reach the cell's own unauthenticated file-manager socket and read or change the browser user's files. The default Kubernetes egress policy blocks private addresses. Compose, and clusters where you allow LAN egress, do not.
- One browser profile, one cell desktop. Desktop tickets are scoped by path, not origin, so a page in one cell's desktop tab can send requests to another cell's desktop if the same browser holds a ticket for it. Open each cell desktop in its own browser profile or private window ([details](docs/security.md#known-gaps)).
- Autoscaling counts leased cells only. Acquires waiting for a cell do not make a pool grow beyond `leased + minIdle`.
- The page view follows the newest tab only. Switching between existing tabs inside the desktop view does not move it.
- The API is `v1alpha1`. Fields and routes can still change.

## Roadmap

Ideas the design reviews identified as worth doing next. None of them exists yet, and none is promised.

- Demand-aware autoscaling that counts acquires waiting for a cell.
- Recreating cells from the last known-good template, so a bad rollout cannot degrade a busy pool as sessions end.
- Serving cell content (desktop, DevTools) from a separate origin.
- A maintained live-view base image to replace the frozen KasmVNC one.
- In-place browser recycling in Kubernetes as a faster alternative to replacing the pod.
- A cell-change stream for the dashboard instead of polling.
- Per-user tokens.

## Documentation

- [Quickstart](docs/quickstart.md): Compose end to end.
- [Concepts](docs/concepts.md): cells, pools, sessions, locks, TTLs and recycling.
- [Connecting agents](docs/connecting.md): every connection method and client, auth and errors.
- [Human in the loop](docs/human-in-the-loop.md): the dashboard, taking control, embedding the live view.
- [Kubernetes](docs/kubernetes.md): install, pools, scaling, exposure, upgrades.
- [Operations](docs/operations.md): sizing, metrics, troubleshooting.
- [Security](docs/security.md): threat model and hardening.
- Reference: [HTTP API](docs/reference/api.md), [BrowserPool](docs/reference/browserpool.md), [configuration](docs/reference/configuration.md).
- [Architecture](docs/architecture.md) and [development](docs/development.md) for contributors.

## Development

```bash
make build    # cell, gateway and operator images, tagged :dev
make test     # gateway and operator unit tests
make lint     # every linter
make e2e      # end-to-end suite against Compose
make e2e-k8s  # end-to-end suite against a throwaway k3d cluster
make help     # everything else
```

See [docs/development.md](docs/development.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
