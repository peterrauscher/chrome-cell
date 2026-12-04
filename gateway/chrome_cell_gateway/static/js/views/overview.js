// The pool at a glance: every cell grouped by pool, live thumbnails for sessions, counts and
// filters by state and pool. Polls GET /v1/cells; DOM nodes are reused per cell between polls
// so thumbnails keep their canvas and socket.

import { api, sessionHref } from "../api.js";
import { h, syncChildren } from "../dom.js";
import { Poller } from "../poller.js";
import { ThumbnailScheduler } from "../thumbnails.js";
import { clockTime, startTicker } from "../time.js";
import { openCellFromButton } from "./open-cell.js";

const FILTERS = [
  { id: "all", label: "All", test: () => true },
  { id: "idle", label: "Idle", test: (cell) => cell.state === "idle" },
  { id: "leased", label: "Leased", test: (cell) => cell.state === "leased" },
  { id: "human", label: "Human control", test: (cell) => cell.session?.lock === "human" },
  { id: "unready", label: "Unready", test: (cell) => cell.state === "unready" },
];
const STATE_LABELS = { idle: "Idle", leased: "Leased", unready: "Unready" };

export function mountOverview(root, { navigate }) {
  const params = new URLSearchParams(location.search);
  const filter = {
    state: FILTERS.some((f) => f.id === params.get("state")) ? params.get("state") : "all",
    pool: params.get("pool") ?? "",
  };
  let cells = null;
  let error = null;
  let retryDelay = 0;
  let updatedAt = "";
  const thumbs = new ThumbnailScheduler();
  const views = new Map(); // cell name → { kind, element, update(cell) }
  const poolSections = new Map(); // pool → { element, summary, grid, list }

  const status = h("p", { class: "gateway-status", role: "status" });
  const filterButtons = new Map(
    FILTERS.map((f) => {
      const button = h(
        "button",
        { type: "button", class: "filter", "data-filter": f.id, "aria-pressed": "false" },
        f.id === "all" ? null : h("span", { class: "dot", "aria-hidden": "true" }),
        f.label,
        h("span", { class: "filter-count num" }, "0"),
      );
      button.addEventListener("click", () => setFilter({ state: f.id }));
      return [f.id, button];
    }),
  );
  const filterBar = h(
    "div",
    { class: "filters", role: "group", "aria-label": "Filter by state" },
    ...filterButtons.values(),
  );
  const poolSelect = h("select", { id: "pool-filter", class: "input input-small" });
  poolSelect.addEventListener("change", () => setFilter({ pool: poolSelect.value }));
  const poolField = h(
    "div",
    { class: "pool-field" },
    h("label", { class: "field-label-inline", for: "pool-filter" }, "Pool"),
    poolSelect,
  );
  const notice = h("p", { class: "notice", role: "alert", hidden: true });
  const content = h("div", { class: "overview-content" });
  // Filters mean nothing until the first cell list arrived.
  const toolbar = h("div", { class: "toolbar", hidden: true }, filterBar, poolField);
  root.replaceChildren(
    h(
      "div",
      { class: "page page-overview" },
      h(
        "header",
        { class: "topbar" },
        h("h1", { class: "brand" }, "chrome-cell"),
        h("span", { class: "spacer" }),
        status,
      ),
      toolbar,
      notice,
      h("main", { class: "overview-main" }, content),
    ),
  );
  document.title = "Cells · chrome-cell";

  const poller = new Poller(refresh, {
    onRetry(err, delay) {
      error = err;
      retryDelay = delay;
      render();
    },
  });
  poller.start();
  render();

  async function refresh() {
    cells = await api.cells();
    error = null;
    updatedAt = new Date().toISOString();
    render();
  }

  function setFilter(change) {
    Object.assign(filter, change);
    const url = new URL(location.href);
    for (const [key, value] of Object.entries({ state: filter.state === "all" ? "" : filter.state, pool: filter.pool })) {
      if (value) url.searchParams.set(key, value);
      else url.searchParams.delete(key);
    }
    history.replaceState(history.state, "", url);
    render();
  }

  function showNotice(message) {
    notice.textContent = message;
    notice.hidden = false;
  }

  function render() {
    renderStatus();
    toolbar.hidden = !cells;
    if (!cells) return renderPlaceholder();
    const pools = [...new Set(cells.map((cell) => cell.pool))];
    if (filter.pool && !pools.includes(filter.pool)) filter.pool = "";
    renderPoolSelect(pools);
    const inPool = cells.filter((cell) => !filter.pool || cell.pool === filter.pool);
    renderFilterBar(inPool);
    const test = FILTERS.find((f) => f.id === filter.state).test;
    const shown = inPool.filter(test);
    if (cells.length === 0) return renderEmpty(noCells());
    if (shown.length === 0) return renderEmpty(noMatches());
    renderPools(shown, inPool);
  }

  function renderStatus() {
    let text;
    if (!error) {
      text = cells ? `Live · ${cells.length} ${cells.length === 1 ? "cell" : "cells"}` : "Connecting…";
    } else {
      const problem =
        error.status === 0 ? "Gateway unreachable" : error.status === 401 ? "Token required" : error.message;
      const stale = cells && updatedAt ? ` · showing data from ${clockTime(updatedAt)}` : "";
      text = `${problem}${stale} · retrying in ${Math.round(retryDelay / 1000)}s`;
    }
    status.dataset.tone = error ? "warn" : "ok";
    if (status.textContent !== text) status.textContent = text;
  }

  function renderPlaceholder() {
    if (!error) return renderEmpty(h("p", { class: "muted" }, "Loading cells…"));
    if (error.status === 401) {
      return renderEmpty(emptyState("Token required", "This gateway is protected. Enter its token to see the cells."));
    }
    if (error.code === "not_ready") {
      return renderEmpty(emptyState("The gateway is starting", "Its cell store has not synced yet. This page refreshes on its own."));
    }
    const retry = h("button", { type: "button", class: "btn" }, "Retry now");
    retry.addEventListener("click", () => poller.now());
    return renderEmpty(
      emptyState(
        error.status === 0 ? "Cannot reach the gateway" : "The gateway returned an error",
        error.status === 0 ? "Check that it is running and reachable from this browser." : `${error.message} (${error.code})`,
        retry,
      ),
    );
  }

  /** Shows a placeholder instead of the pools; re-rendering the same one keeps its DOM (and
   * the focus on its button). */
  function renderEmpty(node) {
    const key = node.textContent;
    if (content.dataset.empty === key) return;
    content.dataset.empty = key;
    clearCells();
    content.replaceChildren(node);
  }

  function noCells() {
    return emptyState(
      "No cells yet",
      "In Kubernetes, create a BrowserPool; with Docker Compose, list the cells in CELLS. They appear here as soon as the gateway sees them.",
    );
  }

  function noMatches() {
    const clear = h("button", { type: "button", class: "btn" }, "Show all cells");
    clear.addEventListener("click", () => setFilter({ state: "all", pool: "" }));
    return emptyState("No cells match these filters", "", clear);
  }

  function renderPoolSelect(pools) {
    poolField.hidden = pools.length < 2;
    const key = pools.join("\n");
    if (poolSelect.dataset.key !== key) {
      poolSelect.dataset.key = key;
      poolSelect.replaceChildren(
        h("option", { value: "" }, "All pools"),
        ...pools.map((pool) => h("option", { value: pool }, pool || "(no pool)")),
      );
    }
    poolSelect.value = filter.pool;
  }

  function renderFilterBar(inPool) {
    for (const f of FILTERS) {
      const button = filterButtons.get(f.id);
      button.setAttribute("aria-pressed", String(filter.state === f.id));
      button.querySelector(".filter-count").textContent = String(inPool.filter(f.test).length);
    }
  }

  function renderPools(shown, inPool) {
    const byPool = Map.groupBy(shown, (cell) => cell.pool);
    const seen = new Set();
    const sections = [];
    for (const [pool, poolCells] of byPool) {
      const section = poolSection(pool);
      section.summary.textContent = poolSummary(inPool.filter((cell) => cell.pool === pool));
      const leased = poolCells.filter((cell) => cell.state === "leased");
      const others = poolCells.filter((cell) => cell.state !== "leased");
      syncChildren(section.grid, leased.map((cell) => viewFor(cell, "card", seen)));
      syncChildren(section.list, others.map((cell) => viewFor(cell, "chip", seen)));
      section.grid.hidden = leased.length === 0;
      section.list.hidden = others.length === 0;
      sections.push(section.element);
    }
    for (const pool of poolSections.keys()) {
      if (!byPool.has(pool)) poolSections.delete(pool);
    }
    for (const [name, view] of views) {
      if (!seen.has(name)) dropView(name, view);
    }
    delete content.dataset.empty;
    syncChildren(content, sections);
    startTicker(content);
  }

  function poolSection(pool) {
    let section = poolSections.get(pool);
    if (section) return section;
    const summary = h("p", { class: "pool-summary num" });
    const grid = h("div", { class: "cards" });
    const list = h("ul", { class: "chips" });
    const element = h(
      "section",
      { class: "pool", "aria-label": `Pool ${pool || "(no pool)"}` },
      h("div", { class: "pool-head" }, h("h2", { class: "pool-name" }, pool || "(no pool)"), summary),
      grid,
      list,
    );
    section = { element, summary, grid, list };
    poolSections.set(pool, section);
    return section;
  }

  function viewFor(cell, kind, seen) {
    seen.add(cell.name);
    let view = views.get(cell.name);
    if (view && view.kind !== kind) {
      dropView(cell.name, view);
      view = null;
    }
    if (!view) {
      view = kind === "card" ? sessionCard(cell) : cellChip(cell);
      views.set(cell.name, view);
    }
    view.update(cell);
    return view.element;
  }

  function dropView(name, view) {
    if (view.kind === "card") thumbs.unwatch(view.element);
    view.element.remove();
    views.delete(name);
  }

  function clearCells() {
    for (const [name, view] of views) dropView(name, view);
    poolSections.clear();
  }

  function sessionCard() {
    const canvas = h("canvas", { class: "thumb-canvas", "aria-hidden": "true" });
    const note = h("span", { class: "thumb-note" });
    const name = h("span", { class: "card-name mono" });
    const persistent = profileBadge();
    const badge = h("span", { class: "badge badge-human" }, "Human control");
    const holder = h("span", { class: "card-holder" });
    const age = h("span", { class: "num" });
    const element = h(
      "a",
      { class: "card" },
      h("div", { class: "thumb" }, canvas, note),
      h(
        "div",
        { class: "card-body" },
        h("div", { class: "card-line" }, h("span", { class: "card-title" }, name, persistent), badge),
        h("div", { class: "card-line card-meta" }, holder, age),
      ),
    );
    element.addEventListener("click", (event) => {
      if (!element.href || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
      event.preventDefault();
      navigate(element.getAttribute("href"));
    });
    let watched = "";
    const setNote = (state) => {
      note.textContent = { connecting: "Connecting…", queued: "Preview paused: too many on screen" }[state] ?? "";
      note.hidden = !note.textContent;
    };

    function update(cell) {
      const session = cell.session;
      name.textContent = cell.name;
      persistent.hidden = cell.profile !== "persistent";
      element.dataset.lock = session?.lock ?? "unknown";
      badge.hidden = session?.lock !== "human";
      if (!session) {
        // The lease annotation could not be read; the gateway's reaper clears it shortly.
        element.removeAttribute("href");
        holder.textContent = "Unreadable lease, clearing";
        age.removeAttribute("data-since");
        age.textContent = "";
        if (watched) thumbs.unwatch(element);
        watched = "";
        setNote("");
        return;
      }
      element.setAttribute("href", sessionHref(session.id));
      element.setAttribute(
        "aria-label",
        `${cell.name}, ${session.lock === "human" ? "human in control" : "agent in control"}, held by ${session.holder || "unnamed client"}`,
      );
      holder.textContent = session.holder || "unnamed client";
      holder.title = session.holder;
      age.dataset.since = session.createdAt;
      age.title = `Leased at ${clockTime(session.createdAt)}`;
      if (watched !== session.id) {
        watched = session.id;
        thumbs.watch(element, session.id, canvas, setNote);
      }
    }
    return { kind: "card", element, update };
  }

  function cellChip() {
    const name = h("span", { class: "mono chip-name" });
    const persistent = profileBadge();
    const state = h("span", { class: "chip-state" });
    const open = h("button", { type: "button", class: "btn btn-small" }, "Open");
    const element = h(
      "li",
      { class: "chip" },
      h("span", { class: "dot", "aria-hidden": "true" }),
      name,
      persistent,
      state,
      open,
    );
    open.addEventListener("click", () =>
      openCellFromButton(open, name.textContent, navigate, (message) => {
        showNotice(message);
        poller.now();
      }),
    );
    open.title = "Lease this cell under human control, e.g. to log into a site on its profile";

    function update(cell) {
      element.dataset.state = cell.state;
      name.textContent = cell.name;
      persistent.hidden = cell.profile !== "persistent";
      state.textContent = STATE_LABELS[cell.state] ?? cell.state;
      open.hidden = cell.state !== "idle";
      open.setAttribute("aria-label", `Open ${cell.name} by hand`);
    }
    return { kind: "chip", element, update };
  }

  return {
    destroy() {
      poller.stop();
      thumbs.destroy();
    },
  };
}

function poolSummary(cells) {
  const leased = cells.filter((cell) => cell.state === "leased").length;
  const idle = cells.filter((cell) => cell.state === "idle").length;
  const parts = [`${cells.length} ${cells.length === 1 ? "cell" : "cells"}`, `${leased} leased`, `${idle} idle`];
  const human = cells.filter((cell) => cell.session?.lock === "human").length;
  if (human) parts.push(`${human} under human control`);
  return parts.join(" · ");
}

/** Marks a cell whose profile outlives sessions: a human logging in there leaves the login
 * behind for the next holder. */
function profileBadge() {
  return h(
    "span",
    {
      class: "badge badge-neutral",
      title: "Persistent profile: logins and cookies outlive sessions",
      hidden: true,
    },
    "Persistent",
  );
}

function emptyState(title, body, action = null) {
  return h(
    "div",
    { class: "empty" },
    h("h2", { class: "empty-title" }, title),
    body ? h("p", { class: "muted" }, body) : null,
    action,
  );
}
