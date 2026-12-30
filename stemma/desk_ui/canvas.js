// canvas.js — Lazy-loaded paleography studio for arbitration cards (Lot 3).
// Loaded on demand via dynamic import("./canvas.js") from views.js so
// non-arbitration views never pay for it.  Zero unsafe HTML sinks: all DOM
// via dom.js el() (createElement + textContent), zero inline handlers.

import { el, clear, button, textInput, safeRelativeUrl } from "./dom.js";
import { t } from "./i18n.js";

const MAX_PINNED = 4;
const MAX_WORK_DIM = 1600; // longest side of the filtered working copy
const MIN_SCALE = 0.1;
const MAX_SCALE = 40;
const BLIND_KEY = "desk.blindMode"; // preference only — never a secret
const MASK_TOKEN = "[?????]";
// Mirrors stemma/reading_qa.py UNCERTAIN_TOKEN_RE: [?word], [a|b], [illegible].
const UNCERTAIN_RE = /\[(?:\?[^\]\r\n]+|[^\]\r\n]+\|[^\]\r\n]+|illegible(?::[^\]\r\n]+)?)\]/gi;

function blindModeStored() {
  try {
    return localStorage.getItem(BLIND_KEY) === "1";
  } catch {
    return false;
  }
}

function storeBlindMode(on) {
  try {
    localStorage.setItem(BLIND_KEY, on ? "1" : "0");
  } catch {
    /* private mode: preference simply not persisted */
  }
}

function clampScale(value) {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, value));
}

function slider(labelText, { min, max, step, value, onInput }) {
  const input = el("input", { type: "range", min: String(min), max: String(max), step: String(step), value: String(value) });
  const readout = el("span", { class: "canvas-value", text: String(value) });
  input.addEventListener("input", () => {
    readout.textContent = input.value;
    onInput(Number(input.value));
  });
  const wrap = el(
    "label",
    { class: "canvas-slider" },
    el("span", { text: labelText }),
    input,
    readout,
  );
  return { wrap, input, readout };
}

// ---------------------------------------------------------------------------
// Studio mount
// ---------------------------------------------------------------------------

