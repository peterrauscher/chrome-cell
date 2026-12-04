// Maps DOM mouse, wheel, keyboard and paste events on the live view to cast `input` messages
// (wire format: gateway cast/input.py). Forwarding only happens while `enabled()` says the
// human holds the lock; then every handled event is consumed so it neither scrolls the dashboard
// nor triggers its shortcuts. Shift+Esc hands keyboard focus back to the dashboard.

export const IS_MAC = /mac|iphone|ipad/i.test(navigator.userAgentData?.platform ?? navigator.platform);

// MouseEvent.button → CDP button name.
const BUTTONS = ["left", "middle", "right", "back", "forward"];
// MouseEvent.buttons bits → CDP button name, in the order Chrome reports a drag's button.
const HELD = [
  [1, "left"],
  [2, "right"],
  [4, "middle"],
  [8, "back"],
  [16, "forward"],
];
// CDP modifier bits.
const ALT = 1;
const CTRL = 2;
const META = 4;
const SHIFT = 8;
const LINE_PX = 40;
// Keys that produce no event Chrome could replay.
const SKIPPED_KEYS = new Set(["Dead", "Process", "Unidentified", "Compose"]);
const MODIFIER_KEYS = new Set(["Shift", "Control", "Alt", "Meta", "CapsLock"]);

export class InputForwarder {
  /**
   * @param surface focusable element that receives the events
   * @param send sends one cast message
   * @param enabled () => boolean, true while the human holds the lock
   * @param toRemote (clientX, clientY, clamp) => {x, y} in remote CSS pixels, or null when the
   *        point is outside the page image (and clamp is false)
   */
  constructor(surface, { send, enabled, toRemote }) {
    this.surface = surface;
    this.send = send;
    this.enabled = enabled;
    this.toRemote = toRemote;
    this.pressedKeys = new Map(); // code → key, for releasing on blur
    this.pressedButtons = new Set();
    this.pendingMove = null;
    this.pendingWheel = null;
    this.frame = 0;
    this.listeners = [
      [surface, "mousedown", (e) => this.onMouseDown(e)],
      [surface, "mousemove", (e) => this.onMouseMove(e, false)],
      [surface, "wheel", (e) => this.onWheel(e), { passive: false }],
      [surface, "contextmenu", (e) => this.enabled() && e.preventDefault()],
      [surface, "keydown", (e) => this.onKey(e, "keyDown")],
      [surface, "keyup", (e) => this.onKey(e, "keyUp")],
      [surface, "paste", (e) => this.onPaste(e)],
      [surface, "blur", () => this.releaseAll()],
    ];
    this.onDragMove = (e) => this.onMouseMove(e, true);
    this.onDragUp = (e) => this.onMouseUp(e);
  }

  attach() {
    for (const [target, type, listener, options] of this.listeners) {
      target.addEventListener(type, listener, options);
    }
  }

  detach() {
    for (const [target, type, listener, options] of this.listeners) {
      target.removeEventListener(type, listener, options);
    }
    this.stopDrag();
    cancelAnimationFrame(this.frame);
  }

  /** Types text into the remote page's focused element, one `char` event per character. */
  type(text) {
    for (const char of text.replace(/\r\n?/g, "\n")) {
      if (char === "\n") {
        this.key("keyDown", { key: "Enter", code: "Enter" });
        this.key("keyUp", { key: "Enter", code: "Enter" });
      } else {
        this.key("char", { text: char });
      }
    }
  }

  /** Lifts every key and button we pressed remotely, so nothing stays held after focus or
   * control moves elsewhere. */
  releaseAll() {
    for (const [code, key] of this.pressedKeys) this.key("keyUp", { key, code });
    this.pressedKeys.clear();
    if (this.pressedButtons.size && this.lastPoint) {
      for (const button of this.pressedButtons) {
        this.mouse("mouseReleased", this.lastPoint, 0, { button, clickCount: 1 });
      }
    }
    this.pressedButtons.clear();
    this.stopDrag();
  }

  onMouseDown(event) {
    if (!this.enabled()) return;
    event.preventDefault();
    this.surface.focus({ preventScroll: true });
    const point = this.toRemote(event.clientX, event.clientY, false);
    if (!point) return;
    this.flush();
    const button = BUTTONS[event.button] ?? "left";
    this.pressedButtons.add(button);
    this.lastPoint = point;
    this.mouse("mousePressed", point, modifiers(event), {
      button,
      clickCount: Math.max(1, event.detail),
    });
    // Window listeners keep a drag going when the pointer leaves the view.
    window.addEventListener("mousemove", this.onDragMove);
    window.addEventListener("mouseup", this.onDragUp);
  }

  onMouseUp(event) {
    const button = BUTTONS[event.button] ?? "left";
    if (!this.pressedButtons.delete(button)) return;
    if (this.pressedButtons.size === 0) this.stopDrag();
    if (!this.enabled()) return;
    const point = this.toRemote(event.clientX, event.clientY, true);
    if (!point) return;
    this.flush();
    this.lastPoint = point;
    this.mouse("mouseReleased", point, modifiers(event), {
      button,
      clickCount: Math.max(1, event.detail),
    });
  }

