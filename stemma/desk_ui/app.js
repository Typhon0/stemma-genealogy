// app.js — bootstrap: board + sites, theme, i18n, SSE, keyboard, toasts.

import { el, clear } from "./dom.js";
import { t, initI18n, getLang, toggleLang } from "./i18n.js";
import { getBoard, getSites, getPhase2Plan, postJson, connectEvents } from "./api.js";
import { queueCard, renderWorkbench, openLeadModal, copyHandoff, phase2Card } from "./views.js";

const state = {
  board: null,
  sites: [],
  tab: "decisions",
  filter: "open",
  selected: null,
  theme: "auto",
  phase2Plan: null,
};

// ---------------------------------------------------------------------------
// Theme
// ---------------------------------------------------------------------------

function applyTheme() {
  const stored = localStorage.getItem("desk.theme") || "auto";
  state.theme = stored;
  if (stored === "light" || stored === "dark") {
    document.documentElement.dataset.theme = stored;
  } else {
    delete document.documentElement.dataset.theme;
  }
  const btn = document.getElementById("btn-theme");
  if (btn) btn.textContent = stored === "auto" ? "◐" : stored === "dark" ? "☾" : "☀";
}

function cycleTheme() {
  const order = ["auto", "light", "dark"];
  const next = order[(order.indexOf(state.theme) + 1) % order.length];
  localStorage.setItem("desk.theme", next);
  applyTheme();
}

// ---------------------------------------------------------------------------
// Toast
// ---------------------------------------------------------------------------

function showToast(message, { kind = "info", undoItemId = null } = {}) {
  const region = document.getElementById("toast-region");
  const children = [el("span", { text: message })];
  if (undoItemId) {
    children.push(
      el(
        "button",
        {
          type: "button",
          onclick: async () => {
            await postJson("undo", { item_id: undoItemId });
            toast.remove();
            refresh();
          },
        },
        t("undo_available"),
      ),
    );
  }
  const toast = el("div", { class: `toast toast-${kind}` }, children);
  region.append(toast);
  setTimeout(() => toast.remove(), 7000);
}

// ---------------------------------------------------------------------------
// Board rendering
// ---------------------------------------------------------------------------

function boardEntries() {
  const board = state.board;
  if (!board) return [];
  const entries = [];
  for (const pause of board.hitl_pauses || []) {
    entries.push({ item: pause, kind: "hitl", tab: "decisions", status: "open" });
  }
  for (const arb of board.arbitrations || []) {
    if (arb.status === "resolved") continue;
    entries.push({ item: arb, kind: "arb", tab: "decisions", status: "open" });
  }
  for (const item of board.items || []) {
    let tab = "activity";
    if (item.kind === "decision") tab = "decisions";
    else if (item.kind === "search") tab = "searches";
    entries.push({ item, kind: "item", tab, status: item.status });
  }
  return entries;
}

function filteredEntries() {
  return boardEntries().filter((entry) => {
    if (entry.tab !== state.tab) return false;
    if (state.filter === "all") return true;
    if (state.filter === "open") return entry.status === "open";
    return entry.status === state.filter;
  });
}

function renderQueue() {
  const list = document.getElementById("queue-list");
  clear(list);
  if (state.tab === "activity") {
    list.append(
      phase2Card(state.phase2Plan, {
        onRefresh: refreshPhase2Plan,
        onApplied: async () => {
          await refreshPhase2Plan();
          await refresh();
        },
        showToast,
      }),
    );
    list.append(
      el(
        "div",
        { class: "btn-row queue-actions" },
        el(
          "button",
          {
            class: "btn btn-primary btn-small",
            type: "button",
            onclick: () => openLeadModal(refresh, () => {}),
          },
          t("add_lead"),
        ),
        el(
          "button",
          {
            class: "btn btn-small",
            type: "button",
            onclick: () => copyHandoff(showToast),
          },
          t("copy_handoff"),
        ),
      ),
    );
  }
  const entries = filteredEntries();
  if (entries.length === 0) {
    list.append(el("div", { class: "empty-state" }, el("p", { text: t("empty_queue") })));
    return;
  }
  for (const entry of entries) {
    const id = entry.item.id || entry.item.pause_id || entry.item.entry_id;
    const selectedId = state.selected ? state.selected.item.id || state.selected.item.pause_id || state.selected.item.entry_id : null;
    list.append(
      queueCard(entry, id === selectedId, (selected) => {
        state.selected = selected;
        renderQueue();
        renderSelected();
      }, { arbFollowups: (state.board && state.board.arb_followups) || [] }),
    );
  }
}

// Workbench render with the arbitration context (sibling jumps + lazy studio)
// plus the global pinboard and open arb followups from the board snapshot.
function renderSelected() {
  renderWorkbench(state.selected, refresh, showToast, {
    allArbs: (state.board && state.board.arbitrations) || [],
    onSelectArb: selectArbEntry,
    pins: (state.board && state.board.pins) || [],
    arbFollowups: (state.board && state.board.arb_followups) || [],
    onPinsChanged: refresh,
  });
}

// Jump directly to a sibling arbitration entry sharing the same scan image.
function selectArbEntry(arbItem) {
  const targetId = arbItem.id || arbItem.entry_id;
  const entry = boardEntries().find(
    (candidate) => candidate.kind === "arb" && (candidate.item.id || candidate.item.entry_id) === targetId,
  );
  if (!entry) return;
  state.selected = entry;
  renderQueue();
  renderSelected();
}

