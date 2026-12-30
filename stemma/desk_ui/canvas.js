// canvas.js — Lazy-loaded paleography studio for arbitration cards (Lot 3).
// Loaded on demand via dynamic import("./canvas.js") from views.js so
// non-arbitration views never pay for it.  Zero unsafe HTML sinks: all DOM
// via dom.js el() (createElement + textContent), zero inline handlers.
//
// Human Review upgrades: server-synced global pinboard (POST /api/pin,
// survives reload and is visible across devices), precision controls on the
// red bbox (zoom-to-word, hide/show frame, reset view) and active-source
// switching (loadSource for gallery examples, back to the main word).

import { el, clear, button, textInput, safeRelativeUrl } from "./dom.js";
import { t } from "./i18n.js";
import { uploadPin, updatePinLabel, deletePin } from "./api.js";

const MAX_PINS = 12; // mirrors stemma/desk_store.py MAX_PINS
const MAX_WORK_DIM = 1600; // longest side of the filtered working copy
const MIN_SCALE = 0.1;
const MAX_SCALE = 40;
const BLIND_KEY = "desk.blindMode"; // preference only — never a secret
const MASK_TOKEN = "[?????]";
const BBOX_COLOR = "#a83232";
const ZOOM_MARGIN = 0.35; // ~35% margin around the bbox when zooming to the word
const RASTER_MIMES = new Set(["image/png", "image/jpeg", "image/webp"]);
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
  const mainBbox = entry.bbox && typeof entry.bbox === "object" ? entry.bbox : null;
  const pins = Array.isArray(options.pins) ? options.pins : [];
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
    activeBbox: mainBbox,
    showBbox: true,
    viewingExample: false,
    exampleLabel: "",
    pinError: "",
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
    const bbox = state.activeBbox;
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
    if (!state.showBbox) return;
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
    g.strokeStyle = BBOX_COLOR;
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

  // -- image loading: main source (/arb-scan/, /arb-crop/) or example source --
  // Fetch-first with a strict raster MIME check: non-raster responses (SVG,
  // octet-stream, missing files) are skipped cleanly without decode errors.

  function mainCandidates() {
    const candidates = [];
    if (entry.image_path) {
      candidates.push({ url: `/arb-scan/${encodeURIComponent(entryId)}`, bbox: mainBbox, label: "", example: false });
    }
    const cropPaths = Array.isArray(entry.crop_paths) ? entry.crop_paths : [];
    cropPaths.forEach((_, index) => {
      candidates.push({ url: `/arb-crop/${encodeURIComponent(entryId)}/${index}`, bbox: null, label: "", example: false });
    });
    return candidates;
  }

  async function fetchRasterImage(url) {
    const safe = safeRelativeUrl(url);
    if (!safe) return null;
    let blob = null;
    try {
      const response = await fetch(safe, { credentials: "same-origin" });
      if (!response.ok) return null;
      const mime = (response.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
      if (!RASTER_MIMES.has(mime)) return null;
      blob = await response.blob();
    } catch {
      return null;
    }
    return new Promise((resolve) => {
      const objectUrl = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(objectUrl);
        resolve(img);
      };
      img.onerror = () => {
        URL.revokeObjectURL(objectUrl);
        resolve(null);
      };
      img.src = objectUrl;
    });
  }

  async function loadSource({ url, bbox = null, label = "", example = false }) {
    const img = await fetchRasterImage(url);
    if (!img) return false;
    state.img = img;
    state.activeBbox = bbox && typeof bbox === "object" ? bbox : null;
    state.viewingExample = Boolean(example);
    state.exampleLabel = example ? String(label || "") : "";
    state.scale = 1;
    state.offsetX = 0;
    state.offsetY = 0;
    note.hidden = true;
    applyFilters();
    // Example sources open zoomed on their bbox; the main source keeps the
    // original full-view behavior (the « Zoom sur le mot » button is manual).
    if (example && state.activeBbox) zoomToBbox();
    refreshChrome();
    return true;
  }

  async function loadMainSource() {
    for (const candidate of mainCandidates()) {
      if (await loadSource(candidate)) return true;
    }
    state.img = null;
    state.work = null;
    state.activeBbox = mainBbox;
    state.viewingExample = false;
    state.exampleLabel = "";
    note.hidden = false;
    render();
    refreshChrome();
    return false;
  }

  // Center the active bbox in the viewport with ~35% margin.
  function zoomToBbox() {
    const box = bboxPixels();
    if (!box || !state.work || !state.img) return;
    const ratio = window.devicePixelRatio || 1;
    const vw = Math.max(1, viewCanvas.width);
    const vh = Math.max(1, viewCanvas.height);
    const sx = state.work.width / (state.img.naturalWidth || 1);
    const sy = state.work.height / (state.img.naturalHeight || 1);
    const bw = Math.max(1, box.w * sx);
    const bh = Math.max(1, box.h * sy);
    const fit = Math.min((vw * (1 - ZOOM_MARGIN)) / bw, (vh * (1 - ZOOM_MARGIN)) / bh);
    state.scale = clampScale(fit);
    const cx = (box.x + box.w / 2) * sx - state.work.width / 2;
    const cy = (box.y + box.h / 2) * sy - state.work.height / 2;
    state.offsetX = (-cx * state.scale) / ratio;
    state.offsetY = (-cy * state.scale) / ratio;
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

  // -- sliders (tilt + readability) ------------------------------------------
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

  // -- toolbar: zoom + precision controls on the red bbox ---------------------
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
  const zoomWordBtn = button(t("canvas_zoom_word"), () => zoomToBbox(), { small: true });
  const bboxToggleBtn = button(t("canvas_hide_bbox"), () => {
    state.showBbox = !state.showBbox;
    refreshPrecisionControls();
    render();
  }, { small: true });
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
  }, { small: true });
  const toolbar = el(
    "div",
    { class: "canvas-toolbar" },
    zoomOutBtn,
    zoomInBtn,
    zoomWordBtn,
    bboxToggleBtn,
    resetBtn,
    tilt.wrap,
  );

  function refreshPrecisionControls() {
    zoomWordBtn.disabled = !bboxPixels();
    bboxToggleBtn.textContent = state.showBbox ? t("canvas_hide_bbox") : t("canvas_show_bbox");
  }

  const controls = el(
    "div",
    { class: "canvas-controls" },
    contrast.wrap,
    brightness.wrap,
    el("label", { class: "checkbox-field" }, invertBox, t("canvas_invert")),
  );

  // -- active source bar (example inspection -> back to main word) -------------
  const sourceLabel = el("span", { class: "queue-card-meta", hidden: true });
  const backBtn = button(t("canvas_back_to_word"), () => loadMainSource(), { small: true });
  backBtn.hidden = true;
  const sourceBar = el("div", { class: "canvas-source-bar" }, sourceLabel, backBtn);

  function refreshSourceBar() {
    backBtn.hidden = !state.viewingExample;
    sourceLabel.hidden = !state.viewingExample;
    sourceLabel.textContent = state.viewingExample ? state.exampleLabel : "";
  }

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

  // -- global server-synced pinboard -------------------------------------------
  // Pins arrive via ctx.pins (board snapshot) and refresh on SSE/actions: the
  // studio re-mounts on board refresh, so pins survive reload and stay visible
  // across devices (PC and phone).

  function notifyPinsChanged() {
    if (typeof options.onPinsChanged === "function") return options.onPinsChanged();
    return Promise.resolve();
  }

  const pinNote = el("p", { class: "canvas-note", hidden: true });
  const pinGrid = el("div", { class: "pin-grid" });
  const pinButton = button(t("canvas_pin"), () => pinSample());
  const plancheBtn = button(t("canvas_download_board"), () => downloadPlanche(), { small: true });

  function refreshPinNote() {
    if (state.pinError) {
      pinNote.textContent = state.pinError;
      pinNote.hidden = false;
      return;
    }
    if (pins.length >= MAX_PINS) {
      pinNote.textContent = t("canvas_pin_full");
      pinNote.hidden = false;
      return;
    }
    pinNote.hidden = true;
  }

  function refreshPinButton() {
    pinButton.disabled = !state.img || pins.length >= MAX_PINS;
    plancheBtn.disabled = pins.length === 0;
    refreshPinNote();
  }

  function refreshChrome() {
    refreshSourceBar();
    refreshPrecisionControls();
    refreshPinButton();
  }

  function captureCenteredSquare(size = 480) {
    // The centered square of what the researcher currently sees (filters
    // included — the working copy carries them), at any active source.
    const side = Math.max(1, Math.floor(Math.min(viewCanvas.width, viewCanvas.height) * 0.5));
    const sx = Math.floor((viewCanvas.width - side) / 2);
    const sy = Math.floor((viewCanvas.height - side) / 2);
    const shot = document.createElement("canvas");
    shot.width = size;
    shot.height = size;
    shot.getContext("2d").drawImage(viewCanvas, sx, sy, side, side, 0, 0, size, size);
    return shot;
  }

  function pinSample() {
    if (!state.img) return;
    if (pins.length >= MAX_PINS) {
      refreshPinNote();
      return;
    }
    state.pinError = "";
    const shot = captureCenteredSquare();
    shot.toBlob(async (blob) => {
      if (!blob) return;
      try {
        await uploadPin(blob, { entryId, label: state.viewingExample ? state.exampleLabel : "" });
        await notifyPinsChanged();
      } catch (error) {
        state.pinError = String((error && error.message) || error);
        refreshPinNote();
      }
    }, "image/png");
  }

  function renderPinGrid() {
    clear(pinGrid);
    for (const pin of pins) {
      const pinId = Number(pin.id);
      const labelInput = el("input", {
        class: "pin-label-input",
        type: "text",
        value: String(pin.label || ""),
        maxlength: "60",
        placeholder: t("canvas_pin_label"),
        "aria-label": t("canvas_pin_label"),
      });
      const saveLabel = async () => {
        const value = labelInput.value.trim();
        if (value === String(pin.label || "")) return;
        try {
          await updatePinLabel(pinId, value);
          await notifyPinsChanged();
        } catch (error) {
          state.pinError = String((error && error.message) || error);
          refreshPinNote();
        }
      };
      labelInput.addEventListener("blur", saveLabel);
      labelInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          labelInput.blur();
        }
      });
      const removeBtn = el("button", {
        class: "btn btn-small pin-delete",
        type: "button",
        "aria-label": t("canvas_pin_remove"),
        text: "×",
        onclick: async () => {
          try {
            await deletePin(pinId);
            await notifyPinsChanged();
          } catch (error) {
            state.pinError = String((error && error.message) || error);
            refreshPinNote();
          }
        },
      });
      pinGrid.append(
        el(
          "div",
          { class: "pin-card" },
          el("img", {
            class: "pin-thumb",
            src: safeRelativeUrl(`/arb-pin/${pinId}`),
            alt: String(pin.label || `${t("canvas_pin")} ${pinId}`),
            loading: "lazy",
          }),
          pin.entry_id ? el("span", { class: "pin-source-badge", text: String(pin.entry_id) }) : null,
          labelInput,
          removeBtn,
        ),
      );
    }
  }

  async function downloadPlanche() {
    if (pins.length === 0) return;
    plancheBtn.disabled = true;
    try {
      const images = await Promise.all(pins.map((pin) => fetchRasterImage(`/arb-pin/${Number(pin.id)}`)));
      const loaded = [];
      images.forEach((img, index) => {
        if (img) loaded.push({ img, pin: pins[index] });
      });
      if (loaded.length === 0) return;
      const cell = 240;
      const labelH = 30;
      const gap = 12;
      const cols = Math.min(loaded.length, 4);
      const rows = Math.ceil(loaded.length / cols);
      const board = document.createElement("canvas");
      board.width = gap + cols * (cell + gap);
      board.height = gap + rows * (cell + labelH + gap);
      const g = board.getContext("2d");
      g.fillStyle = "#f6f4ef";
      g.fillRect(0, 0, board.width, board.height);
      g.fillStyle = "#2b2620";
      g.font = "14px sans-serif";
      loaded.forEach(({ img, pin }, index) => {
        const col = index % cols;
        const row = Math.floor(index / cols);
        const x = gap + col * (cell + gap);
        const y = gap + row * (cell + labelH + gap);
        const nw = img.naturalWidth || 1;
        const nh = img.naturalHeight || 1;
        const fit = Math.min(cell / nw, cell / nh);
        const w = nw * fit;
        const h = nh * fit;
        g.drawImage(img, x + (cell - w) / 2, y + (cell - h) / 2, w, h);
        g.fillText(String(pin.label || pin.entry_id || ""), x, y + cell + 20, cell);
      });
      const blob = await new Promise((resolve) => board.toBlob(resolve, "image/png"));
      if (!blob) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = "planche-epingles.png";
      document.body.append(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } finally {
      plancheBtn.disabled = pins.length === 0;
    }
  }

  const pinRow = el(
    "div",
    { class: "canvas-pin-row" },
    el("div", { class: "btn-row" }, pinButton, plancheBtn),
    pinNote,
    el("h4", { class: "canvas-pinned-title", text: t("canvas_pinned") }),
    pinGrid,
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
    sourceBar,
    toolbar,
    controls,
    blindRow,
    blindPanel,
    pinRow,
    siblingRow,
  );
  renderPinGrid();
  applyBlindMode();
  refreshChrome();
  loadMainSource();
  render();
  return { render, applyFilters, loadSource, loadMainSource, zoomToBbox };
}
