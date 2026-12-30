// views.js — renders the 3 desk tabs. All DOM via dom.js el() (zero unsafe HTML sinks).

import { el, clear, badge, field, textInput, textArea, button, safeHttpsUrl, safeRelativeUrl } from "./dom.js";
import { t } from "./i18n.js";
import { postJson, uploadFile, getHandoff } from "./api.js";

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
          async () => {
            // eslint-disable-next-line no-alert
            if (!window.confirm(t("confirm_delete"))) return;
            await postJson("delete-file", { attachment_id: att.id });
            onChanged();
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

export function queueCard(entry, selected, onSelect) {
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
        ? [item.reason, item.refusal_kind].filter(Boolean).join(" · ")
        : item.kind === "word_crop"
          ? `${t("word_crop")} · ${item.field || ""}`
          : item.field || "";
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

  const links = Array.isArray(pause.suggested_links) ? pause.suggested_links : [];
  const linkButtons = links
    .map((link) => {
      const url = safeHttpsUrl(typeof link === "string" ? link : link.url);
      if (!url) return null;
      const label = typeof link === "string" ? url : link.label || link.name || url;
      return el("a", { class: "link-button", href: url, target: "_blank", rel: "noopener noreferrer", text: label });
    })
    .filter(Boolean);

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
      el("tr", {}, el("th", { text: t("hitl_reason") }), el("td", { text: pause.reason || "" })),
      pause.refusal_kind
        ? el("tr", {}, el("th", { text: t("hitl_refusal_kind") }), el("td", { text: pause.refusal_kind }))
        : null,
    ),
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

function arbWorkbench(entry, onChanged, showToast) {
  const entryId = entry.id || entry.entry_id;
  const isWordCrop = entry.kind === "word_crop";
  const readings = Array.isArray(entry.readings) ? entry.readings : [];
  const cropPaths = Array.isArray(entry.crop_paths) ? entry.crop_paths : [];
  const decisionInput = textInput("decision", { placeholder: t("decision_placeholder") });
  const referenceInput = textInput("reference", { placeholder: t("reference_placeholder"), required: true });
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
    el("h3", { text: t("competing_readings") }),
    el(
      "ul",
      { class: "reading-list" },
      readings.map((reading) =>
        el("li", { text: typeof reading === "string" ? reading : reading.text || JSON.stringify(reading) }),
      ),
    ),
    entry.line_text ? el("p", {}, el("strong", { text: `${t("line_text")}: ` }), entry.line_text) : null,
    entry.gedcom_consequence
      ? el("p", {}, el("strong", { text: `${t("gedcom_consequence")}: ` }), entry.gedcom_consequence)
      : null,
    thumbs.length > 0 ? el("div", { class: "crop-thumbs" }, thumbs) : null,
    scanLink,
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

  return el("div", { class: "card" }, children);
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
          await navigator.clipboard.writeText(query.query_text || "");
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
// Handoff
// ---------------------------------------------------------------------------

export async function copyHandoff(showToast) {
  const view = await getHandoff();
  await navigator.clipboard.writeText(view.text || "");
  showToast(t("handoff_copied"));
}

// ---------------------------------------------------------------------------
// Workbench dispatcher
// ---------------------------------------------------------------------------

export function renderWorkbench(entry, onChanged, showToast) {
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
    node = arbWorkbench(item, onChanged, showToast);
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
