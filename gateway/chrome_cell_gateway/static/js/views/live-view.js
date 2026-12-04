// The live screencast of one session plus its control toggle. Shared by the session view and the
// chrome-less embed view.

import { api, DASHBOARD_HOLDER } from "../api.js";
import { CastClient } from "../cast.js";
import { h } from "../dom.js";
import { FrameRenderer } from "../frames.js";
import { InputForwarder, IS_MAC } from "../input.js";
import { startTicker } from "../time.js";

const STATUS_TEXT = {
  connecting: "Connecting to the session…",
  live: "Waiting for the first frame…",
  reconnecting: "Connection lost. Reconnecting…",
  ended: "This session has ended.",
  unauthorized: "Waiting for a valid gateway token…",
};

export class LiveView {
  /**
   * `session` is the Session object if the caller already has it, else null.
   * Subscribers get called with no arguments whenever session, connection or control state
   * changes; read the fields below.
   */
  constructor(sessionId, session = null) {
    this.sessionId = sessionId;
    this.session = session;
    this.state = "connecting"; // connecting | live | reconnecting | ended | unauthorized
    this.hasFrame = false;
    this.pending = null; // "lock" | "unlock" while a control request is in flight
    this.error = "";
    this.listeners = new Set();

    this.canvas = h("canvas", { class: "live-canvas", "aria-hidden": "true" });
    this.status = h("div", { class: "live-status", role: "status" });
    this.stage = h(
      "div",
      {
        class: "live-stage",
        tabindex: "0",
        role: "application",
        "aria-roledescription": "remote browser",
        "aria-label": "Live view of the remote page",
      },
      this.canvas,
      this.status,
    );
    this.element = h("div", { class: "live" }, this.stage);

    this.renderer = new FrameRenderer(this.canvas, { onFrame: () => this.onFrame() });
    this.client = new CastClient(sessionId, {
      onState: (state) => this.onState(state),
      onSession: (next) => this.setSession(next),
      onFrame: (data, metadata) => this.renderer.push(data, metadata),
      onError: (error) => this.update({ error: error.message }),
    });
    this.input = new InputForwarder(this.stage, {
      send: (message) => this.client.send(message),
      enabled: () => this.humanDriving,
      toRemote: (x, y, clamp) => this.toRemote(x, y, clamp),
    });
    this.input.attach();
    this.client.start();
    this.render();
  }

  get humanDriving() {
    return this.state === "live" && this.session?.lock === "human";
  }

