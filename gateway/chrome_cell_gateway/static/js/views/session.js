// One session: live view, control, desktop, details, connect snippets, release.

import { api, overviewHref, sessionHref, withToken } from "../api.js";
import { copyButton, h } from "../dom.js";
import { Poller } from "../poller.js";
import { clockTime, startTicker } from "../time.js";
import { getToken } from "../token.js";
import { confirmAction } from "./dialogs.js";
import { LiveView, controlPanel } from "./live-view.js";
import { openCellFromButton } from "./open-cell.js";

export function mountSession(root, sessionId, { navigate }) {
  const live = new LiveView(sessionId);
  let cell = null; // the Cell, for its profile kind; read once
  let cellWatch = null; // follows the cell after the session ended
  let destroyed = false;

  const back = h("a", { href: overviewHref(), class: "back-link" }, "All cells");
  back.addEventListener("click", (event) => {
    event.preventDefault();
    navigate(overviewHref());
  });
  const heading = h("h1", { class: "session-heading" }, h("span", { class: "mono" }, sessionId.split(".")[0]));
  // Only the exceptional state earns a header badge; the control panel always names the driver.
  const lockBadge = h("span", { class: "badge badge-human", hidden: true }, "Human in control");
  const releaseButton = h("button", { type: "button", class: "btn btn-danger-quiet" }, "Release session");
  releaseButton.addEventListener("click", release);

  // Cell-served pages (KasmVNC, the DevTools frontend) are untrusted: Chrome runs without its
  // sandbox. They open in noopener tabs, never inside this document, so they get a fresh
  // sessionStorage (no token) and no handle back to the dashboard.
  const desktopLink = externalLink("Open desktop", "The whole remote browser, in a new tab");
  const devtoolsLink = externalLink("Open DevTools", "Chrome DevTools for the page in view, in a new tab");
  // window.open after an await loses the click's user activation in some browsers, so the
  // DevTools URL is fetched ahead of the click and refreshed whenever the link is about to be used.
  devtoolsLink.addEventListener("pointerenter", refreshDevtools);
  devtoolsLink.addEventListener("focus", refreshDevtools);
  const viewerHint = h(
    "p",
    { class: "hint viewer-hint" },
    "The desktop shows what the page view cannot: file pickers, browser menus, other tabs. Input there ignores who is in control, so take control first; the page view does not follow tab switches made there.",
  );

  const pasteArea = h("textarea", {
    id: "paste-text",
    class: "input paste-input",
    rows: "3",
    spellcheck: "false",
    placeholder: "Text to type into the focused field",
  });
  const pasteButton = h("button", { type: "submit", class: "btn" }, "Type into page");
  const pasteForm = h(
    "form",
    { class: "paste" },
    h("label", { class: "field-label", for: "paste-text" }, "Paste text"),
    pasteArea,
    h("div", { class: "row" }, pasteButton, h("span", { class: "hint" }, "Ctrl/⌘+V on the page works too.")),
  );
  pasteForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (live.type(pasteArea.value)) {
      pasteArea.value = "";
      live.focus();
    }
  });

  const details = h("dl", { class: "details" });
  const metadata = h("dl", { class: "details" });
  const metadataSection = section("Metadata", metadata);
  const connect = h("div", { class: "connect" });

  const sidebar = h(
    "aside",
    { class: "sidebar" },
    controlPanel(live),
    pasteForm,
    section("Session", details),
    metadataSection,
    section("Connect an agent", connect),
  );
  const main = h(
    "main",
    { class: "session-layout" },
    h(
      "section",
      { class: "viewer-pane", "aria-label": "Live view" },
      h(
        "div",
        { class: "viewer-head" },
        viewerHint,
        h("div", { class: "viewer-actions" }, desktopLink, devtoolsLink),
      ),
      h("div", { class: "viewer-body" }, live.element),
    ),
    sidebar,
  );
  const page = h(
    "div",
    { class: "page page-session" },
    h(
      "header",
      { class: "topbar" },
      back,
      h("span", { class: "topbar-sep", "aria-hidden": "true" }, "/"),
      heading,
      lockBadge,
      h("span", { class: "spacer" }),
      releaseButton,
    ),
    main,
  );
  root.replaceChildren(page);

  const unsubscribe = live.subscribe(render);
  render();
  load();

  async function load() {
    try {
      live.setSession(await api.session(sessionId));
    } catch (error) {
      if (error.status === 404) live.onState("ended");
      return;
    }
    refreshDevtools();
    try {
      cell = await api.cell(live.session.cell);
      renderDetails();
    } catch {
      // The cell only adds its profile kind; the details render without it.
    }
  }

  async function refreshDevtools() {
    if (!live.session) return;
    try {
      const targets = await api.targets(sessionId);
      const target = targets.find((t) => t.type === "page" && t.devtoolsFrontendUrl);
      setLink(devtoolsLink, target ? withToken(target.devtoolsFrontendUrl) : "", "The browser has no open page.");
    } catch (error) {
      setLink(devtoolsLink, "", `DevTools unavailable: ${error.message}`);
    }
  }

  function render() {
    if (destroyed) return;
    const session = live.session;
    if (live.state === "ended") return renderEnded();
    const human = session?.lock === "human";
    lockBadge.hidden = !human;
    releaseButton.disabled = !session;
    document.title = `${session?.cell ?? sessionId} · chrome-cell`;
    pasteButton.disabled = !live.humanDriving;
    setLink(desktopLink, session ? withToken(session.desktopUrl) : "", "Waiting for the session…");
    renderDetails();
    renderConnect();
  }

  function renderDetails() {
    const session = live.session;
    if (!session) return;
    heading.replaceChildren(
      h("span", { class: "mono" }, session.cell),
      h("span", { class: "muted" }, ` in ${session.pool || "(no pool)"}`),
    );
    details.replaceChildren(
      ...row("Holder", session.holder || h("span", { class: "muted" }, "none given")),
      ...row(
        "Running for",
        h("span", { class: "num", "data-since": session.createdAt, title: `since ${clockTime(session.createdAt)}` }),
      ),
      ...row(
        "Expires in",
        session.expiresAt
          ? h("span", { class: "num", "data-until": session.expiresAt, title: `at ${clockTime(session.expiresAt)}` })
          : "never (ttl 0)",
      ),
      ...row(
        "TTL",
        session.ttlSeconds
          ? `${session.ttlSeconds}s, renewed while an agent is attached or a human holds control here`
          : "none",
      ),
      ...(cell?.profile ? row("Profile", profileText(cell.profile)) : []),
      ...row("Session ID", h("span", { class: "mono wrap" }, session.id)),
    );
    const entries = Object.entries(session.metadata ?? {});
    metadataSection.hidden = entries.length === 0;
    metadata.replaceChildren(...entries.flatMap(([key, value]) => row(key, h("span", { class: "wrap" }, value))));
    startTicker(details);
  }

  let connectFor = "";
  function renderConnect() {
    const session = live.session;
    if (!session) return;
    const key = `${session.cdpUrl}|${Boolean(getToken())}`;
    if (key === connectFor) return; // keep the selected snippet tab across session updates
    connectFor = key;
    const snippets = connectSnippets(session.cdpUrl, Boolean(getToken()));
    const code = h("pre", { class: "code" }, h("code", {}, snippets[0].code));
    let selected = snippets[0];
    const select = h(
      "select",
      { class: "input input-small", "aria-label": "Client library" },
      snippets.map((snippet, index) => h("option", { value: String(index) }, snippet.label)),
    );
    select.addEventListener("change", () => {
      selected = snippets[Number(select.value)];
      code.firstChild.textContent = selected.code;
    });
    connect.replaceChildren(
      h("label", { class: "field-label", for: "cdp-url" }, "CDP URL"),
      h(
        "div",
        { class: "copy-row" },
        h("input", { id: "cdp-url", class: "input mono", readonly: true, value: session.cdpUrl }),
        copyButton("Copy", () => session.cdpUrl, { "aria-label": "Copy CDP URL" }),
      ),
      h("div", { class: "row snippet-head" }, select, copyButton("Copy snippet", () => selected.code)),
      code,
    );
  }

  function renderEnded() {
    document.title = "Session ended · chrome-cell";
    lockBadge.hidden = true;
    releaseButton.hidden = true;
    const cellName = live.session?.cell ?? sessionId.split(".")[0];
    const status = h("p", { class: "muted", role: "status" }, "Checking the cell…");
    const next = h("span", { class: "contents" });
    const panel = h(
      "main",
      { class: "ended" },
      h(
        "div",
        { class: "ended-panel" },
        h("h2", {}, "This session has ended"),
        h(
          "p",
          {},
          "It was released, expired, or its cell went away. Agents connected to it were disconnected.",
        ),
        status,
        h(
          "div",
          { class: "row" },
          h("a", { href: overviewHref(), class: "btn btn-primary", onclick: goBack }, "Back to all cells"),
          next,
        ),
      ),
    );
    main.replaceWith(panel);
    live.destroy();
    unsubscribe();
    // Follow the cell until it settles: a released cell recycles (unready), then comes back idle.
    cellWatch = new Poller(() => describeCell(cellName, status, next));
    cellWatch.start();
  }

  async function describeCell(name, status, next) {
    let current;
    try {
      current = await api.cell(name);
    } catch (error) {
      if (error.status !== 404) throw error;
      // Ephemeral pools replace a released cell with a fresh one under the next free name.
      status.textContent = `Cell ${name} was recycled; its pool brings up a fresh cell under a new name.`;
      return cellWatch.stop();
    }
    if (current.state === "idle") {
      status.textContent = `Cell ${name} was recycled and is idle again.`;
      const open = h("button", { type: "button", class: "btn" }, `Open ${name} by hand`);
      open.addEventListener("click", () =>
        openCellFromButton(open, name, navigate, (message) => (status.textContent = message)),
      );
      next.replaceChildren(open);
      return cellWatch.stop();
    }
    if (current.state === "leased" && current.session) {
      const holder = current.session.holder || "an unnamed client";
      status.textContent = `Cell ${name} is in a new session, held by ${holder}.`;
      const href = sessionHref(current.session.id);
      const link = h("a", { href, class: "btn" }, "Open the new session");
      link.addEventListener("click", (event) => {
        event.preventDefault();
        navigate(href);
      });
      next.replaceChildren(link);
      return cellWatch.stop();
    }
    status.textContent =
      current.state === "unready"
        ? `Cell ${name} is recycling: its browser restarts (in Kubernetes, the pod is replaced). This takes a few seconds.`
        : `Cell ${name} is ${current.state}.`;
    next.replaceChildren();
  }

  function goBack(event) {
    event.preventDefault();
    navigate(overviewHref());
  }

  async function release() {
    const session = live.session;
    const body = h(
      "p",
      {},
      `Connected agents are disconnected and ${session.cell} is recycled: its browser restarts (in Kubernetes, the pod is replaced) and open tabs are lost. `,
      cell?.profile === "persistent"
        ? "Its persistent profile, logins included, is kept."
        : cell?.profile === "ephemeral"
          ? "Its profile is wiped."
          : "The profile survives only on pools with a persistent profile.",
    );
    const confirmed = await confirmAction({
      title: "Release this session?",
      body,
      confirmLabel: "Release session",
      danger: true,
    });
    if (!confirmed) return;
    releaseButton.disabled = true;
    releaseButton.textContent = "Releasing…";
    try {
      await api.release(sessionId);
    } catch (error) {
      if (error.status !== 404) {
        releaseButton.disabled = false;
        releaseButton.textContent = "Release session";
        live.update({ error: `Release failed: ${error.message}` });
        return;
      }
    }
    live.onState("ended");
  }

  return {
    destroy() {
      destroyed = true;
      cellWatch?.stop();
      unsubscribe();
      live.destroy();
    },
  };
}

