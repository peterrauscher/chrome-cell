# Security

chrome-cell runs real browsers that load arbitrary web pages, and gives remote control of them to agents and people. This page states what it protects, what it does not, and the knobs that change that. To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## Threat model

### Who is trusted

- Whoever runs the cluster or the Docker host. They can reach every cell directly.
- Everyone who has the gateway token. The token is one shared secret with no scopes. A holder can list every session, attach to any of them, take control of any of them, open their desktops and release them. Session ids are not secrets: `GET /v1/sessions` lists them.
- Without a token, everyone who can reach the gateway's port. Both Compose and the default Kubernetes install start without one. Compose publishes the port on 127.0.0.1 only, and the Kubernetes Service is ClusterIP.

There are no per-user credentials. Run one gateway per trust boundary.

### What is not trusted

- The web pages the browsers load. An agent that browses the open web will load pages written by attackers.
- The cells themselves, and everything they serve. Chrome runs without its own sandbox by default, so a cell may be under a page's control. The gateway refuses every request that comes from a cell's address (403 `forbidden`, only `/healthz` stays open), and it handles the desktop and DevTools pages that cells serve as untrusted content.

### What a malicious page can do

Chrome's own sandbox is off by default (`CHROME_SANDBOX=0`, Chrome runs with `--no-sandbox`). The container is the sandbox. A page that exploits a bug in Chrome's renderer therefore runs code as the browser user inside the cell container. From there it can:

- Read and change everything in that browser: every tab, cookies, storage and saved state of the session, and in a persistent pool, the logins in that cell's profile. It can also reach Chrome's DevTools port on loopback directly.
- Write files under `/config` and other paths the browser user owns. In a persistent pool, that includes the profile the next session on this cell will use.
- Make network connections from the cell. In Kubernetes the shipped NetworkPolicy limits these to cluster DNS and public addresses: no private ranges, no cloud metadata endpoint, no gateway, no other pods or services. With Compose egress is open, but the gateway refuses requests from cells.

It cannot, with the default hardening:

- Become root in the container. `sudo` and `cron` are removed, the base image's account passwords are locked, and the root-run start-up steps no longer trust files the browser user can write (see [What still runs as root at start](#what-still-runs-as-root-at-start)). In Kubernetes, `allowPrivilegeEscalation: false` also blocks setuid binaries.
- Reach other cells. In Kubernetes the NetworkPolicy admits traffic to cells only from gateway pods and pods labeled `chrome-cell.access/cdp: "true"`. With Compose each cell shares a network only with the gateway.
- Use the gateway. Requests from a cell's address get 403, token or not.

Without an exploit, a page has the same powers as in any browser, with two exceptions:

- A managed policy (`LoopbackNetworkBlockedForUrls`, `LocalNetworkBlockedForUrls`) blocks pages on public origins from loopback and local addresses, so a public page cannot probe the cell's own services. Chrome also refuses DevTools WebSockets that carry an `Origin` header, since the image does not pass `--remote-allow-origins`.
- Pages served from a private address are not covered. Chrome does not block private-to-loopback requests, whatever the policy says. Such a page can open the base image's file-manager socket on loopback (kclient, port 6900), which has no authentication and no Origin check, and read, write or delete any file the browser user can reach, the profile included. In Kubernetes the default egress policy keeps cells from loading pages on private addresses at all. With Compose, or when you allow LAN egress, this is open. See [Known gaps](#known-gaps).

The agent's CDP connection can do far more than a page can, and the gateway gives it only to token holders.

### What separates sessions