export function mountCanvasStudio(host, entry, ctx) {
  const options = ctx || {};
  const entryId = entry.id || entry.entry_id || "";
  const state = {
    img: null,
    work: null,
    scale: 1,
    offsetX: 0,
    offsetY: 0,
    tilt: 0,
    contrast: 1,
    brightness: 0,
    invert: false,
    blind: blindModeStored(),
    revealed: false,
    pinned: [],
  };

  // -- view canvas --------------------------------------------------------
  const note = el("p", { class: "canvas-note", text: t("canvas_scan_missing"), hidden: true });
  const viewCanvas = el("canvas", { class: "canvas-viewer" });
  const viewerWrap = el("div", { class: "canvas-viewer-wrap" }, viewCanvas, note);

  function render() {
    const ratio = window.devicePixelRatio || 1;
    const cssWidth = viewCanvas.clientWidth || 640;
    const cssHeight = viewCanvas.clientHeight || 320;
    const width = Math.max(1, Math.round(cssWidth * ratio));
    const height = Math.max(1, Math.round(cssHeight * ratio));
    if (viewCanvas.width !== width || viewCanvas.height !== height) {
      viewCanvas.width = width;
      viewCanvas.height = height;
    }
    const g = viewCanvas.getContext("2d");
    g.save();
    g.clearRect(0, 0, width, height);
    g.translate(width / 2 + state.offsetX * ratio, height / 2 + state.offsetY * ratio);
    g.rotate((state.tilt * Math.PI) / 180);
    g.scale(state.scale, state.scale);
    if (state.work) {
      g.drawImage(state.work, -state.work.width / 2, -state.work.height / 2);
      drawBboxBrackets(g);
    }
    g.restore();
  }

  function bboxPixels() {
    const bbox = entry.bbox;
    if (!bbox || !state.img) return null;
    const nw = state.img.naturalWidth || 1;
    const nh = state.img.naturalHeight || 1;
    let x = Number(bbox.x);
    let y = Number(bbox.y);
    let w = Number(bbox.w);
    let h = Number(bbox.h);
    if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) return null;
    if (bbox.unit === "normalized") {
      x *= nw;
      y *= nh;
      w *= nw;
      h *= nh;
    }
    return { x, y, w, h };
  }

  function drawBboxBrackets(g) {
    const box = bboxPixels();
    if (!box || !state.work || !state.img) return;
    const sx = state.work.width / (state.img.naturalWidth || 1);
    const sy = state.work.height / (state.img.naturalHeight || 1);
    // Image pixels -> centered work-canvas coordinates.
    const left = box.x * sx - state.work.width / 2;
    const top = box.y * sy - state.work.height / 2;
    const right = left + box.w * sx;
    const bottom = top + box.h * sy;
    const arm = Math.max(4, Math.min((right - left) * 0.3, (bottom - top) * 0.3, 40));
    g.save();
    g.strokeStyle = "#a83232";
    g.lineWidth = 2.5 / state.scale;
    g.beginPath();
    // Top-left, top-right, bottom-right, bottom-left corner brackets.
    g.moveTo(left, top + arm); g.lineTo(left, top); g.lineTo(left + arm, top);
    g.moveTo(right - arm, top); g.lineTo(right, top); g.lineTo(right, top + arm);
    g.moveTo(right, bottom - arm); g.lineTo(right, bottom); g.lineTo(right - arm, bottom);
    g.moveTo(left + arm, bottom); g.lineTo(left, bottom); g.lineTo(left, bottom - arm);
    g.stroke();
    g.restore();
  }

  // -- readability filters (non-destructive pixel pass on a working copy) --
  function applyFilters() {
    if (!state.img) return;
    const img = state.img;
    const fit = Math.min(1, MAX_WORK_DIM / Math.max(img.naturalWidth || 1, img.naturalHeight || 1));
    const w = Math.max(1, Math.round((img.naturalWidth || 1) * fit));
    const h = Math.max(1, Math.round((img.naturalHeight || 1) * fit));
    if (!state.work) state.work = document.createElement("canvas");
    state.work.width = w;
    state.work.height = h;
    const wctx = state.work.getContext("2d");
    wctx.drawImage(img, 0, 0, w, h);
    if (state.contrast !== 1 || state.brightness !== 0 || state.invert) {
      const imageData = wctx.getImageData(0, 0, w, h);
      const data = imageData.data;
      const c = state.contrast;
      const b = state.brightness;
      for (let i = 0; i < data.length; i += 4) {
        let r = (data[i] - 128) * c + 128 + b;
        let gr = (data[i + 1] - 128) * c + 128 + b;
        let bl = (data[i + 2] - 128) * c + 128 + b;
        if (state.invert) {
          r = 255 - r;
          gr = 255 - gr;
          bl = 255 - bl;
        }
        data[i] = r < 0 ? 0 : r > 255 ? 255 : r;
        data[i + 1] = gr < 0 ? 0 : gr > 255 ? 255 : gr;
        data[i + 2] = bl < 0 ? 0 : bl > 255 ? 255 : bl;
      }
      wctx.putImageData(imageData, 0, 0);
    }
    render();
  }

  // -- image loading: /arb-scan/<id>, then /arb-crop/<id>/<i>, else note ---
  // Fetch-first with a strict raster MIME check: non-raster responses (SVG,
  // octet-stream, missing files) are skipped cleanly without decode errors,
  // and the existing /arb-crop/ thumbnails rendered by views.js stay visible.
  const RASTER_MIMES = new Set(["image/png", "image/jpeg", "image/webp"]);

  async function loadImage() {
    const candidates = [];
    if (entry.image_path) {
      candidates.push(safeRelativeUrl(`/arb-scan/${encodeURIComponent(entryId)}`));
    }
    const cropPaths = Array.isArray(entry.crop_paths) ? entry.crop_paths : [];
    cropPaths.forEach((_, index) => {
      candidates.push(safeRelativeUrl(`/arb-crop/${encodeURIComponent(entryId)}/${index}`));
    });
    for (const url of candidates) {
      if (!url) continue;
      let blob = null;
      try {
        const response = await fetch(url, { credentials: "same-origin" });
        if (!response.ok) continue;
        const mime = (response.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
        if (!RASTER_MIMES.has(mime)) continue;
        blob = await response.blob();
      } catch {
        continue;
      }
      const objectUrl = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(objectUrl);
        state.img = img;
        note.hidden = true;
        pinButton.disabled = false;
        applyFilters();
      };
      img.onerror = () => {
        URL.revokeObjectURL(objectUrl);
        note.hidden = false;
        pinButton.disabled = true;
        render();
      };
      img.src = objectUrl;
      return;
    }
    note.hidden = false;
    pinButton.disabled = true;
    render();
  }

  // -- pan / zoom / pinch ---------------------------------------------------
  const pointers = new Map();
  let drag = null;
  let pinch = null;

  function pointerDistance() {
    const pts = [...pointers.values()];
    if (pts.length < 2) return 0;
    return Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
  }

  viewCanvas.addEventListener("pointerdown", (event) => {
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 1) {
      drag = { startX: event.clientX, startY: event.clientY, ox: state.offsetX, oy: state.offsetY };
    } else if (pointers.size === 2) {
      drag = null;
      pinch = { dist: pointerDistance(), scale: state.scale };
    }
    try {
      viewCanvas.setPointerCapture(event.pointerId);
    } catch {
      /* capture is best-effort */
    }
  });
  viewCanvas.addEventListener("pointermove", (event) => {
    if (!pointers.has(event.pointerId)) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pinch && pointers.size === 2 && pinch.dist > 0) {
      state.scale = clampScale((pinch.scale * pointerDistance()) / pinch.dist);
      render();
    } else if (drag && pointers.size === 1) {
      state.offsetX = drag.ox + (event.clientX - drag.startX);
      state.offsetY = drag.oy + (event.clientY - drag.startY);
      render();
    }
  });
  const endPointer = (event) => {
    pointers.delete(event.pointerId);
    if (pointers.size < 2) pinch = null;
    if (pointers.size === 0) drag = null;
  };
  viewCanvas.addEventListener("pointerup", endPointer);
  viewCanvas.addEventListener("pointercancel", endPointer);
  viewCanvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      zoomBy(event.deltaY < 0 ? 1.15 : 1 / 1.15);
    },
    { passive: false },
  );

  function zoomBy(factor) {
    state.scale = clampScale(state.scale * factor);
    render();
  }

  // -- toolbar: zoom buttons + tilt slider ---------------------------------
  const zoomOutBtn = el("button", {
    class: "btn btn-small",
    type: "button",
    "aria-label": t("canvas_zoom_out"),
    text: "−",
    onclick: () => zoomBy(1 / 1.25),
  });
  const zoomInBtn = el("button", {
    class: "btn btn-small",
    type: "button",
    "aria-label": t("canvas_zoom_in"),
    text: "+",
    onclick: () => zoomBy(1.25),
  });
  const tilt = slider(t("canvas_tilt"), {
    min: -15,
    max: 15,
    step: 0.5,
    value: 0,
    onInput: (value) => {
      state.tilt = value;
      render();
    },
  });
  const toolbar = el("div", { class: "canvas-toolbar" }, zoomOutBtn, zoomInBtn, tilt.wrap);

  // -- readability controls --------------------------------------------------
  const contrast = slider(t("canvas_contrast"), {
    min: 0.5,
    max: 2,
    step: 0.05,
    value: 1,
    onInput: (value) => {
      state.contrast = value;
      applyFilters();
    },
  });
  const brightness = slider(t("canvas_brightness"), {
    min: -100,
    max: 100,
    step: 5,
    value: 0,
    onInput: (value) => {
      state.brightness = value;
      applyFilters();
    },
  });
  const invertBox = el("input", { type: "checkbox", name: "canvas_invert" });
  invertBox.addEventListener("change", () => {
    state.invert = invertBox.checked;
    applyFilters();
  });
  const resetBtn = button(t("canvas_reset"), () => {
    state.scale = 1;
    state.offsetX = 0;
    state.offsetY = 0;
    state.tilt = 0;
    state.contrast = 1;
    state.brightness = 0;
    state.invert = false;
    tilt.input.value = "0";
    tilt.readout.textContent = "0";
    contrast.input.value = "1";
    contrast.readout.textContent = "1";
    brightness.input.value = "0";
    brightness.readout.textContent = "0";
    invertBox.checked = false;
    applyFilters();
  });
  const controls = el(
    "div",
    { class: "canvas-controls" },
    contrast.wrap,
    brightness.wrap,
    el("label", { class: "checkbox-field" }, invertBox, t("canvas_invert")),
    resetBtn,
  );

  // -- blind reading mode ----------------------------------------------------
  const blindCheckbox = el("input", { type: "checkbox", name: "blind_mode" });
  blindCheckbox.checked = state.blind;
  const blindInput = textInput("blind_reading", { placeholder: t("canvas_blind_placeholder") });
  const blindNote = el("p", { class: "queue-card-meta", text: t("canvas_blind_hidden"), hidden: true });
  const revealBtn = button(t("canvas_blind_reveal"), () => {
    const reading = blindInput.value.trim();
    if (!reading) {
      blindInput.focus();
      return;
    }
    if (options.decisionInput) options.decisionInput.value = reading;
    state.revealed = true;
    applyBlindMode();
  });
  const blindPanel = el(
    "div",
    { class: "blind-panel", hidden: true },
    blindNote,
    el("div", { class: "field" }, el("label", { text: t("canvas_blind_placeholder") }), blindInput),
    el("div", { class: "btn-row" }, revealBtn),
  );

  function blindEligible() {
    const kind = entry.kind || "reading";
    return (kind === "word_crop" || kind === "reading") && entry.status !== "resolved";
  }

  function applyBlindMode() {
    const active = state.blind && !state.revealed && blindEligible();
    if (options.readingsEl) options.readingsEl.hidden = active;
    if (options.readingsHeading) options.readingsHeading.hidden = active;
    if (options.lineTextEl) {
      const original = typeof entry.line_text === "string" ? entry.line_text : "";
      options.lineTextEl.textContent = active ? original.replace(UNCERTAIN_RE, MASK_TOKEN) : original;
    }
    blindPanel.hidden = !active;
  }

  blindCheckbox.addEventListener("change", () => {
    state.blind = blindCheckbox.checked;
    state.revealed = false;
    storeBlindMode(state.blind);
    applyBlindMode();
  });
  const blindRow = el(
    "label",
    { class: "checkbox-field" },
    blindCheckbox,
    t("canvas_blind_mode"),
  );

  // -- pinned reference snippets ---------------------------------------------
  const pinNote = el("p", { class: "canvas-note", hidden: true });
  const pinnedList = el("div", { class: "pinned-list" });
  const pinButton = button(t("canvas_pin"), () => pinSample());
  pinButton.disabled = true;

  function pinSample() {
    if (!state.work) return;
    if (state.pinned.length >= MAX_PINNED) {
      pinNote.textContent = t("canvas_pin_full");
      pinNote.hidden = false;
      return;
    }
    pinNote.hidden = true;
    const size = 140;
    const pin = document.createElement("canvas");
    pin.width = size;
    pin.height = size;
    const pctx = pin.getContext("2d");
    // Capture the centered slice of what the researcher currently sees.
    const side = Math.max(1, Math.floor(Math.min(viewCanvas.width, viewCanvas.height) * 0.5));
    const sx = Math.floor((viewCanvas.width - side) / 2);
    const sy = Math.floor((viewCanvas.height - side) / 2);
    pctx.drawImage(viewCanvas, sx, sy, side, side, 0, 0, size, size);
    const record = { canvas: pin, card: null };
    const removeBtn = el("button", {
      class: "btn btn-small pinned-remove",
      type: "button",
      "aria-label": t("canvas_pin_remove"),
      text: "×",
      onclick: () => removePin(record),
    });
    record.card = el("div", { class: "pinned-card" }, pin, removeBtn);
    state.pinned.push(record);
    pinnedList.append(record.card);
  }

  function removePin(record) {
    state.pinned = state.pinned.filter((item) => item !== record);
    if (record.card) record.card.remove();
  }

  const pinRow = el(
    "div",
    { class: "canvas-pin-row" },
    pinButton,
    pinNote,
    el("h4", { class: "canvas-pinned-title", text: t("canvas_pinned") }),
    pinnedList,
  );

  // -- sibling word jump -------------------------------------------------------
  function siblingEntries() {
    const all = Array.isArray(options.allArbs) ? options.allArbs : [];
    const myId = entryId;
    const myImage = entry.image_path || null;
    if (!myImage) return [];
    return all.filter((other) => {
      const otherId = other.id || other.entry_id;
      if (!otherId || otherId === myId) return false;
      if (other.status === "resolved") return false;
      return (other.image_path || null) === myImage;
    });
  }

  const siblings = siblingEntries();
  const siblingRow =
    siblings.length > 0 && typeof options.onSelectArb === "function"
      ? el(
          "div",
          { class: "sibling-chips" },
          el("span", { class: "queue-card-meta", text: t("canvas_siblings") }),
          siblings.map((other) =>
            el("button", {
              class: "chip",
              type: "button",
              text: String(other.id || other.entry_id),
              onclick: () => options.onSelectArb(other),
            }),
          ),
        )
      : null;

  // -- assemble ------------------------------------------------------------------
  clear(host);
  host.append(
    el("h3", { text: t("canvas_studio") }),
    viewerWrap,
    toolbar,
    controls,
    blindRow,
    blindPanel,
    pinRow,
    siblingRow,
  );
  applyBlindMode();
  loadImage();
  render();
  return { render, applyFilters };
}