/** A link that opens `href` in a new tab with no opener and no referrer; inert until it has a
 * URL (see setLink). */
function externalLink(label, title) {
  return h(
    "a",
    {
      class: "btn btn-small",
      target: "_blank",
      rel: "noopener noreferrer",
      title,
      "data-title": title,
      "aria-disabled": "true",
    },
    label,
  );
}

/** Points an external link at `href`, or disables it with `reason` as its tooltip. */
function setLink(link, href, reason) {
  if (href) {
    if (link.getAttribute("href") !== href) link.setAttribute("href", href);
    link.removeAttribute("aria-disabled");
  } else {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
  }
  link.title = href ? link.dataset.title : reason;
}

function profileText(profile) {
  return profile === "persistent" ? "persistent: logins outlive sessions" : "ephemeral: wiped on release";
}

function section(title, content) {
  return h("section", { class: "side-section" }, h("h2", { class: "side-title" }, title), content);
}

function row(term, value) {
  return [h("dt", {}, term), h("dd", {}, value)];
}

function connectSnippets(cdpUrl, withAuth) {
  const url = JSON.stringify(cdpUrl);
  return [
    {
      label: "Playwright (Python)",
      code: withAuth
        ? `import os
from playwright.async_api import async_playwright

async with async_playwright() as p:
    browser = await p.chromium.connect_over_cdp(
        ${url},
        headers={"Authorization": f"Bearer {os.environ['GATEWAY_TOKEN']}"},
    )
    page = browser.contexts[0].pages[0]`
        : `from playwright.async_api import async_playwright

async with async_playwright() as p:
    browser = await p.chromium.connect_over_cdp(${url})
    page = browser.contexts[0].pages[0]`,
    },
    {
      label: "Playwright (Node)",
      code: withAuth
        ? `import { chromium } from "playwright";

const browser = await chromium.connectOverCDP(${url}, {
  headers: { Authorization: \`Bearer \${process.env.GATEWAY_TOKEN}\` },
});
const page = browser.contexts()[0].pages()[0];`
        : `import { chromium } from "playwright";

const browser = await chromium.connectOverCDP(${url});
const page = browser.contexts()[0].pages()[0];`,
    },
    {
      label: "Puppeteer",
      code: withAuth
        ? `import puppeteer from "puppeteer-core";

const browser = await puppeteer.connect({
  browserWSEndpoint: ${url},
  headers: { Authorization: \`Bearer \${process.env.GATEWAY_TOKEN}\` },
});
const [page] = await browser.pages();`
        : `import puppeteer from "puppeteer-core";

const browser = await puppeteer.connect({ browserWSEndpoint: ${url} });
const [page] = await browser.pages();`,
    },
  ];
}
