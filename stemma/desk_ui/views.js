// views.js — renders the 3 desk tabs. All DOM via dom.js el() (zero unsafe HTML sinks).

import { el, clear, badge, field, textInput, textArea, button, safeHttpsUrl, safeRelativeUrl, copyText } from "./dom.js";
import { t } from "./i18n.js";
import { postJson, uploadFile, getHandoff, applyPhase2Plan, requestMoreArbExamples } from "./api.js";

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

function statusBadge(status) {
  return badge(t(`status_${status}`) || status, status);
}

function safetyFlag(message) {
  const flags = message.safety_flags_json;
  if (Array.isArray(flags) && flags.length > 0) {
    return el("span", { class: "safety-flag", title: flags.join(", "), text: `⚠ ${t("safety_flag")}` });
  }
  return null;
}

function messageList(messages) {
  if (!messages || messages.length === 0) {
    return el("p", { class: "queue-card-meta", text: t("no_messages") });
  }
  return el(
    "ul",
    { class: "timeline" },
    messages.map((msg) =>
      el(
        "li",
        {},
        el(
          "div",
          { class: "tl-meta" },
          `${msg.who} · ${msg.kind} · ${msg.created_at || ""}`,
          safetyFlag(msg),
        ),
        el("div", { class: "tl-body", text: msg.body }),
      ),
    ),
  );
}

function attachmentList(item, onChanged) {
  const attachments = item.attachments || [];
  if (attachments.length === 0) {
    return el("p", { class: "queue-card-meta", text: t("no_attachments") });
  }
  return el(
    "ul",
    { class: "attachment-list" },
    attachments.map((att) =>
      el(
        "li",
        {},
        el("span", { text: att.orig_name }),
        el("span", { class: "queue-card-meta", text: `${att.mime} · ${att.size} o` }),
        el("span", { class: "spacer" }),
        el(
          "a",
          {
            class: "btn btn-small",
            href: safeRelativeUrl(`/file/${encodeURIComponent(att.id)}`),
            text: t("download"),
          },
        ),
        button(
          t("delete_file"),
          () => {
            openConfirmModal(t("confirm_delete"), async () => {
              await postJson("delete-file", { attachment_id: att.id });
              onChanged();
            });
          },
          { kind: "danger", small: true },
        ),
      ),
    ),
  );
}

function dropZone(item, onChanged) {
  const zone = el("div", { class: "drop-zone", text: t("drop_files") });

  async function handleFiles(files) {
    for (const file of files) {
      await uploadFile(item.id, file);
    }
    onChanged();
  }

  zone.addEventListener("dragover", (event) => {
    event.preventDefault();
    zone.classList.add("dragover");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    zone.classList.remove("dragover");
    handleFiles(event.dataTransfer.files);
  });
  zone.addEventListener("paste", (event) => {
    const files = event.clipboardData ? event.clipboardData.files : [];
    if (files.length > 0) {
      event.preventDefault();
      handleFiles(files);
    }
  });
  // Paste needs focus on a focusable element; make the zone focusable.
  zone.tabIndex = 0;
  return zone;
}

// ---------------------------------------------------------------------------
// Queue card (left pane)
// ---------------------------------------------------------------------------

