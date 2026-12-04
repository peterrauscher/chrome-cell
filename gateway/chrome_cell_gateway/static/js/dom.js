// Tiny DOM helpers. Text always goes in through textContent, so data from the gateway (holder
// names, metadata) can never inject markup.

/**
 * h("button", { class: "btn", onclick }, "Label") → element.
 * Attributes starting with "on" become listeners; `false`/`null` attributes are skipped;
 * children may be strings, nodes, arrays, or null.
 */
export function h(tag, attrs = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === false || value === null || value === undefined) continue;
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else element.setAttribute(name, value === true ? "" : value);
  }
  append(element, children);
  return element;
}

function append(element, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(element, child);
    else element.append(child);
  }
}

/** Makes `nodes` the children of `parent`, in order, moving only nodes that are out of place,
 * so focused or animating elements that stay put are not disturbed. */
export function syncChildren(parent, nodes) {
  nodes.forEach((node, index) => {
    const current = parent.children[index];
    if (current !== node) parent.insertBefore(node, current ?? null);
  });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
}

/** Copies text to the clipboard. The async Clipboard API only exists in secure contexts; a
 * gateway reached over plain http on a LAN is not one, so fall back to a selected textarea. */
export async function copyText(text) {
  if (navigator.clipboard && isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = h("textarea", { class: "offscreen", readonly: true });
  area.value = text;
  document.body.append(area);
  area.select();
  const ok = document.execCommand("copy");
  area.remove();
  if (!ok) throw new Error("copy failed");
}

/** A button that copies `text()` and confirms in place. */
export function copyButton(label, text, attrs = {}) {
  const button = h("button", { type: "button", class: "btn btn-small", ...attrs }, label);
  let timer = 0;
  button.addEventListener("click", async () => {
    clearTimeout(timer);
    try {
      await copyText(text());
      button.textContent = "Copied";
    } catch {
      button.textContent = "Copy failed";
    }
    timer = setTimeout(() => (button.textContent = label), 1500);
  });
  return button;
}
