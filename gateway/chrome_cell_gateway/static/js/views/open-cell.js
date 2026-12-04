// Opening an idle cell by hand: a session held by the dashboard, under human control from the
// first second, so no agent can drive it. Used to log into sites on a persistent profile.

import { api, DASHBOARD_HOLDER, sessionHref } from "../api.js";

/** Leases `cellName` and navigates to its session. Throws ApiError (e.g. cell_busy). */
async function openCell(cellName, navigate) {
  const session = await api.acquire({ cell: cellName, lock: "human", holder: DASHBOARD_HOLDER });
  navigate(sessionHref(session.id));
}

/** Click handler for an "Open" button: shows progress on the button and reports failures. */
export async function openCellFromButton(button, cellName, navigate, onError) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Opening…";
  try {
    await openCell(cellName, navigate);
  } catch (error) {
    button.disabled = false;
    button.textContent = label;
    onError(error.code === "cell_busy" ? `${cellName} was just taken by someone else.` : error.message);
  }
}
