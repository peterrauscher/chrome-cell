// Ages and countdowns. Elements carry their timestamp in data attributes and one shared ticker
// rewrites them every second, so views never re-render just because time passed.
//   data-since="<iso>"  → "4m 12s"
//   data-until="<iso>"  → "3:58" or "expired"

export function duration(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const hours = Math.floor(m / 60);
  if (hours < 48) return `${hours}h ${m % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

export function countdown(ms) {
  if (ms <= 0) return "expired";
  const s = Math.ceil(ms / 1000);
  const m = Math.floor(s / 60);
  if (m >= 60) return duration(ms);
  return `${m}:${String(s % 60).padStart(2, "0")}`;
}

/** Absolute local time for tooltips, e.g. "14:03:12". */
export function clockTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour12: false });
}

function tick(root = document) {
  const now = Date.now();
  for (const el of root.querySelectorAll("[data-since]")) {
    el.textContent = duration(now - Date.parse(el.dataset.since));
  }
  for (const el of root.querySelectorAll("[data-until]")) {
    el.textContent = countdown(Date.parse(el.dataset.until) - now);
  }
}

let ticker = 0;

/** Starts the shared one-second ticker (idempotent) and refreshes `root` immediately. */
export function startTicker(root) {
  tick(root);
  if (!ticker) ticker = setInterval(tick, 1000);
}