function renderFilterChips() {
  const container = document.getElementById("filter-chips");
  clear(container);
  const filters = ["open", "answered", "parked", "closed", "all"];
  for (const filter of filters) {
    container.append(
      el(
        "button",
        {
          class: "chip",
          type: "button",
          "aria-pressed": state.filter === filter ? "true" : "false",
          onclick: () => {
            state.filter = filter;
            renderFilterChips();
            renderQueue();
          },
        },
        t(`filter_${filter}`),
      ),
    );
  }
}

function autoSelectFirst() {
  if (state.selected || window.innerWidth <= 760) return;
  const entries = filteredEntries();
  if (entries.length > 0) state.selected = entries[0];
}

function renderTabs() {
  for (const tab of ["decisions", "searches", "activity"]) {
    const btn = document.getElementById(`tab-${tab}`);
    if (!btn) continue;
    btn.textContent = t(`tab_${tab}`);
    btn.setAttribute("aria-selected", state.tab === tab ? "true" : "false");
    btn.onclick = () => {
      state.tab = tab;
      state.selected = null;
      autoSelectFirst();
      renderTabs();
      renderQueue();
      renderSelected();
      if (tab === "activity") refreshPhase2Plan();
    };
  }
}

// Fetch the compact phase-2 plan (auto on Activity tab open + explicit refresh).
async function refreshPhase2Plan() {
  try {
    state.phase2Plan = await getPhase2Plan();
  } catch (error) {
    state.phase2Plan = null;
    showToast(`${t("error")}: ${error.message}`, { kind: "error" });
  }
  if (state.tab === "activity") renderQueue();
}

function renderStaleBanner() {
  const banner = document.getElementById("stale-banner");
  if (state.board && state.board.stale_code) {
    banner.textContent = t("stale_code");
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

// ---------------------------------------------------------------------------
// Data loading
// ---------------------------------------------------------------------------

async function refresh() {
  try {
    state.board = await getBoard();
    renderStaleBanner();
    if (state.selected) {
      // Re-resolve the selected entry against fresh data.
      const id = state.selected.item.id || state.selected.item.pause_id || state.selected.item.entry_id;
      const fresh = boardEntries().find(
        (entry) => (entry.item.id || entry.item.pause_id || entry.item.entry_id) === id,
      );
      state.selected = fresh || null;
    }
    autoSelectFirst();
    renderQueue();
    renderSelected();
  } catch (error) {
    showToast(`${t("error")}: ${error.message}`, { kind: "error" });
  }
}

// ---------------------------------------------------------------------------
// Keyboard shortcuts
// ---------------------------------------------------------------------------

function wireKeyboard() {
  document.addEventListener("keydown", (event) => {
    const tag = event.target.tagName;
    const inField = tag === "INPUT" || tag === "TEXTAREA";

    if (event.key === "Escape") {
      const backdrop = document.getElementById("modal-backdrop");
      if (backdrop && !backdrop.hidden) {
        backdrop.hidden = true;
        return;
      }
      if (inField) event.target.blur();
      return;
    }

    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      const form = event.target.closest(".card");
      if (form) {
        const primary = form.querySelector(".btn-primary");
        if (primary) {
          event.preventDefault();
          primary.click();
        }
      }
      return;
    }

    if (inField) return;

    if (event.key === "j" || event.key === "J") {
      moveSelection(1);
    } else if (event.key === "k" || event.key === "K") {
      moveSelection(-1);
    } else if (/^[1-9]$/.test(event.key)) {
      const buttons = document.querySelectorAll("#workbench .option-button");
      const index = Number(event.key) - 1;
      if (buttons[index]) buttons[index].click();
    }
  });
}

function moveSelection(delta) {
  const entries = filteredEntries();
  if (entries.length === 0) return;
  const currentId = state.selected
    ? state.selected.item.id || state.selected.item.pause_id || state.selected.item.entry_id
    : null;
  let index = entries.findIndex(
    (entry) => (entry.item.id || entry.item.pause_id || entry.item.entry_id) === currentId,
  );
  index = index < 0 ? 0 : Math.min(entries.length - 1, Math.max(0, index + delta));
  state.selected = entries[index];
  renderQueue();
  renderSelected();
}

// ---------------------------------------------------------------------------
// Bootstrap
// ---------------------------------------------------------------------------

async function main() {
  applyTheme();

  let board = null;
  try {
    board = await getBoard();
    state.board = board;
  } catch {
    showToast(t("error"), { kind: "error" });
  }

  initI18n(board ? board.lang : "fr");

  try {
    const sites = await getSites();
    state.sites = sites.sites || [];
  } catch {
    /* sites are decorative */
  }

  document.getElementById("btn-theme").addEventListener("click", cycleTheme);
  document.getElementById("btn-lang").addEventListener("click", () => {
    toggleLang();
    renderAll();
  });

  wireKeyboard();
  renderAll();

  connectEvents(
    () => refresh(),
    (status) => {
      document.body.dataset.sync = status;
    },
  );
}

function renderAll() {
  document.querySelector(".skip-link").textContent = t("skip");
  document.getElementById("btn-lang").textContent = getLang() === "fr" ? "FR" : "EN";
  autoSelectFirst();
  renderTabs();
  renderFilterChips();
  renderQueue();
  renderSelected();
  renderStaleBanner();
}

main();