  onMouseMove(event, dragging) {
    // During a drag the window listener reports moves; the surface's own would double them.
    if (!this.enabled() || (!dragging && this.pressedButtons.size)) return;
    const point = this.toRemote(event.clientX, event.clientY, dragging);
    if (!point) return;
    this.lastPoint = point;
    const held = HELD.find(([bit]) => event.buttons & bit);
    // Moves are coalesced to one per animation frame; only the latest position matters.
    this.pendingMove = { point, modifiers: modifiers(event), button: held ? held[1] : "none" };
    this.schedule();
  }

  onWheel(event) {
    if (!this.enabled()) return;
    event.preventDefault();
    const point = this.toRemote(event.clientX, event.clientY, true);
    if (!point) return;
    const scale =
      event.deltaMode === WheelEvent.DOM_DELTA_LINE
        ? LINE_PX
        : event.deltaMode === WheelEvent.DOM_DELTA_PAGE
          ? this.surface.clientHeight
          : 1;
    const wheel = this.pendingWheel ?? { deltaX: 0, deltaY: 0 };
    // Wheel deltas within one frame add up instead of being dropped.
    this.pendingWheel = {
      point,
      modifiers: modifiers(event),
      deltaX: wheel.deltaX + event.deltaX * scale,
      deltaY: wheel.deltaY + event.deltaY * scale,
    };
    this.schedule();
  }

  onKey(event, type) {
    if (!this.enabled() || event.isComposing) return;
    if (type === "keyDown" && event.key === "Escape" && event.shiftKey) {
      event.preventDefault();
      this.surface.blur();
      return;
    }
    // Let the browser turn the paste shortcut into a `paste` event carrying the local clipboard.
    if (isPasteShortcut(event)) return;
    event.preventDefault();
    event.stopPropagation();
    if (SKIPPED_KEYS.has(event.key)) return;
    const { key, code } = remoteKey(event);
    const text = [...event.key].length === 1 ? event.key : "";
    this.flush();
    if (type === "keyDown") {
      this.key("keyDown", { key, code, text, modifiers: modifiers(event) });
      // macOS sends no keyup for keys released while Cmd is down, so release them right away.
      if (IS_MAC && event.metaKey && !MODIFIER_KEYS.has(event.key)) {
        this.key("keyUp", { key, code, modifiers: modifiers(event) });
      } else {
        this.pressedKeys.set(code, key);
      }
    } else {
      this.pressedKeys.delete(code);
      this.key("keyUp", { key, code, modifiers: modifiers(event) });
    }
  }

  onPaste(event) {
    if (!this.enabled()) return;
    event.preventDefault();
    this.type(event.clipboardData?.getData("text/plain") ?? "");
  }

  schedule() {
    if (!this.frame) this.frame = requestAnimationFrame(() => this.flush());
  }

  /** Sends coalesced moves and wheel deltas now, so they stay ordered before clicks and keys. */
  flush() {
    cancelAnimationFrame(this.frame);
    this.frame = 0;
    const move = this.pendingMove;
    const wheel = this.pendingWheel;
    this.pendingMove = this.pendingWheel = null;
    if (move) this.mouse("mouseMoved", move.point, move.modifiers, { button: move.button });
    if (wheel) {
      this.mouse("mouseWheel", wheel.point, wheel.modifiers, {
        deltaX: wheel.deltaX,
        deltaY: wheel.deltaY,
      });
    }
  }

  stopDrag() {
    window.removeEventListener("mousemove", this.onDragMove);
    window.removeEventListener("mouseup", this.onDragUp);
  }

  mouse(event, point, mods, extra) {
    this.send({ type: "input", kind: "mouse", event, x: point.x, y: point.y, modifiers: mods, ...extra });
  }

  key(event, fields) {
    this.send({ type: "input", kind: "key", event, modifiers: 0, ...fields });
  }
}

/** The remote browser runs on Linux, so on a Mac ⌘ acts as Ctrl: ⌘A, ⌘Z, ⌘F do what a Mac
 * user expects. */
function modifiers(event) {
  let bits = 0;
  if (event.altKey) bits |= ALT;
  if (event.ctrlKey) bits |= CTRL;
  if (event.metaKey) bits |= IS_MAC ? CTRL : META;
  if (event.shiftKey) bits |= SHIFT;
  return bits;
}

function remoteKey(event) {
  if (IS_MAC && event.key === "Meta") {
    return { key: "Control", code: event.code.replace("Meta", "Control") };
  }
  return { key: event.key, code: event.code };
}

function isPasteShortcut(event) {
  const primary = IS_MAC ? event.metaKey : event.ctrlKey;
  return primary && !event.altKey && event.key.toLowerCase() === "v";
}