  subscribe(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  destroy() {
    this.input.detach();
    this.client.close();
    this.renderer.close();
    this.listeners.clear();
  }

  focus() {
    this.stage.focus({ preventScroll: true });
  }

  async takeControl() {
    await this.control("lock", () => api.lock(this.sessionId, DASHBOARD_HOLDER));
    if (this.humanDriving) this.focus();
  }

  async handBack() {
    this.input.releaseAll();
    await this.control("unlock", () => api.unlock(this.sessionId));
  }

  /** Types text into the remote page's focused field. Returns false without control. */
  type(text) {
    if (!this.humanDriving) return false;
    this.input.type(text);
    return true;
  }

  async control(kind, call) {
    if (this.pending) return;
    this.update({ pending: kind, error: "" });
    try {
      this.setSession(await call());
      this.update({ pending: null });
    } catch (error) {
      this.update({ pending: null, error: error.message });
      if (error.status === 404) this.onState("ended");
    }
  }

  setSession(session) {
    this.session = session;
    this.update({});
  }

  onState(state) {
    if (this.state === "ended") return;
    if (state === "ended") {
      this.input.releaseAll();
      this.client.close();
    }
    this.update({ state });
  }

  onFrame() {
    const ratio = this.canvas.width / this.canvas.height;
    this.stage.style.setProperty("--aspect", String(ratio));
    if (!this.hasFrame) this.update({ hasFrame: true });
  }

  update(fields) {
    Object.assign(this, fields);
    this.render();
    for (const listener of this.listeners) listener();
  }

  render() {
    const human = this.session?.lock === "human";
    this.element.dataset.state = this.state;
    this.element.dataset.lock = human ? "human" : "agent";
    this.stage.classList.toggle("is-interactive", this.humanDriving);
    const text = this.state === "live" && this.hasFrame ? "" : STATUS_TEXT[this.state];
    this.status.textContent = text;
    this.status.hidden = !text;
  }

  /** Maps a viewport point to the remote page's CSS pixels, the coordinates CDP input uses.
   * The canvas letterboxes the frame (object-fit: contain), so the margins are subtracted. */
  toRemote(clientX, clientY, clamp) {
    const device = this.renderer.device;
    const { width, height } = this.canvas;
    if (!device || !width || !height) return null;
    const rect = this.canvas.getBoundingClientRect();
    const scale = Math.min(rect.width / width, rect.height / height);
    const shownWidth = width * scale;
    const shownHeight = height * scale;
    let fx = (clientX - rect.left - (rect.width - shownWidth) / 2) / shownWidth;
    let fy = (clientY - rect.top - (rect.height - shownHeight) / 2) / shownHeight;
    if (!clamp && (fx < 0 || fx > 1 || fy < 0 || fy > 1)) return null;
    fx = Math.min(1, Math.max(0, fx));
    fy = Math.min(1, Math.max(0, fy));
    return { x: Math.round(fx * device.width), y: Math.round(fy * device.height) };
  }
}

/**
 * Who is driving, and the one button that changes it. `compact` drops the explanatory text
 * (embed mode). Returns an element that keeps itself in sync with the view.
 */
export function controlPanel(view, { compact = false } = {}) {
  const title = h("p", { class: "control-title" });
  const detail = h("p", { class: "control-detail" });
  const button = h("button", { type: "button", class: "btn btn-primary control-button" });
  const error = h("p", { class: "control-error", role: "alert" });
  const element = h(
    "div",
    { class: "control" },
    h("div", { class: "control-text" }, title, compact ? null : detail),
    button,
    error,
  );

  button.addEventListener("click", () =>
    view.session?.lock === "human" ? view.handBack() : view.takeControl(),
  );

  function render() {
    const session = view.session;
    const human = session?.lock === "human";
    const usable = view.state === "live" && session;
    element.dataset.lock = human ? "human" : "agent";
    const byHand = session?.holder === DASHBOARD_HOLDER;
    if (human) {
      const holder = session.lockHolder;
      const who = holder && holder !== DASHBOARD_HOLDER ? ` (${holder})` : "";
      title.textContent = `Human in control${who}`;
      // Constant text: copy that changed with focus moved the button between press and release.
      detail.textContent = `${byHand ? "The cell stays leased while this view is open." : "The agent waits."} While the page has focus, keys, clicks, wheel and paste go to it; Shift+Esc releases the keyboard.${IS_MAC ? " ⌘ acts as Ctrl." : ""}`;
    } else if (byHand && session.expiresAt) {
      // A lease renews only for an attached agent or a human holding the lock with a cast
      // open; a hand-opened cell handed back has neither, so say when it ends.
      title.textContent = "Handed back";
      detail.replaceChildren(
        "You opened this cell by hand. Unless an agent attaches, it ends in ",
        h("span", { class: "num", "data-until": session.expiresAt }),
        ". Take control to keep it.",
      );
      startTicker(detail);
    } else {
      title.textContent = "Agent in control";
      detail.textContent = "You are watching. Take control to type and click; the agent pauses meanwhile.";
    }
    button.textContent =
      view.pending === "lock"
        ? "Taking control…"
        : view.pending === "unlock"
          ? "Handing back…"
          : human
            ? "Hand back to agent"
            : "Take control";
    button.disabled = !usable || Boolean(view.pending);
    button.setAttribute("aria-busy", view.pending ? "true" : "false");
    error.textContent = view.error;
    error.hidden = !view.error;
  }

  view.subscribe(render);
  render();
  return element;
}
