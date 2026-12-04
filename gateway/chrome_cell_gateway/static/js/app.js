// Entry point: picks the view from the URL and owns the token prompt.
//   /                         overview
//   /?session=<id>            session view (the API's liveUrl)
//   /?session=<id>&embed=1    chrome-less live view for iframes

import { onUnauthorized } from "./api.js";
import { captureToken, getToken, setToken } from "./token.js";
import { promptForToken } from "./views/dialogs.js";
import { mountEmbed } from "./views/embed.js";
import { mountOverview } from "./views/overview.js";
import { mountSession } from "./views/session.js";

const root = document.getElementById("app");
let current = null;
let prompting = false;

captureToken();
route();
addEventListener("popstate", route);
onUnauthorized(askForToken);

function route() {
  current?.destroy();
  const params = new URLSearchParams(location.search);
  const session = params.get("session");
  const embed = Boolean(session) && params.get("embed") === "1";
  document.body.classList.toggle("embed", embed);
  if (!session) current = mountOverview(root, { navigate });
  else if (embed) current = mountEmbed(root, session);
  else current = mountSession(root, session, { navigate });
}

function navigate(href) {
  history.pushState(null, "", href);
  route();
  scrollTo(0, 0);
}

/** Every 401 lands here; concurrent ones share one prompt. A new token remounts the view, so
 * every request and socket starts over with it. */
async function askForToken() {
  if (prompting) return;
  prompting = true;
  const token = await promptForToken({ rejected: Boolean(getToken()) });
  setToken(token);
  prompting = false;
  route();
}
