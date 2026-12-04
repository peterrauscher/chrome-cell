// Modal dialogs on the native <dialog> element, which brings focus trapping, Esc handling and
// the backdrop for free.

import { h } from "../dom.js";

/** Asks for the gateway token. Resolves with a non-empty token; cannot be dismissed, because
 * nothing on a protected gateway works without one. */
export function promptForToken({ rejected }) {
  return new Promise((resolve) => {
    const input = h("input", {
      id: "token-input",
      type: "password",
      class: "input",
      autocomplete: "off",
      spellcheck: "false",
      required: true,
    });
    const form = h(
      "form",
      { method: "dialog", class: "dialog-body" },
      h("h2", { class: "dialog-title", id: "token-title" }, "Gateway token required"),
      h(
        "p",
        {},
        rejected
          ? "The gateway rejected that token. Check it and try again."
          : "This gateway is protected by a token (GATEWAY_TOKEN). Enter it to continue.",
      ),
      h("label", { class: "field-label", for: "token-input" }, "Token"),
      input,
      h(
        "p",
        { class: "hint" },
        "Kept for this browser tab only. Opening the dashboard with ?token=… works too.",
      ),
      h(
        "div",
        { class: "dialog-actions" },
        h("button", { type: "submit", class: "btn btn-primary" }, "Continue"),
      ),
    );
    const dialog = h("dialog", { class: "dialog", "aria-labelledby": "token-title" }, form);
    dialog.addEventListener("cancel", (event) => event.preventDefault());
    form.addEventListener("submit", () => {
      const value = input.value.trim();
      dialog.addEventListener("close", () => dialog.remove(), { once: true });
      resolve(value);
    });
    document.body.append(dialog);
    dialog.showModal();
    input.focus();
  });
}

/** Asks to confirm a consequential action. Resolves true on confirm, false on cancel/Esc. */
export function confirmAction({ title, body, confirmLabel, danger = false }) {
  return new Promise((resolve) => {
    const confirm = h(
      "button",
      { type: "submit", value: "confirm", class: `btn ${danger ? "btn-danger" : "btn-primary"}` },
      confirmLabel,
    );
    const cancel = h("button", { type: "submit", value: "cancel", class: "btn" }, "Cancel");
    const dialog = h(
      "dialog",
      { class: "dialog", "aria-labelledby": "confirm-title" },
      h(
        "form",
        { method: "dialog", class: "dialog-body" },
        h("h2", { class: "dialog-title", id: "confirm-title" }, title),
        body,
        h("div", { class: "dialog-actions" }, cancel, confirm),
      ),
    );
    dialog.addEventListener("close", () => {
      resolve(dialog.returnValue === "confirm");
      dialog.remove();
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  });
}