- In Kubernetes, ending a session deletes the cell's pod. The next session gets a new container and a new browser process. In an ephemeral pool `/config` is an `emptyDir` that goes with the pod, so nothing carries over. In a persistent pool the profile volume carries over by design, along with anything a compromised browser wrote into it.
- Persistent cells go only to acquires that name their pool or cell. An unscoped acquire never lands in someone's logins.
- With Compose, ending a session restarts Chrome and wipes its profile and `~/Downloads`, in the same container. Files outside the profile survive, including the crash-report database, the NSS certificate store (`/config/.pki`), and anything a compromised renderer wrote elsewhere. Compose isolates sessions less than Kubernetes does.
- Every socket of a session (agent CDP, live view, desktop) is closed when the session ends, on every gateway replica. A client that stops reading is cut about 2 seconds after the close. New sockets are attached only after a read from the source of truth confirms that the session still holds that exact pod.
- The desktop is served only while a cell is leased, so nobody can change an idle browser that the next session would inherit.

### What the gateway token protects

The token guards the API, agent connections, the live view, the desktop and DevTools. It does not guard:

- `/metrics`, `/healthz` and `/readyz`. Metrics reveal pool names and cell counts.
- The dashboard's static files at `/` and `/static/`. They contain no data. The dashboard asks for the token before it shows anything.
- The cells themselves. Anyone who can reach a cell's ports bypasses the gateway, the token, leases and locks. KasmVNC on 3000 and 3001 has no authentication, and neither does CDP on 9223. Only network policy (Kubernetes) or not publishing the ports (Compose) protects them.

The gateway serves plain HTTP. Put TLS in front of it whenever the token crosses a network you do not control.

## Why cell content opens in its own tab

The desktop (KasmVNC) and the DevTools frontend are pages that a cell serves, proxied through the gateway on the gateway's own origin. A cell runs Chrome without its sandbox, so whoever controls the cell controls what those pages contain. If the dashboard showed them in an iframe, they would share the dashboard's origin, and a script in them could read the gateway token from the dashboard's session storage.

So the dashboard never renders cell-served content. **Open desktop** and **Open DevTools** open new tabs with `noopener`: the tab gets its own, empty session storage and no handle back to the dashboard. Those pages authenticate with a ticket cookie instead of the token:

- `chrome_cell_ticket` is signed by the gateway (HMAC-SHA256, with a key derived from the token), bound to one zone, and valid for 12 hours.
- A desktop ticket works only on `/desktop/<cell>/` and only while the session it was issued for holds that cell. A DevTools ticket works only on `/v1/sessions/<id>/devtools/` for that session. Ticket-authenticated requests are confirmed against the source of truth at most every 2 seconds, so a ticket stops working within about 2 seconds of its session ending.
- A ticket is never accepted for `/v1` API calls, so a compromised desktop page cannot drive other sessions through the API.
- No `Cookie` header ever reaches a cell. The gateway strips `Set-Cookie` and `Service-Worker-Allowed` from every response a cell serves, and refuses service-worker script requests on these paths with 403, so cell content cannot plant cookies or install a service worker on the gateway's origin.

