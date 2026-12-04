// `/?session=<id>&embed=1`: only the live view and the control toggle, for another app's iframe.

import { h } from "../dom.js";
import { LiveView, controlPanel } from "./live-view.js";

export function mountEmbed(root, sessionId) {
  const live = new LiveView(sessionId);
  root.replaceChildren(
    h("div", { class: "page page-embed" }, live.element, controlPanel(live, { compact: true })),
  );
  document.title = `${sessionId.split(".")[0]} · chrome-cell`;
  return {
    destroy() {
      live.destroy();
    },
  };
}
