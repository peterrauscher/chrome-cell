// One cast WebSocket for one session, with reconnects. Browsers hide the HTTP status of a
// rejected WebSocket upgrade, so after every unexpected close the client asks the REST API what
// happened: 404 means the session ended, 401 means the token is missing or wrong, anything else
// (gateway restart, replica going away, network) is retried with capped exponential backoff.

import { api, castUrl } from "./api.js";

const FIRST_RETRY_MS = 500;
const MAX_RETRY_MS = 15000;

export class CastClient {
  /**
   * Callbacks:
   *   onState(state, detail) state is "connecting" | "live" | "reconnecting" (detail.delay ms) |
   *                          "ended" | "unauthorized"
   *   onSession(session)     on hello, on every session change, and after each REST check
   *   onFrame(data, metadata)
   *   onError(error)         {code, message} the gateway rejected a message we sent
   */
  constructor(sessionId, callbacks) {
    this.sessionId = sessionId;
    this.callbacks = { onState() {}, onSession() {}, onFrame() {}, onError() {}, ...callbacks };
    this.ws = null;
    this.timer = 0;
    this.failures = 0;
    this.closed = false;
  }

  start() {
    this.connect();
  }

  close() {
    this.closed = true;
    clearTimeout(this.timer);
    if (this.ws) {
      this.ws.onclose = null;
      this.ws.close(1000);
      this.ws = null;
    }
  }

  /** Sends one protocol message; returns false when the socket is not open. */
  send(message) {
    if (this.ws?.readyState !== WebSocket.OPEN) return false;
    this.ws.send(JSON.stringify(message));
    return true;
  }

  connect() {
    if (this.closed) return;
    this.callbacks.onState("connecting");
    const ws = new WebSocket(castUrl(this.sessionId));
    this.ws = ws;
    ws.onmessage = (event) => this.receive(event.data);
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.recover();
    };
  }

  receive(raw) {
    let message;
    try {
      message = JSON.parse(raw);
    } catch {
      return;
    }
    switch (message.type) {
      case "frame":
        this.callbacks.onFrame(message.data, message.metadata);
        break;
      case "hello":
        this.failures = 0;
        this.callbacks.onState("live");
        this.callbacks.onSession(message.session);
        break;
      case "session":
        this.callbacks.onSession(message.session);
        break;
      case "error":
        this.callbacks.onError(message.error);
        break;
    }
  }

  async recover() {
    if (this.closed) return;
    try {
      this.callbacks.onSession(await api.session(this.sessionId));
    } catch (error) {
      if (this.closed) return;
      if (error.status === 404) return this.callbacks.onState("ended");
      if (error.status === 401) return this.callbacks.onState("unauthorized");
    }
    if (this.closed) return;
    const base = Math.min(FIRST_RETRY_MS * 2 ** this.failures, MAX_RETRY_MS);
    // Jitter keeps many dashboards from reconnecting in lockstep after a gateway restart.
    const delay = Math.round(base * (0.8 + Math.random() * 0.4));
    this.failures += 1;
    this.callbacks.onState("reconnecting", { delay });
    this.timer = setTimeout(() => this.connect(), delay);
  }
}
