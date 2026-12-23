// Building the page. Everything shown goes through textContent or a listed attribute:
// names, titles and messages are written by agents and must never become HTML. The
// server's Content Security Policy (Trusted Types) makes the browser enforce it.

const ATTRIBUTES = new Set([
  "class", "title", "type", "name", "value", "href", "datetime", "for", "id", "rows",
  "maxlength", "required", "disabled", "download", "aria-label", "open", "dir",
]);

/** An element with attributes and children; a string child is text, never HTML. */
export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (!ATTRIBUTES.has(name)) throw new Error(`attribute not allowed: ${name}`);
    if (name === "href" && !/^(#|\/(?![/\\]))/.test(value)) throw new Error("link outside the site");
    if (value === false || value === null || value === undefined) continue;
    node.setAttribute(name, value === true ? "" : String(value));
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined));
  return node;
}

// Characters that show nothing, or reorder what surrounds them: controls (but tab and line
// feed), zero-width and direction marks, and letters or signs drawn as a blank.
const HIDDEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb]|[\u{1bca0}-\u{1bca3}\u{1d173}-\u{1d17a}\u{e0000}-\u{e0fff}]/gu;

/** The same text with its hidden characters spelled out, such as ⟨U+202E⟩. */
export function reveal(text) {
  return text.replace(HIDDEN, (character) =>
    `⟨U+${character.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}⟩`);
}

/** Text written by an agent: set apart, so that it cannot pass for the interface's own. */
export function untrusted(text, tag = "span") {
  return el(tag, { class: "untrusted", dir: "auto" }, reveal(String(text ?? "")));
}

/** Copy a template of the page, and return its named slots. */
export function mount(templateId, into) {
  const content = document.getElementById(templateId).content.cloneNode(true);
  const slots = {};
  for (const node of content.querySelectorAll("[data-slot]")) slots[node.dataset.slot] = node;
  into.replaceChildren(content);
  return slots;
}

export function when(iso) {
  const date = new Date(iso);
  return el("time", { datetime: iso, title: date.toString() }, date.toLocaleString());
}

/** `awaiting_approval` as "awaiting approval". */
export function words(value) {
  return String(value).replaceAll("_", " ");
}

export function badge(value, kind = value) {
  return el("span", { class: `badge ${String(kind).replace(/[^a-z_]/g, "")}` }, words(value));
}
