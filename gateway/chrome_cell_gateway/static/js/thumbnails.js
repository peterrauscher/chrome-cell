// Live thumbnails for the overview. A cast socket per leased cell would not scale to a large
// pool, so casts run only for cards on screen, at most `limit` at a time, and none while the
// tab is hidden. A card scrolled away gives its slot to the next visible one; its canvas keeps
// the last frame.

import { CastClient } from "./cast.js";
import { FrameRenderer } from "./frames.js";

export class ThumbnailScheduler {
  constructor({ limit = 8 } = {}) {
    this.limit = limit;
    this.entries = new Map(); // card element → entry
    this.observer = new IntersectionObserver((records) => this.onIntersect(records), {
      rootMargin: "200px 0px",
    });
    this.onVisibility = () => this.balance();
    document.addEventListener("visibilitychange", this.onVisibility);
  }

  /**
   * Shows the session's cast in `canvas` while `card` is on screen.
   * onState(state): "live" | "connecting" | "queued" | "idle" (no cast running)
   */
  watch(card, sessionId, canvas, onState) {
    this.unwatch(card);
    this.entries.set(card, { sessionId, canvas, onState, visible: false, done: false });
    this.observer.observe(card);
  }

  unwatch(card) {
    const entry = this.entries.get(card);
    if (!entry) return;
    this.stop(entry);
    this.entries.delete(card);
    this.observer.unobserve(card);
    this.balance();
  }

  destroy() {
    for (const entry of this.entries.values()) this.stop(entry);
    this.entries.clear();
    this.observer.disconnect();
    document.removeEventListener("visibilitychange", this.onVisibility);
  }

  onIntersect(records) {
    for (const record of records) {
      const entry = this.entries.get(record.target);
      if (entry) entry.visible = record.isIntersecting;
    }
    this.balance();
  }

  balance() {
    const showing = !document.hidden;
    let active = 0;
    for (const entry of this.entries.values()) {
      if (entry.client && (!showing || !entry.visible)) this.stop(entry);
      if (entry.client) active += 1;
    }
    if (!showing) return;
    for (const entry of this.entries.values()) {
      if (!entry.visible || entry.client || entry.done) continue;
      if (active < this.limit) {
        this.start(entry);
        active += 1;
      } else {
        entry.onState("queued");
      }
    }
  }

  start(entry) {
    entry.renderer = new FrameRenderer(entry.canvas, {
      fit: "width",
      onFrame: () => entry.onState("live"),
    });
    entry.client = new CastClient(entry.sessionId, {
      onFrame: (data, metadata) => entry.renderer.push(data, metadata),
      onState: (state) => {
        if (state === "ended" || state === "unauthorized") {
          // The overview's next poll replaces the card; free the slot now.
          entry.done = true;
          this.stop(entry);
          this.balance();
        } else if (state !== "live") {
          entry.onState("connecting");
        }
      },
    });
    entry.onState("connecting");
    entry.client.start();
  }

  stop(entry) {
    if (!entry.client) return;
    entry.client.close();
    entry.renderer.close();
    entry.client = entry.renderer = null;
    entry.onState("idle");
  }
}
