// Client for the gateway HTTP API (contract section 5). Paths are relative to the page so the
// dashboard also works when a reverse proxy serves the gateway under a path prefix.

import { getToken } from "./token.js";

const BASE = new URL(".", location.href);

/** Holder name the dashboard puts on the leases and locks it takes. */
export const DASHBOARD_HOLDER = "dashboard";
const unauthorizedListeners = new Set();

export class ApiError extends Error {
  /** status 0 means the gateway could not be reached at all. */
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

/** `listener()` runs on every 401 for the current token. Returns an unsubscribe function. */
export function onUnauthorized(listener) {
  unauthorizedListeners.add(listener);
  return () => unauthorizedListeners.delete(listener);
}

async function request(method, path, body) {
  const headers = {};
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(new URL(path, BASE), {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "unreachable", "The gateway did not answer.");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (response.ok) return data;
  const error = new ApiError(
    response.status,
    data?.error?.code ?? `http_${response.status}`,
    data?.error?.message ?? response.statusText,
  );
  // A 401 for a token that has been replaced since is stale news, not a reason to prompt.
  if (response.status === 401 && token === getToken()) {
    for (const listener of unauthorizedListeners) listener();
  }
  throw error;
}

const sessionPath = (id) => `v1/sessions/${encodeURIComponent(id)}`;

export const api = {
  cells: () => request("GET", "v1/cells").then((data) => data.cells),
  cell: (name) => request("GET", `v1/cells/${encodeURIComponent(name)}`),
  session: (id) => request("GET", sessionPath(id)),
  acquire: (body) => request("POST", "v1/sessions", body),
  release: (id) => request("DELETE", sessionPath(id)),
  lock: (id, holder) => request("PUT", `${sessionPath(id)}/lock`, { holder }),
  unlock: (id) => request("DELETE", `${sessionPath(id)}/lock`),
  targets: (id) => request("GET", `${sessionPath(id)}/json/list`),
};

/** WebSocket URL for the session's cast. Browsers cannot set headers on WebSockets, so the
 * token travels as `?token=`. */
export function castUrl(id) {
  const url = new URL(`${sessionPath(id)}/cast`, BASE);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const token = getToken();
  if (token) url.searchParams.set("token", token);
  return url.href;
}

/** `?token=` on the first desktop navigation makes the gateway set its cookie (scoped to
 * /desktop/), which the KasmVNC page's own sub-resources and sockets then carry. */
export function withToken(href) {
  const token = getToken();
  if (!token) return href;
  const url = new URL(href, BASE);
  url.searchParams.set("token", token);
  return url.href;
}

/** A DevTools frontend URL with the token on the page load and on the frontend's own CDP
 * socket, whose address travels in the `ws`/`wss` query parameter. */
export function devtoolsHref(frontendUrl) {
  const url = new URL(withToken(frontendUrl), BASE);
  const token = getToken();
  for (const key of ["ws", "wss"]) {
    const socket = url.searchParams.get(key);
    if (token && socket) {
      url.searchParams.set(key, `${socket}${socket.includes("?") ? "&" : "?"}token=${encodeURIComponent(token)}`);
    }
  }
  return url.href;
}

/** The overview route, keeping the path prefix the dashboard was served under. */
export function overviewHref() {
  return BASE.pathname;
}

export function sessionHref(id) {
  return `${BASE.pathname}?session=${encodeURIComponent(id)}`;
}
