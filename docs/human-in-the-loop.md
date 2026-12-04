# Human in the loop

The gateway serves a dashboard at its root URL. It needs no build step and no other service. With a token set, open it once as `http://<gateway>/?token=<token>`, or enter the token when it asks. The dashboard keeps the token in the tab's session storage and removes it from the address bar.

## Dashboard tour

### Overview

![The overview: filters by state, pool default with two leased cells showing live thumbnails, one idle cell with an Open button and one unready cell](assets/dashboard-overview.png)

- Filters at the top count cells by state: Idle, Leased, Human control, Unready.
- Cells are grouped by pool. A leased cell is a card with a live thumbnail, its holder and the session's age. A card under human control has an orange frame.
- Idle and unready cells are small chips. An idle chip has an **Open** button (see [Opening a cell by hand](#opening-a-cell-by-hand)).
- Cells with a persistent profile carry a **Persistent** badge: whatever a session leaves in them, logins included, stays for the next one.
- The list refreshes every 2 seconds while the tab is visible. At most 8 thumbnails stream at once, and all of them stop while the tab is hidden.

Click a card to open its session.

### Session view

![The session view: the live page with an orange frame under human control, Open desktop and Open DevTools buttons above it, a control panel with Hand back to agent, a paste box, session details and connection snippets](assets/dashboard-session.png)

- The large area is the page view: the session's page as a live JPEG stream.
- **Open desktop** opens the whole browser through KasmVNC in a new tab. **Open DevTools** opens Chrome DevTools for the page in view in a new tab.
- The control panel names who drives and has the **Take control** or **Hand back to agent** button.
- **Paste text** types text into the focused field in the page.
- **Session** lists the holder, age, time to expiry, TTL, id and the cell's profile kind. **Metadata** shows the session's metadata.
- **Connect an agent** has the session's CDP URL and copyable snippets for several clients.
- **Release session** ends the session and recycles the cell, after a confirmation. Agents connected to it are disconnected.

The session's `liveUrl` from the API (`http://<gateway>/?session=<id>`) opens this view directly. An agent can print it when it wants a person to look.

## Take control and hand back

**Take control** sets the session's lock to `human` with holder `dashboard` (the same as `PUT /v1/sessions/{id}/lock`). From then on:

- The gateway holds the agent's messages to the browser, in order. The agent's pending calls wait.
- Your clicks, wheel, keys and drags in the page view reach the page.
- While the page view has keyboard focus, every key goes to the page. Shift+Esc gives the keyboard back to the dashboard.
- On a Mac, ⌘ is sent as Ctrl, because the remote browser runs on Linux. Ctrl+V or ⌘+V types your local clipboard into the page.
- The session's lease is renewed while you hold control with the view open.

**Hand back to agent** sets the lock to `agent` (`DELETE /v1/sessions/{id}/lock`). The held messages go to the browser, and the agent continues where it stopped.

Agents can request this themselves: take the lock over the API, print `liveUrl`, and wait for the lock to return to `agent`. [`examples/python/session_handoff.py`](../examples/python/session_handoff.py) does exactly that. What the agent experiences meanwhile is described in [connecting.md](connecting.md#what-the-agent-sees-during-human-control).

## Page view and desktop

The page view is a CDP screencast: JPEG frames at quality 60, at most 1920×1080, from one page of the browser. Each viewer gets only the newest frame, so a slow connection skips frames instead of falling behind. Input you send while the agent holds the lock is dropped.

The page view shows the most recently created tab. When that tab closes, it moves to another open page. It does not follow you when you switch between existing tabs, because CDP reports no event for that. It also has no address bar.

The desktop is the cell's KasmVNC desktop, proxied by the gateway at `desktopUrl` (`/desktop/<cell>/`). It shows the whole browser window: the address bar, every tab, file pickers, permission prompts and other native dialogs. It has no terminal and no app menu. Use it when the page view is not enough.

Three rules apply to the desktop:

- It is served only while the cell is leased. An idle cell's desktop answers 409 `cell_not_leased`, so nobody can change a browser that the next session would inherit. Lease the cell first (the **Open** button does that).
- It ignores the lock. Anyone on the desktop can type and click while the agent drives. Take control before you use it.
- It opens in its own tab, never inside the dashboard. A cell runs Chrome without its sandbox by default, so the pages a cell serves are untrusted. [security.md](security.md#why-cell-content-opens-in-its-own-tab) explains why.

When the session ends, the gateway closes every desktop connection to that cell.

## Opening a cell by hand

The **Open** button on an idle cell leases it for you: `POST /v1/sessions` with `{"cell": "<name>", "lock": "human", "holder": "dashboard"}`. The session starts under human control, so no agent can drive it, and the dashboard opens it.

Use it to log in to a site on a persistent profile:

1. In Kubernetes, create a pool with `spec.cell.profile` (see [kubernetes.md](kubernetes.md#persistent-profiles)).
2. Open an idle cell of that pool from the dashboard.
3. Click **Open desktop**, type the site's address in Chrome's address bar and log in.
4. Click **Release session**. The pod is deleted and recreated under the same name, and the new pod mounts the same profile volume. Chrome saves its cookies when the pod shuts down.

The next session on that cell starts logged in. Agents reach it only by asking for that pool or cell by name. Cells in a pool do not share a profile: log in on each cell that needs it.

The session uses the gateway's default TTL. It stays alive while you hold control with the view open. If you hand back with no agent attached, the dashboard shows the time left before it expires.

With Compose, every cell runs with `CHROME_EPHEMERAL_PROFILE=1`, and a release restarts the browser on an empty profile, so a login does not survive the session. To keep one, override the cell's environment with `CHROME_EPHEMERAL_PROFILE: "0"` and mount a volume at `/config`. The cell image supports that combination, but the Compose file does not ship it and the e2e suite does not test it.

## Embedding the live view

Any app can show a session in an iframe. Add `embed=1` to the session's `liveUrl`:

```html
<iframe src="http://gateway:8080/?session=SESSION_ID&embed=1"
        width="1280" height="800"></iframe>
```

The embed view has only the live page and a compact **Take control** / **Hand back** control. It talks to the gateway over the REST API and the cast WebSocket, and renders nothing a cell serves.

With a token, add `&token=<token>` to the iframe URL. The page stores it in the iframe's session storage and removes it from the URL. It sends the token as a bearer header for REST calls and as `?token=` on the cast WebSocket. No cookie is involved.

Know what this means before you ship it:

- The token in the iframe URL is the gateway-wide token. Anyone who can load your page can read it and use every session on the gateway. There are no per-user tokens.
- The gateway sends no `X-Frame-Options` or `frame-ancestors` header, so any site can frame the dashboard.

To build your own viewer instead, use the cast WebSocket directly. Its protocol is in the [API reference](reference/api.md#cast-protocol).

### Linking to the desktop and DevTools

Never show the desktop or DevTools inside a page served from the gateway's own origin: a script in them could reach whatever that page holds, the token included. From your own app, open them in a new tab with `rel="noopener"`, the way the dashboard does. A cross-site iframe works only over https (the ticket is then `SameSite=None; Secure`) and in browsers that send third-party cookies.

Both load their own scripts and open their own WebSockets, which cannot carry a header. Open them with the token in the query string:

- Desktop: `<desktopUrl>?token=<token>`. The slashless form `/desktop/<cell>?token=<token>` works too and lands on `/desktop/<cell>/`.
- DevTools: `<devtoolsFrontendUrl>&token=<token>` (`devtoolsFrontendUrl` from `GET /v1/sessions/{id}/json/list` already has a `?ws=` parameter).

The gateway answers with a 303 redirect to the same URL without the token, and sets a ticket cookie, `chrome_cell_ticket`. The ticket is not the token. It is signed by the gateway, valid for 12 hours, and bound to one zone:

- A desktop ticket has `Path=/desktop/<cell>/` and works only while the session it was issued for still holds that cell. The gateway confirms this against the source of truth at most every 2 seconds, so a ticket stops working within about 2 seconds of its session ending.
- A DevTools ticket has `Path=/v1/sessions/<id>/devtools/` and works only for that session, with the same check.

Other rules:

- The cookie is `HttpOnly`. Over https it is `SameSite=None; Secure`, over plain http `SameSite=Lax`.
- A WebSocket or non-GET request that carries only the ticket must have an `Origin` equal to the gateway's own origin. Behind a proxy, set `PUBLIC_URL` so the gateway knows that origin (see [kubernetes.md](kubernetes.md#ingress-or-a-load-balancer)).
- Tickets are never accepted for `/v1` API calls.
- No `Cookie` header is ever forwarded to a cell. The gateway strips `Set-Cookie` and `Service-Worker-Allowed` from everything a cell serves, and refuses service-worker script requests on these paths with 403. KasmVNC or DevTools settings that rely on cookies do not persist.
- Without a token on the gateway there is no ticket and no auth. The gateway then trusts every request that reaches it, including requests that cell pages make from your browser to the API.

Open each cell's desktop in its own browser profile or private window. Tickets are scoped by path, not by origin, so a page in one cell's desktop tab could send requests to another cell's desktop that the same browser holds a ticket for. [security.md](security.md#known-gaps) explains the details.

## DevTools through the gateway

**Open DevTools** opens Chrome's own DevTools frontend for the page in view, served from the cell through the gateway. You can also find it yourself: `GET /v1/sessions/{id}/json/list` lists the browser's targets, and each target's `devtoolsFrontendUrl` points at `/v1/sessions/{id}/devtools/inspector.html?ws=...` on the gateway.

The DevTools connection is an agent connection as far as the gateway is concerned:

- It renews the session's lease while it is open.
- It is paused while a human holds the lock. DevTools stops responding when you take control and resumes when you hand back.