function localHourMinute(iso) {
  if (typeof iso !== "string" || !iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

// Distinguishable HITL meta: short target or trimmed tab_url path, local
// HH:MM from created_at, reason, and a short pause_id suffix (#fa3a).
function hitlMeta(item) {
  const parts = [];
  const target = String(item.target || "").trim();
  if (target) {
    parts.push(target);
  } else if (typeof item.tab_url === "string" && item.tab_url) {
    try {
      const parsed = new URL(item.tab_url);
      const path = parsed.pathname.length > 24 ? `${parsed.pathname.slice(0, 24)}…` : parsed.pathname;
      parts.push(`${parsed.hostname}${path}`);
    } catch {
      /* malformed URL — skip it */
    }
  }
  const stamp = localHourMinute(item.created_at);
  if (stamp) parts.push(stamp);
  if (item.reason) parts.push(String(item.reason));
  const pauseId = String(item.pause_id || "");
  if (pauseId) parts.push(`#${pauseId.slice(0, 4)}`);
  return parts.filter(Boolean).join(" · ");
}

export function queueCard(entry, selected, onSelect, options) {
  const opts = options || {};
  const arbFollowups = Array.isArray(opts.arbFollowups) ? opts.arbFollowups : [];
  const { item, kind } = entry;
  const rawId = item.id || item.pause_id || item.entry_id || "";
  const shortId = kind === "hitl" ? (item.portal || rawId.slice(0, 8)) : rawId;
  const title =
    kind === "hitl"
      ? item.message || item.reason || rawId
      : item.title || item.question || item.reason || item.field || rawId;
  const meta =
    kind === "item"
      ? `${item.kind}${item.site ? ` · ${item.site}` : ""} · p${item.priority}`
      : kind === "hitl"
        ? hitlMeta(item)
        : item.kind === "word_crop"
          ? `${t("word_crop")} · ${item.field || ""}`
          : item.field || "";
  // « En attente de l'agent »: any arb entry with >=1 open followup.  The
  // card STAYS in the « Ouvertes » filter — the badge is purely informational.
  const waitingAgent =
    kind === "arb" && arbFollowups.some((f) => f && f.entry_id === rawId && f.status === "open");
  const card = el(
    "div",
    {
      class: "queue-card",
      role: "button",
      tabIndex: "0",
      "aria-current": selected ? "true" : "false",
      onclick: () => onSelect(entry),
      onkeydown: (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(entry);
        }
      },
    },
    el(
      "div",
      { class: "queue-card-head" },
      el("span", { class: "queue-card-id", text: shortId }),
      kind === "hitl" ? badge(t("hitl_pause"), "hitl") : null,
      kind === "arb" ? badge(`${t("arbitration")} ${rawId}`, "arb") : null,
      waitingAgent ? el("span", { class: "badge badge-waiting", text: t("badge_waiting_agent") }) : null,
      kind === "item" ? statusBadge(item.status) : null,
    ),
    el("div", { class: "queue-card-title", text: title }),
    meta ? el("div", { class: "queue-card-meta", text: meta }) : null,
  );
  return card;
}

// ---------------------------------------------------------------------------
// Tab 1: Decisions & Readings
// ---------------------------------------------------------------------------

function decisionWorkbench(item, onChanged, showToast) {
  const payload = item.payload_json || {};
  const options = payload.options || [];
  const allowOther = payload.allow_other !== false;
  const noteInput = textArea("note", { placeholder: t("note_placeholder") });
  let otherInput = null;

  const optionButtons = options.map((option, index) =>
    el(
      "button",
      {
        class: "option-button",
        type: "button",
        onclick: async () => {
          await postJson("choose", { item_id: item.id, choice: option.label, note: noteInput.value });
          showToast(t("done"), { undoItemId: item.id });
          onChanged();
        },
      },
      el("span", { class: "option-key", text: String(index + 1) }),
      el("span", {}, el("strong", { text: option.label }), el("span", { class: "option-detail", text: option.detail || "" })),
    ),
  );

  const children = [
    el("div", { class: "card-id", text: item.id }),
    el("h2", { text: item.title }),
    item.why ? el("p", { class: "queue-card-meta", text: `${t("why")}: ${item.why}` }) : null,
    el("div", { class: "option-list" }, optionButtons),
  ];

  if (allowOther) {
    otherInput = textInput("other", { placeholder: t("other") });
    children.push(
      field(t("other"), otherInput),
      el(
        "div",
        { class: "btn-row" },
        button(
          t("submit"),
          async () => {
            const choice = otherInput.value.trim() || "other";
            await postJson("choose", { item_id: item.id, choice, note: noteInput.value });
            showToast(t("done"), { undoItemId: item.id });
            onChanged();
          },
          { kind: "primary" },
        ),
      ),
    );
  }

  children.push(field(t("note"), noteInput));

  if (item.messages && item.messages.length > 0) {
    children.push(el("h3", { text: t("timeline") }), messageList(item.messages));
  }

  return el("div", { class: "card" }, children);
}

function hitlWorkbench(pause, onChanged, showToast) {
  const continuationInput = textArea("allowed_continuation", {
    placeholder: t("hitl_continuation_placeholder"),
  });
  const noteInput = textInput("note", { placeholder: t("note_placeholder") });

  const presets = [
    ["manual_done", t("preset_manual_done")],
    ["retry_in_browser", t("preset_retry_browser")],
    ["skip_portal", t("preset_skip_portal")],
    ["use_alternative", t("preset_use_alternative")],
  ];

  const presetChips = el(
    "div",
    { class: "preset-chips" },
    presets.map(([value, label]) =>
      el(
        "button",
        {
          class: "chip",
          type: "button",
          onclick: () => {
            continuationInput.value = value;
          },
        },
        label,
      ),
    ),
  );

  const primaryUrl = safeHttpsUrl(pause.tab_url) || safeHttpsUrl(pause.target);
  const seenUrls = new Set(primaryUrl ? [primaryUrl] : []);
  const links = Array.isArray(pause.suggested_links) ? pause.suggested_links : [];
  const linkButtons = links
    .map((link) => {
      const url = safeHttpsUrl(typeof link === "string" ? link : link.url);
      if (!url || seenUrls.has(url)) return null;
      seenUrls.add(url);
      const label = typeof link === "string" ? url : link.label || link.name || url;
      return el("a", { class: "link-button", href: url, target: "_blank", rel: "noopener noreferrer", text: label });
    })
    .filter(Boolean);

  const primaryActions = primaryUrl
    ? el(
        "div",
        { class: "btn-row" },
        el("a", {
          class: "link-button",
          href: primaryUrl,
          target: "_blank",
          rel: "noopener noreferrer",
          text: t("hitl_open_page"),
        }),
        button(t("hitl_copy_url"), async () => {
          await copyText(primaryUrl);
          showToast(t("copied"));
        }),
      )
    : null;

  return el(
    "div",
    { class: "card" },
    el("div", {}, el("span", { class: "card-id", text: pause.pause_id || "" }), " ", badge(t("hitl_pause"), "hitl")),
    el("h2", { text: pause.message || pause.reason || "" }),
    el(
      "table",
      { class: "kv-table" },
      el("tr", {}, el("th", { text: t("hitl_portal") }), el("td", { text: pause.portal || "" })),
      el("tr", {}, el("th", { text: t("hitl_target") }), el("td", { text: pause.target || "—" })),
      primaryUrl ? el("tr", {}, el("th", { text: t("hitl_url") }), el("td", { text: primaryUrl })) : null,
      el("tr", {}, el("th", { text: t("hitl_reason") }), el("td", { text: pause.reason || "" })),
      pause.refusal_kind
        ? el("tr", {}, el("th", { text: t("hitl_refusal_kind") }), el("td", { text: pause.refusal_kind }))
        : null,
    ),
    primaryActions,
    linkButtons.length > 0 ? el("h3", { text: t("hitl_suggested_links") }) : null,
    linkButtons.length > 0 ? el("div", {}, linkButtons) : null,
    el("h3", { text: t("resolve_pause") }),
    presetChips,
    field(t("hitl_continuation"), continuationInput, { required: true }),
    field(t("note"), noteInput),
    el(
      "div",
      { class: "btn-row" },
      button(
        t("resolve_pause"),
        async () => {
          const continuation = continuationInput.value.trim();
          if (!continuation) {
            continuationInput.focus();
            return;
          }
          // Append-only HITL resolution: NO undo toast.
          await postJson("resolve-hitl", {
            pause_id: pause.pause_id,
            allowed_continuation: continuation,
            note: noteInput.value,
          });
          showToast(t("done"));
          onChanged();
        },
        { kind: "primary" },
      ),
    ),
  );
}

// ---------------------------------------------------------------------------
// Arbitration extras: examples gallery + « ask the agent » followup box
// ---------------------------------------------------------------------------

const RASTER_MIMES = new Set(["image/png", "image/jpeg", "image/webp"]);

// Client-side cropped thumbnail: fetch the example image, draw its bbox
// region (or the whole image) into a small canvas.  Falls back to a plain
// <img> when the fetch/decode fails (same best-effort as crop thumbs).
function exampleThumb(entryId, index, example) {
  const url = safeRelativeUrl(`/arb-example/${encodeURIComponent(entryId)}/${index}`);
  const canvas = document.createElement("canvas");
  canvas.className = "example-thumb";
  canvas.width = 320;
  canvas.height = 240;
  if (!url) return canvas;
  fetch(url, { credentials: "same-origin" })
    .then((response) => {
      if (!response.ok) throw new Error("http");
      const mime = (response.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
      if (!RASTER_MIMES.has(mime)) throw new Error("mime");
      return response.blob();
    })
    .then(
      (blob) =>
        new Promise((resolve, reject) => {
          const objectUrl = URL.createObjectURL(blob);
          const img = new Image();
          img.onload = () => {
            URL.revokeObjectURL(objectUrl);
            resolve(img);
          };
          img.onerror = () => {
            URL.revokeObjectURL(objectUrl);
            reject(new Error("decode"));
          };
          img.src = objectUrl;
        }),
    )
    .then((img) => {
      const g = canvas.getContext("2d");
      const nw = img.naturalWidth || 1;
      const nh = img.naturalHeight || 1;
      let sx = 0;
      let sy = 0;
      let sw = nw;
      let sh = nh;
      const bbox = example.bbox;
      if (bbox && typeof bbox === "object") {
        let x = Number(bbox.x);
        let y = Number(bbox.y);
        let w = Number(bbox.w);
        let h = Number(bbox.h);
        if ([x, y, w, h].every(Number.isFinite) && w > 0 && h > 0) {
          if (bbox.unit === "normalized") {
            x *= nw;
            y *= nh;
            w *= nw;
            h *= nh;
          }
          sx = Math.max(0, x);
          sy = Math.max(0, y);
          sw = Math.min(nw - sx, w);
          sh = Math.min(nh - sy, h);
        }
      }
      if (sw <= 0 || sh <= 0) {
        sx = 0;
        sy = 0;
        sw = nw;
        sh = nh;
      }
      const scale = Math.min(canvas.width / sw, canvas.height / sh);
      const dw = sw * scale;
      const dh = sh * scale;
      g.drawImage(img, sx, sy, sw, sh, (canvas.width - dw) / 2, (canvas.height - dh) / 2, dw, dh);
    })
    .catch(() => {
      const fallback = el("img", { src: url, alt: String(example.label || ""), loading: "lazy" });
      canvas.replaceWith(fallback);
    });
  return canvas;
}

const FOLLOWUP_TAG_KEYS = ["same_officer", "same_witness", "more_tc", "sharper_scan"];

// Collapsible « Demander plus d'exemples à l'agent » box: 4 multi-select tag
// chips + free note + Envoyer, plus the pending followups for this entry.
function followupBox(entryId, arbFollowups, onChanged, showToast) {
  const pending = (Array.isArray(arbFollowups) ? arbFollowups : []).filter(
    (f) => f && f.entry_id === entryId && f.status === "open",
  );
  const selected = new Set();
  const body = el("div", { class: "followup-body", hidden: true });
  const toggle = el("button", {
    class: "followup-toggle",
    type: "button",
    "aria-expanded": "false",
    text: t("followup_title"),
    onclick: () => {
      const willOpen = body.hidden;
      body.hidden = !willOpen;
      toggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
    },
  });
  const chips = FOLLOWUP_TAG_KEYS.map((tag) =>
    el("button", {
      class: "tag-chip",
      type: "button",
      "aria-pressed": "false",
      text: t(`tag_${tag}`),
      onclick: (event) => {
        const chip = event.currentTarget;
        if (selected.has(tag)) {
          selected.delete(tag);
          chip.setAttribute("aria-pressed", "false");
        } else {
          selected.add(tag);
          chip.setAttribute("aria-pressed", "true");
        }
      },
    }),
  );
  const noteInput = textInput("followup_note", { placeholder: t("followup_note_placeholder") });
  const sendBtn = button(
    t("followup_send"),
    async () => {
      const tags = [...selected];
      const text = noteInput.value.trim();
      if (tags.length === 0 && !text) {
        noteInput.focus();
        return;
      }
      try {
        await requestMoreArbExamples(entryId, tags, text);
        showToast(t("done"));
        onChanged();
      } catch (error) {
        showToast(`${t("error")}: ${error.message}`, { kind: "error" });
      }
    },
    { small: true },
  );
  body.append(
    el("div", { class: "tag-chips" }, chips),
    field(t("followup_note_label"), noteInput),
    el("div", { class: "btn-row" }, sendBtn),
  );
  const pendingList =
    pending.length > 0
      ? el(
          "div",
          { class: "followup-pending" },
          el("h4", { class: "canvas-pinned-title", text: t("followup_pending") }),
          el(
            "ul",
            {},
            pending.map((f) =>
              el(
                "li",
                {},
                el("span", {
                  class: "tag-chip-static",
                  text: (Array.isArray(f.tags) ? f.tags : []).map((tag) => t(`tag_${tag}`)).join(", "),
                }),
                f.text ? el("span", { text: String(f.text) }) : null,
              ),
            ),
          ),
        )
      : null;
  return el("div", { class: "followup-box" }, toggle, body, pendingList);
}

function defaultArbReference(entry, entryId) {
  if (typeof entry.reference === "string" && entry.reference.trim()) {
    return entry.reference.trim();
  }
  const fieldText = String(entry.field || "").trim();
  const paren = fieldText.match(/\(([^()]*\b(?:ARK|Mi|E\s+\d|canvas|acte|p\.)[^()]*)\)\s*$/i);
  if (paren && paren[1].trim()) {
    return paren[1].trim().slice(0, 140);
  }
  if (typeof entry.iiif_service_url === "string" && entry.iiif_service_url.trim()) {
    return entry.iiif_service_url.trim();
  }
  if (fieldText) {
    return fieldText.slice(0, 140);
  }
  return String(entryId || "");
}

function arbWorkbench(entry, onChanged, showToast, options) {
  const opts = options || {};
  const entryId = entry.id || entry.entry_id;
  const isWordCrop = entry.kind === "word_crop";
  const readings = Array.isArray(entry.readings) ? entry.readings : [];
  const cropPaths = Array.isArray(entry.crop_paths) ? entry.crop_paths : [];
  const decisionInput = textInput("decision", { placeholder: t("decision_placeholder") });
  const referenceInput = textInput("reference", {
    placeholder: t("reference_placeholder"),
    value: defaultArbReference(entry, entryId),
    required: true,
  });
  const noteInput = textInput("note", { placeholder: t("note_placeholder") });
  const imageChangedOk = el("input", { type: "checkbox", name: "image_changed_ok" });

  const thumbs = cropPaths.map((_, index) =>
    el("img", {
      src: safeRelativeUrl(`/arb-crop/${encodeURIComponent(entryId)}/${index}`),
      alt: `${t("word_crop")} ${index + 1}`,
      loading: "lazy",
    }),
  );

  const scanLink = entry.image_path
    ? el(
        "a",
        {
          class: "link-button",
          href: safeRelativeUrl(`/arb-scan/${encodeURIComponent(entryId)}`),
          target: "_blank",
          rel: "noopener noreferrer",
          text: t("view_scan"),
        },
      )
    : null;

  // Element refs handed to the lazy-loaded canvas studio (blind reading mode
  // hides/masks these; the studio never re-renders them itself).
  const readingsHeading = el("h3", { text: t("competing_readings") });
  // Clickable competing readings: a chip click copies the reading into the
  // decision input and focuses it.  The whole list stays hidden while blind
  // reading mode is active (applyBlindMode toggles readingsList.hidden).
  const readingsList = el(
    "ul",
    { class: "reading-list arb-readings" },
    readings.map((reading) => {
      const text = typeof reading === "string" ? reading : reading.text || JSON.stringify(reading);
      return el(
        "li",
        {},
        el("button", {
          class: "reading-chip",
          type: "button",
          text,
          onclick: () => {
            decisionInput.value = text;
            decisionInput.focus();
          },
        }),
      );
    }),
  );
  const lineTextSpan = el("span", { class: "arb-line-text", text: entry.line_text || "" });
  const studioHost = el("div", { class: "canvas-studio-host" });
  let studioHandle = null;

  // Galerie « Exemples de graphie » — ALWAYS visible, even in blind mode
  // (it lives outside readingsList, which blind mode hides).  Clicking an
  // example loads it into the main studio, zoomed on its bbox.
  const examples = Array.isArray(entry.examples) ? entry.examples : [];
  const gallerySection =
    examples.length > 0
      ? el(
          "section",
          { class: "example-gallery" },
          el("h3", { text: t("examples_title") }),
          el(
            "div",
            { class: "example-grid" },
            examples.map((example, index) =>
              el(
                "button",
                {
                  class: "example-card",
                  type: "button",
                  onclick: () => {
                    if (studioHandle && typeof studioHandle.loadSource === "function") {
                      studioHandle.loadSource({
                        url: `/arb-example/${encodeURIComponent(entryId)}/${index}`,
                        bbox: example.bbox || null,
                        label: String(example.label || ""),
                        example: true,
                      });
                    }
                  },
                },
                exampleThumb(entryId, index, example),
                el("span", { class: "example-label", text: String(example.label || `#${index + 1}`) }),
                example.note ? el("span", { class: "example-note", text: String(example.note) }) : null,
              ),
            ),
          ),
        )
      : null;

  const children = [
    el(
      "div",
      {},
      el("span", { class: "card-id", text: entryId }),
      " ",
      badge(`${t("arbitration")} ${entryId}`, "arb"),
      isWordCrop ? " " : null,
      isWordCrop ? badge(t("word_crop"), "arb") : null,
    ),
    el("h2", { text: entry.question || entry.field || "" }),
    el(
      "table",
      { class: "kv-table" },
      el("tr", {}, el("th", { text: t("decision") }), el("td", { text: entry.field || "" })),
    ),
    readingsHeading,
    readingsList,
    entry.line_text ? el("p", {}, el("strong", { text: `${t("line_text")}: ` }), lineTextSpan) : null,
    entry.gedcom_consequence
      ? el("p", {}, el("strong", { text: `${t("gedcom_consequence")}: ` }), entry.gedcom_consequence)
      : null,
    thumbs.length > 0 ? el("div", { class: "crop-thumbs" }, thumbs) : null,
    scanLink,
    gallerySection,
    studioHost,
    el("h3", { text: t("resolve_arb") }),
    field(t("decision_label"), decisionInput, { required: true }),
    field(t("reference"), referenceInput, { required: true }),
    field(t("note"), noteInput),
  ];

  if (entry.image_changed) {
    children.push(
      el("div", { class: "image-changed-warning", text: t("image_changed") }),
      el("label", { class: "checkbox-field" }, imageChangedOk, t("image_changed_ok")),
    );
  }

  children.push(
    el(
      "div",
      { class: "btn-row" },
      button(
        t("resolve_arb"),
        async () => {
          const reference = referenceInput.value.trim();
          if (!reference) {
            referenceInput.focus();
            showToast(t("reference_required"), { kind: "error" });
            return;
          }
          const decision = decisionInput.value.trim();
          if (!decision) {
            decisionInput.focus();
            return;
          }
          // Append-only arbitration resolution: NO undo toast.
          await postJson("resolve-arb", {
            entry_id: entryId,
            decision,
            reference,
            note: noteInput.value,
            image_changed_ok: imageChangedOk.checked,
          });
          showToast(t("done"));
          onChanged();
        },
        { kind: "primary" },
      ),
    ),
  );

  // « Demander plus d'exemples à l'agent » — placed AFTER the resolve row so
  // the resolve button stays the card's first .btn-primary.
  children.push(followupBox(entryId, opts.arbFollowups, onChanged, showToast));

  const card = el("div", { class: "card" }, children);

  // Lazy-load the paleography studio only for arbitration cards; a failure
  // (offline, older browser) degrades to a plain note, never a broken card.
  import("./canvas.js")
    .then((mod) => {
      studioHandle = mod.mountCanvasStudio(studioHost, entry, {
        allArbs: Array.isArray(opts.allArbs) ? opts.allArbs : [],
        onSelectArb: typeof opts.onSelectArb === "function" ? opts.onSelectArb : null,
        readingsEl: readingsList,
        readingsHeading,
        lineTextEl: entry.line_text ? lineTextSpan : null,
        decisionInput,
        pins: Array.isArray(opts.pins) ? opts.pins : [],
        onPinsChanged: typeof opts.onPinsChanged === "function" ? opts.onPinsChanged : null,
      });
    })
    .catch(() => {
      clear(studioHost);
      studioHost.append(el("p", { class: "queue-card-meta", text: t("canvas_unavailable") }));
    });

  return card;
}

// ---------------------------------------------------------------------------
// Tab 2: Searches
// ---------------------------------------------------------------------------

function searchWorkbench(item, onChanged, showToast) {
  const query = (item.payload_json || {}).query || {};
  const facts = (item.payload_json || {}).facts || {};
  const url = safeHttpsUrl(query.url);
  const verdictLabels = {
    found: t("verdict_found"),
    "not-found": t("verdict_not_found"),
    blocked: t("verdict_blocked"),
    skipped: t("verdict_skipped"),
  };
  const noteInput = textArea("note", { placeholder: t("note_placeholder") });
  const controlInput = textInput("control", { placeholder: t("control_placeholder") });

  const verdictButtons = Object.entries(verdictLabels).map(([verdict, label], index) =>
    el(
      "button",
      {
        class: "option-button",
        type: "button",
        onclick: async () => {
          if (verdict === "not-found" && item.task !== "letter" && !controlInput.value.trim()) {
            controlInput.focus();
            showToast(t("control_required"), { kind: "error" });
            return;
          }
          await postJson("answer", {
            item_id: item.id,
            verdict,
            note: noteInput.value,
            control: controlInput.value,
          });
          showToast(t("done"), { undoItemId: item.id });
          onChanged();
        },
      },
      el("span", { class: "option-key", text: String(index + 1) }),
      el("span", { text: label }),
    ),
  );

  const inLink = Array.isArray(query.in_link) ? query.in_link : [];
  const leftOut = Array.isArray(query.left_out) ? query.left_out : [];

  return el(
    "div",
    { class: "card" },
    el("div", {}, el("span", { class: "card-id", text: item.id }), " ", statusBadge(item.status)),
    el("h2", { text: item.title }),
    item.why ? el("p", { class: "queue-card-meta", text: `${t("why")}: ${item.why}` }) : null,
    url
      ? el("a", { class: "link-button", href: url, target: "_blank", rel: "noopener noreferrer", text: t("open_link") })
      : null,
    el(
      "button",
      {
        class: "btn copy-btn",
        type: "button",
        onclick: async () => {
          await copyText(query.query_text || "");
          showToast(t("copied"));
        },
      },
      `${t("copy_query")}: ${query.query_text || ""}`,
    ),
    el(
      "table",
      { class: "kv-table" },
      el("tr", {}, el("th", { text: t("in_link") }), el("td", { text: inLink.join(", ") || "—" })),
      el("tr", {}, el("th", { text: t("left_out") }), el("td", { text: leftOut.join(", ") || "—" })),
      el("tr", {}, el("th", { text: t("manual_steps") }), el("td", { text: query.manual_steps || "" })),
      el(
        "tr",
        {},
        el("th", { text: t("policy_status") }),
        el("td", {}, badge(query.policy_status || "?", "open")),
      ),
      el(
        "tr",
        {},
        el("th", { text: t("link_status") }),
        el("td", {}, badge(query.link_status || "?", "parked")),
      ),
      Object.keys(facts).length > 0
        ? el(
            "tr",
            {},
            el("th", { text: "Facts" }),
            el("td", { text: Object.entries(facts).map(([k, v]) => `${k}=${v}`).join(", ") }),
          )
        : null,
    ),
    el("h3", { text: t("verdict") }),
    el("div", { class: "option-list" }, verdictButtons),
    field(t("control"), controlInput),
    field(t("note"), noteInput),
    el("h3", { text: t("attachments") }),
    dropZone(item, onChanged),
    attachmentList(item, onChanged),
    item.messages && item.messages.length > 0
      ? el("h3", { text: t("timeline") })
      : null,
    item.messages && item.messages.length > 0 ? messageList(item.messages) : null,
  );
}

// ---------------------------------------------------------------------------
// Tab 3: Outreach & Activity
// ---------------------------------------------------------------------------

function outreachWorkbench(item, onChanged, showToast) {
  const isLetter = item.task === "letter";
  const noteInput = textInput("note", { placeholder: t("note_placeholder") });
  const parkReasonInput = textInput("reason", { placeholder: t("park_reason") });
  const replyInput = textArea("reply", { placeholder: t("answer") });

  const actions = [];

  if (isLetter && item.status === "open") {
    actions.push(
      button(
        t("mark_sent"),
        async () => {
          await postJson("sent", { item_id: item.id, note: noteInput.value });
          showToast(t("done"), { undoItemId: item.id });
          onChanged();
        },
        { kind: "primary" },
      ),
    );
  }

  if (item.status === "open") {
    actions.push(
      button(
        t("park"),
        async () => {
          await postJson("park", { item_id: item.id, reason: parkReasonInput.value });
          showToast(t("done"), { undoItemId: item.id });
          onChanged();
        },
      ),
    );
  }

  if (item.status === "parked") {
    actions.push(
      button(
        t("unpark"),
        async () => {
          await postJson("unpark", { item_id: item.id });
          showToast(t("done"), { undoItemId: item.id });
          onChanged();
        },
      ),
    );
  }

  return el(
    "div",
    { class: "card" },
    el("div", {}, el("span", { class: "card-id", text: item.id }), " ", statusBadge(item.status)),
    el("h2", { text: item.title }),
    el(
      "table",
      { class: "kv-table" },
      el("tr", {}, el("th", { text: t("outreach") }), el("td", { text: item.task || "" })),
      el("tr", {}, el("th", { text: t("why") }), el("td", { text: item.why || "—" })),
      item.parked_reason
        ? el("tr", {}, el("th", { text: t("park_reason") }), el("td", { text: item.parked_reason }))
        : null,
    ),
    el("div", { class: "btn-row" }, actions),
    item.status === "open" ? field(t("park_reason"), parkReasonInput) : null,
    field(t("note"), noteInput),
    el("h3", { text: t("answer") }),
    field(t("answer"), replyInput),
    el(
      "div",
      { class: "btn-row" },
      button(
        t("submit"),
        async () => {
          const text = replyInput.value.trim();
          if (!text) {
            replyInput.focus();
            return;
          }
          await postJson("say", { item_id: item.id, text });
          showToast(t("done"));
          onChanged();
        },
        { kind: "primary" },
      ),
    ),
    el("h3", { text: t("timeline") }),
    messageList(item.messages),
  );
}

function leadWorkbench(item, onChanged) {
  return el(
    "div",
    { class: "card" },
    el("div", {}, el("span", { class: "card-id", text: item.id }), " ", statusBadge(item.status)),
    el("h2", { text: item.title }),
    el("h3", { text: t("timeline") }),
    messageList(item.messages),
  );
}

// ---------------------------------------------------------------------------
// Lead modal
// ---------------------------------------------------------------------------

export function openLeadModal(onCreated, onClose) {
  const backdrop = document.getElementById("modal-backdrop");
  const modal = document.getElementById("modal");
  const titleInput = textInput("title", { placeholder: t("lead_title") });
  const textInputEl = textArea("text", { placeholder: t("lead_text_placeholder") });

  function close() {
    backdrop.hidden = true;
    clear(modal);
    onClose();
  }

  clear(modal);
  modal.append(
    el("h2", { text: t("lead_title") }),
    field(t("lead_title"), titleInput),
    field(t("lead_text"), textInputEl, { required: true }),
    el(
      "div",
      { class: "btn-row" },
      button(
        t("lead_submit"),
        async () => {
          const text = textInputEl.value.trim();
          if (!text) {
            textInputEl.focus();
            return;
          }
          const result = await postJson("lead", { title: titleInput.value, text });
          close();
          onCreated(result);
        },
        { kind: "primary" },
      ),
      button(t("close_modal"), close),
    ),
  );
  backdrop.hidden = false;
  titleInput.focus();

  backdrop.onclick = (event) => {
    if (event.target === backdrop) close();
  };
  return { close };
}

// ---------------------------------------------------------------------------
// Confirm modal (replaces native window.confirm)
// ---------------------------------------------------------------------------

export function openConfirmModal(message, onConfirm, onClose) {
  const backdrop = document.getElementById("modal-backdrop");
  const modal = document.getElementById("modal");

  function close() {
    backdrop.hidden = true;
    clear(modal);
    backdrop.onclick = null;
    if (typeof onClose === "function") onClose();
  }

  clear(modal);
  modal.append(
    el("h2", { text: t("confirm_title") }),
    el("p", { text: message }),
    el(
      "div",
      { class: "btn-row" },
      button(
        t("confirm_ok"),
        async () => {
          close();
          await onConfirm();
        },
        { kind: "danger" },
      ),
      button(t("confirm_cancel"), close),
    ),
  );
  backdrop.hidden = false;
  backdrop.onclick = (event) => {
    if (event.target === backdrop) close();
  };
  return { close };
}

// ---------------------------------------------------------------------------
// Phase 2 card (Activity tab): staged modifications ready to apply
// ---------------------------------------------------------------------------

function livingStaleBadge(living) {
  if (!living || !living.stale) return null;
  const reason = t(`living_${living.reason}`) || living.reason || "?";
  return badge(`${t("phase2_living_stale")}: ${reason}`, "parked");
}

function openPhase2ConfirmModal(plan, { onApplied, showToast } = {}) {
  const backdrop = document.getElementById("modal-backdrop");
  const modal = document.getElementById("modal");

  function close() {
    backdrop.hidden = true;
    clear(modal);
    backdrop.onclick = null;
  }

  const files = (Array.isArray(plan.files) ? plan.files : []).filter((file) => file.allowed !== false);
  clear(modal);
  modal.append(
    el("h2", { text: t("phase2_confirm_title") }),
    el("p", { text: t("phase2_confirm_message", { count: files.length }) }),
    el(
      "ul",
      { class: "phase2-confirm-list" },
      files.map((file) =>
        el(
          "li",
          {},
          el("code", { text: String(file.destination ?? "") }),
          " ",
          el("span", { class: "queue-card-meta", text: String(file.sha256 ?? "").slice(0, 12) }),
        ),
      ),
    ),
    el(
      "div",
      { class: "btn-row" },
      button(
        t("phase2_apply"),
        async () => {
          close();
          try {
            const result = await applyPhase2Plan(plan.plan_sha256);
            showToast(t("phase2_applied", { count: result.files_count ?? 0 }));
            if (typeof onApplied === "function") await onApplied(result);
          } catch (error) {
            showToast(`${t("error")}: ${error.message}`, { kind: "error" });
          }
        },
        { kind: "danger" },
      ),
      button(
        t("phase2_copy_plan"),
        async () => {
          await copyText("stemma phase2 plan");
          showToast(t("copied"));
        },
        { small: true },
      ),
      button(t("confirm_cancel"), close),
    ),
  );
  backdrop.hidden = false;
  backdrop.onclick = (event) => {
    if (event.target === backdrop) close();
  };
  return { close };
}

export function phase2Card(plan, { onRefresh, onApplied, showToast } = {}) {
  const card = el("div", { class: "card phase2-card" });
  card.append(
    el(
      "div",
      { class: "phase2-head" },
      el("h3", { text: t("phase2_title") }),
      button(
        t("refresh"),
        async () => {
          if (typeof onRefresh === "function") await onRefresh();
        },
        { small: true },
      ),
    ),
  );
  if (!plan) {
    card.append(el("p", { class: "queue-card-meta", text: t("loading") }));
    return card;
  }
  const readyCount = Number(plan.ready_count ?? 0);
  const blockedCount = Number(plan.blocked_count ?? 0);
  const badges = el(
    "div",
    { class: "phase2-badges" },
    badge(`${t("phase2_ready")}: ${readyCount}`, "open"),
    blockedCount > 0 ? badge(`${t("phase2_blocked")}: ${blockedCount}`, "hitl") : null,
    livingStaleBadge(plan.living_status),
  );
  card.append(badges);
  const warnings = Array.isArray(plan.warnings) ? plan.warnings : [];
  if (warnings.length > 0) {
    card.append(el("ul", { class: "phase2-warnings" }, warnings.map((warning) => el("li", { text: String(warning) }))));
  }
  const files = Array.isArray(plan.files) ? plan.files : [];
  const blocked = files.filter((file) => file.allowed === false);
  if (blocked.length > 0) {
    card.append(
      el(
        "ul",
        { class: "phase2-blockers" },
        blocked.map((file) =>
          el("li", { text: `${file.destination ?? "?"} — ${t("phase2_blocked_dest")}` }),
        ),
      ),
    );
  }
  if (files.length === 0) {
    card.append(el("p", { class: "queue-card-meta", text: t("phase2_no_changes") }));
  }
  const actions = el("div", { class: "btn-row" });
  if (blockedCount > 0) {
    actions.append(
      button(
        t("phase2_copy_plan"),
        async () => {
          await copyText("stemma phase2 plan");
          showToast(t("copied"));
        },
        { small: true },
      ),
    );
  }
  actions.append(
    button(
      t("phase2_apply"),
      () => openPhase2ConfirmModal(plan, { onApplied, showToast }),
      { kind: "primary", small: true, disabled: !(readyCount > 0 && blockedCount === 0) },
    ),
  );
  card.append(actions);
  return card;
}

// ---------------------------------------------------------------------------
// Handoff
// ---------------------------------------------------------------------------

export async function copyHandoff(showToast) {
  const view = await getHandoff();
  await copyText(view.text || "");
  showToast(t("handoff_copied"));
}

// ---------------------------------------------------------------------------
// Workbench dispatcher
// ---------------------------------------------------------------------------

export function renderWorkbench(entry, onChanged, showToast, options) {
  const container = document.getElementById("workbench");
  clear(container);
  if (!entry) {
    container.append(
      el("div", { class: "empty-state" }, el("div", { class: "big", text: "◫" }), el("p", { text: t("empty_workbench") })),
    );
    return;
  }
  const { item, kind } = entry;
  let node;
  if (kind === "hitl") {
    node = hitlWorkbench(item, onChanged, showToast);
  } else if (kind === "arb") {
    node = arbWorkbench(item, onChanged, showToast, options);
  } else if (item.kind === "decision") {
    node = decisionWorkbench(item, onChanged, showToast);
  } else if (item.kind === "search") {
    node = searchWorkbench(item, onChanged, showToast);
  } else if (item.kind === "outreach") {
    node = outreachWorkbench(item, onChanged, showToast);
  } else if (item.kind === "lead") {
    node = leadWorkbench(item, onChanged);
  } else {
    node = el("div", { class: "card" }, el("h2", { text: item.title || item.id }));
  }
  container.append(node);
}