Path-scoped tickets still share one origin, which leaves one gap: see "One browser profile, one cell desktop" under [Known gaps](#known-gaps).

Serving cell content from a separate origin would remove the shared origin altogether. It is on the [roadmap](../README.md#roadmap), not built.

## Hardening that ships by default

Cell image:

- Chrome and the CDP forwarder run as the unprivileged user `abc`. Profile preparation runs as that user, never as root.
- `sudo` and `xterm` are purged, the desktop's right-click menu is empty, and the base image's known passwords (`abc`, `kasm-user`) are locked. The desktop has no terminal.
- `cron` is purged. `/defaults`, which the base image hands to the browser user, is rebuilt from a root-owned copy in the image on every start, before any root-run init step reads it. nginx's TLS key pair lives in a root-only directory outside `/config`.
- At start, 16 fixed paths under `/config` that root-run init steps write are checked without following links, and any symlink among them is removed. If one cannot be removed, the cell does not start. Everything else under `/config`, user data included, is left alone.
- `CHROME_PROFILE_DIR` must be a dedicated directory below `/config` (the pattern is in `launch-chrome`, and `/config/ssl` and `/config/Downloads` are refused), since the ephemeral reset deletes it. A `LAUNCH_URL` that starts with `-` is refused, so it cannot pass a switch.
- KasmVNC's raw WebSocket backend (6901) listens on loopback only. Its nginx front end on 3000 is the way in.
- Chrome's DevTools listens on loopback 9222. A forwarder exposes it on 9223, and Chrome refuses DevTools WebSockets that carry an `Origin`.
- A managed policy blocks pages on public origins from loopback and local addresses, and turns off the password manager, translation, address and card autofill, and the Privacy Sandbox prompt.
- `CHROME_FLAGS` cannot set the switches the cell owns. It is trimmed and split the way Chromium reads whitespace, then entries for `--user-data-dir`, `--remote-debugging-address`, `--remote-debugging-port`, `--remote-allow-origins` and `--no-sandbox` (and a bare `--`) are dropped with a log line.
- The base image is pinned by digest. Google's signing key is accepted only with the expected fingerprint. The build applies Debian security updates.

Cell pods in Kubernetes:

- seccomp `RuntimeDefault`.
- `allowPrivilegeEscalation: false`.
- All capabilities dropped, then only `CHOWN`, `SETUID`, `SETGID`, `DAC_OVERRIDE`, `FOWNER`, `KILL` and `NET_BIND_SERVICE` added back for the image's init. The pod meets the Pod Security `baseline` level, which the namespace enforces.
- No service account token mounted, and no service-link environment variables.
- NetworkPolicy `chrome-cell-cells`: ingress only on 9223 and 3000, only from the gateway and from pods labeled `chrome-cell.access/cdp: "true"`. Egress only to cluster DNS and public addresses.
- A PodDisruptionBudget that refuses evictions of Ready leased cells.

Gateway:

- Runs as uid 10001 with a read-only root filesystem, all capabilities dropped, no privilege escalation and seccomp `RuntimeDefault` (Pod Security `restricted`).
- Its Role allows only get, list, watch, patch and delete on pods in its namespace.
- A `GATEWAY_TOKEN` that is set but empty stops the gateway at startup, so a Secret that lost its value cannot silently turn auth off.
- The token is compared in constant time. It is never forwarded to a cell, never set as a cookie, never included in a URL the gateway returns, and never logged (the access log drops query strings).
- Requests from any of a cell's addresses are refused with 403, judged on the socket's peer address, never on forwarded headers. Every pod IP counts, IPv4-mapped IPv6 included. Until the gateway knows every cell address, it answers every route except `/healthz` and `/readyz` with 503 `not_ready`.
- A cell counts as ephemeral only if its pod is labeled `ephemeral` and mounts no PersistentVolumeClaim. Anything else is persistent and never handed to an unscoped acquire.
- Toward cells, the gateway rebuilds request headers. It never forwards `Authorization`, any `Cookie`, the token query parameter, `Referer`, or the client's `Origin` and `X-Forwarded-*` headers. Every response carries `Referrer-Policy: no-referrer`. `Set-Cookie` and `Service-Worker-Allowed` from cells are dropped.
- A WebSocket or unsafe request authenticated only by a ticket must carry an `Origin` equal to the gateway's own origin, so another site cannot use a visitor's cookie.
- Inputs are bounded: request bodies to 1 MiB, `metadata` to 16 KiB, names to 253 characters, held agent traffic to 10,000 messages or 64 MiB per connection, every upstream handshake to 10 seconds, and every socket close to about 2 seconds.
- Every client WebSocket is pinged every 30 seconds, so a dead client cannot keep a lease alive. An acquire whose client gives up while waiting leaves no lease behind.

Compose:

- The gateway's port is published on 127.0.0.1 only. `GATEWAY_BIND` changes that.
- Cells publish no ports, and each cell is on its own network that only the gateway joins.

## What still runs as root at start

The cell image is built on a base whose init steps run as root before anything drops to `abc`. Here is what root still does at each start, and which inputs it reads.

- `init-chrome-cell-harden` (ours, first): copies the image's root-owned defaults over `/defaults`, checks 16 fixed `/config` paths and removes any symlink among them, and generates nginx's TLS pair under `/etc/chrome-cell/tls/` if it is missing.
- `init-adduser`: reads `PUID` and `PGID`, and changes the owner of `/config` itself and `/defaults` itself (not their contents).
- `init-envfile`: reads files named by `FILE__*` environment variables. `init-device-perms` and `init-video` read only `/dev`.
- `init-nginx`: reads the rebuilt `/defaults/default.conf` and the environment (`CUSTOM_PORT`, `CUSTOM_HTTPS_PORT`, `SUBFOLDER`, `DISABLE_IPV6`, `PASSWORD`, `CUSTOM_USER`). It writes root-owned files under `/etc/nginx`, and an unused TLS pair under `/config/ssl` (symlink-checked) if none is there.
- `init-kasmvnc-config`: copies image files to a few of the 16 checked paths under `/config` if they are missing, appends one fixed line to `~/.bashrc`, and creates `~/.XDG`. It reads `~/.local/bin/pversion` only to compare it, and discards the result. `LC_ALL`, `NO_DECOR` and `NO_FULL` edit root-owned `/etc/xdg/openbox/rc.xml`.
- `init-mods*` and `init-custom-files`: act on `DOCKER_MODS`, `INSTALL_PACKAGES` and `/custom-cont-init.d`, which only whoever deploys the cell controls. `init-migrations` finds nothing to do.
- Services that stay root: nginx's master, which reads only root-owned files, and the base's Docker service, which sleeps unless the container is privileged. Every other service drops to `abc` first.

So the browser user can still influence root at start in two ways: the existence and type of those 16 paths, and the contents of `pversion`, which root only compares. A FIFO planted at one of the 16 paths might stall root's copy and hang that cell's start. This is untested, and it only affects the cell the browser user already controls.

## Knobs

### Chrome sandbox

`spec.cell.chromeSandbox: true` (or `CHROME_SANDBOX=1` on a plain container) turns Chrome's own sandbox on. Renderer processes then run in their own namespaces with a seccomp filter of Chrome's, which contains most renderer exploits inside the renderer.

The cost: Chrome's sandbox creates user namespaces, which the container runtime's default seccomp profile blocks. Sandboxed cells therefore run with seccomp `Unconfined`. That needs:

- A namespace at Pod Security level `privileged`. The shipped `chrome-cell` namespace enforces `baseline` and rejects these pods until you relabel it (see [operations.md](operations.md#a-sandboxed-pool-creates-no-cells)).
- Nodes that allow unprivileged user namespaces. Some distributions, including some Ubuntu 24.04 setups, block them by default through AppArmor.

So you trade the container's syscall filter for Chrome's. Which is safer depends on your threat. For untrusted pages, Chrome's sandbox is the layer Chrome is designed around. With Docker, `--security-opt seccomp=unconfined` is the equivalent.

### Runtime class

`spec.cell.runtimeClassName` runs the cells under another container runtime, such as gVisor or Kata Containers, which puts a separate kernel or VM boundary around each cell. The operator passes the name through to the pod. This repository does not test the cell image under either runtime.

### Egress policy

The shipped NetworkPolicy lets cells resolve names through `kube-dns` and connect to public addresses only. Private, loopback, link-local (including 169.254.169.254) and CGNAT ranges and IPv6 ULA are blocked. These exceptions assume your cluster uses private ranges. If pod or Service CIDRs, node addresses or internal endpoints are public IPv4 or global IPv6, add them to the policy's `except` lists ([`k8s/homelab/cells-cluster-cidrs.yaml`](../k8s/homelab/cells-cluster-cidrs.yaml) is an example). Standard NetworkPolicy does not restrict traffic from a pod to its own node. If your agents must browse sites on your LAN, open only that range in an overlay. That also exposes your nodes on that range to every page the cells load, and lets pages served from that range reach the cell's file-manager socket. [kubernetes.md](kubernetes.md#cell-egress) has the details and [`k8s/homelab/cells-lan-egress.yaml`](../k8s/homelab/cells-lan-egress.yaml) an example.

Compose applies no egress restriction.

### Direct access label

Pods labeled `chrome-cell.access/cdp: "true"` in the `chrome-cell` namespace can reach every cell's CDP and desktop ports with no authentication. Treat that label as equivalent to the gateway token, and restrict who can create pods in the namespace.

## Known gaps

- A page served from a private address can reach the base image's file-manager socket (kclient, port 6900 on every interface) and read, write or delete the browser user's files. Chrome's local-network policies do not cover private-to-loopback requests. Closing it needs an Origin check or authentication in front of kclient, which means forking base image files. The default Kubernetes egress policy keeps cells off private addresses. Compose, and clusters with LAN egress, are exposed.
- nginx on 3000 and 3001 has no authentication. The NetworkPolicy, which admits only 9223 and 3000 from the gateway, is what protects it in Kubernetes.
- The KasmVNC base image is no longer rebuilt upstream. KasmVNC is frozen at 1.3.3. The image applies Debian's updates, but KasmVNC itself gets no fixes.
- **One browser profile, one cell desktop.** Every cell desktop and DevTools frontend is served from the gateway's own origin. A desktop ticket is scoped by path (`/desktop/<cell>/`), not by origin. So a page running in one cell's desktop, opened in your browser, can send requests to another cell's desktop path (`/desktop/<other>/…`). If the same browser also holds a ticket for that other desktop, the browser attaches it, and the request carries the gateway's own `Origin`, so the gateway cannot tell it apart from your own use of that desktop. `Referer` and fetch-metadata headers cannot separate the two tabs either. Until cell content is served from a separate origin per session (on the [roadmap](../README.md#roadmap)), open at most one cell desktop at a time per browser profile, for example a separate profile or a private window for each cell. Without `GATEWAY_TOKEN`, the gateway trusts every request that reaches it, including requests that cell pages make from your browser to the API. Run tokenless only where everything that can reach the gateway is trusted.
- Chrome and Chromium versions follow the Debian and Google repositories at build time. Rebuilding the same commit can produce a different browser.
- There is one gateway-wide token. Embedding the live view in another app puts that token in the browser of everyone who loads it.
- The dashboard sends no `X-Frame-Options` or `frame-ancestors` header, so other sites can frame it.
- Without `PUBLIC_URL`, the gateway builds the URLs it returns from `X-Forwarded-Proto` and `X-Forwarded-Host` as the client sent them. Behind a proxy, set `PUBLIC_URL`.
- The desktop ignores the lock. A person on the desktop can act while the agent drives.
- With Compose, cell egress is open.
- A client that disconnects after its `POST /v1/sessions` response has left the gateway leaves a session nobody knows about. It lives until its TTL runs out, and forever with `ttlSeconds: 0`.
- If a lease write's outcome is unknown and the API server commits it more than about 42 seconds later, the orphaned lease stays until its TTL runs out (forever with TTL 0). This needs an API server that commits a write half a minute after the client gave up.
- Between a release and the old pod's exit, other gateway replicas' sockets can still reach the old browser for a few seconds. No session owns that browser any more and it is never leased again.
- An eviction of an idle cell that the API server has already admitted can race a lease written in the same instant. The window is the eviction handler's own time between reading the pod and deleting it. If it hits, that session loses its cell.
- The egress policy's exceptions cover private ranges only. A cluster with public IPv4 or global IPv6 pod or Service CIDRs must add them ([Egress policy](#egress-policy)). NetworkPolicy does not restrict traffic from a pod to its own node.
