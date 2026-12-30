// dom.js — pure declarative DOM helpers. Zero unsafe HTML sinks.
// Every element is built with document.createElement + textContent.

export function el(tag, props, ...children) {
  const node = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else if (key === "dataset") {
        for (const [dk, dv] of Object.entries(value)) node.dataset[dk] = String(dv);
      } else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === "href") {
        const safe = safeHttpsUrl(value);
        if (safe) node.setAttribute("href", safe);
      } else if (value === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(value));
      }
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function clear(node) {
  node.replaceChildren();
  return node;
}

// Strict https:// check — returns the URL if safe, null otherwise.
export function safeHttpsUrl(url) {
  if (typeof url !== "string") return null;
  const trimmed = url.trim();
  if (!trimmed.startsWith("https://")) return null;
  if (/[\s<>"\\]/.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!parsed.hostname.includes(".")) return null;
    return trimmed;
  } catch {
    return null;
  }
}

// Same-origin relative URL (for /file/, /arb-crop/, /assets/ links).
export function safeRelativeUrl(url) {
  if (typeof url !== "string") return null;
  if (!url.startsWith("/")) return null;
  if (url.startsWith("//") || url.includes("..") || /[\s<>"\\]/.test(url)) return null;
  return url;
}

export function badge(text, kind) {
  return el("span", { class: `badge badge-${kind}`, text });
}

export function field(labelText, input, { required = false } = {}) {
  return el(
    "div",
    { class: "field" },
    el(
      "label",
      {},
      labelText,
      required ? el("span", { class: "required", text: " *" }) : null,
    ),
    input,
  );
}

export function textInput(name, { placeholder = "", value = "", required = false } = {}) {
  return el("input", {
    type: "text",
    name,
    placeholder,
    value,
    required: required || null,
  });
}

export function textArea(name, { placeholder = "", value = "", rows = 3 } = {}) {
  const ta = el("textarea", { name, placeholder, rows: String(rows) });
  ta.value = value;
  return ta;
}

export function button(label, onClick, { kind = "", small = false, disabled = false, type = "button" } = {}) {
  return el(
    "button",
    {
      class: `btn ${kind ? `btn-${kind}` : ""} ${small ? "btn-small" : ""}`.trim(),
      type,
      disabled: disabled || null,
      onclick: onClick,
    },
    label,
  );
}

// Copy text to the clipboard, with a plain-HTTP fallback.
//
// navigator.clipboard requires a secure context (https or loopback); on a
// plain http://192.168.x.x:8865/ LAN origin it is missing or rejects, so we
// fall back to a temporary off-screen <textarea> + document.execCommand.
// Zero unsafe HTML sinks, zero inline styles: the textarea is positioned by
// the .sr-copy stylesheet class only.
export async function copyText(text) {
  const value = String(text ?? "");
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Denied or insecure context: fall through to the legacy path.
    }
  }
  const area = document.createElement("textarea");
  area.className = "sr-copy";
  area.value = value;
  area.setAttribute("readonly", "");
  area.setAttribute("aria-hidden", "true");
  document.body.append(area);
  try {
    area.select();
    area.setSelectionRange(0, value.length);
    return document.execCommand("copy");
  } finally {
    area.remove();
  }
}
