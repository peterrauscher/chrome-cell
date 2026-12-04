// The gateway token lives in sessionStorage: it survives reloads and in-app navigation but not
// the tab, and it never stays in the address bar where it would leak into history and screenshots.

const KEY = "chrome-cell.token";

/** Moves `?token=` from the address bar into sessionStorage. Call once at startup. */
export function captureToken() {
  const url = new URL(location.href);
  const value = url.searchParams.get("token");
  if (value === null) return;
  if (value) sessionStorage.setItem(KEY, value);
  url.searchParams.delete("token");
  history.replaceState(history.state, "", url);
}

export function getToken() {
  return sessionStorage.getItem(KEY) ?? "";
}

export function setToken(value) {
  sessionStorage.setItem(KEY, value);
}
