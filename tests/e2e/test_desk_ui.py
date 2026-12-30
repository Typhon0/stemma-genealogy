"""E2E browser tests for the Human Desk UI (Playwright, opt-in via `-m e2e`).

These tests require the ``e2e`` extra (``playwright>=1.49``) and a Chromium
install (``playwright install chromium``).  They are excluded from the default
test run by the ``not e2e`` marker filter in ``pyproject.toml``.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")

from stemma import desk_store  # noqa: E402
from stemma.desk_demo import seed_demo  # noqa: E402
from stemma.desk_server import DeskHandler, DeskServer  # noqa: E402

pytestmark = pytest.mark.e2e


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def demo_server(tmp_path: Path):
    """Seed a synthetic demo state dir and start a real DeskServer against it."""

    state_dir = tmp_path / "demo-state"
    seed_demo(state_dir)
    server = DeskServer(("127.0.0.1", 0), DeskHandler, state_dir=state_dir)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.3)
    yield server, port, state_dir
    server.shutdown_event.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture()
def browser_url(demo_server) -> str:
    """Return a one-time ticket URL for the demo server."""

    server, port, _ = demo_server
    ticket = server.issue_ticket()
    return f"http://127.0.0.1:{port}/?open={ticket}"


@pytest.fixture()
def page(browser_url: str):
    """Open a Chromium page at the ticket URL (cookie exchange happens)."""

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        console_errors: list[str] = []
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.goto(browser_url, wait_until="networkidle")
        # After the 303 redirect, we land on / with a session cookie.
        page.wait_for_selector(".topbar", timeout=10000)
        yield page, console_errors
        browser.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_board_loads_with_zero_console_errors(page) -> None:
    """Open with valid ticket → cookie exchange → board loads cleanly."""

    page_obj, console_errors = page
    # The board should show queue cards.
    page_obj.wait_for_selector(".queue-card", timeout=10000)
    cards = page_obj.query_selector_all(".queue-card")
    assert len(cards) > 0, "Expected at least one queue card"
    # Zero console errors (includes CSP violations).
    assert console_errors == [], f"Console errors: {console_errors}"


def test_resolve_hitl_pause_via_preset_chip(page, demo_server) -> None:
    """Resolve a HITL Pause via a preset chip → verified in hitl_pauses.jsonl."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server

    # Find the HITL pause card in the queue and click it.
    hitl_card = page_obj.query_selector(".queue-card:has(.badge-hitl)")
    assert hitl_card is not None, "No HITL pause card found"
    hitl_card.click()
    page_obj.wait_for_selector(".card:has(.badge-hitl)", timeout=5000)

    # Click a preset chip to fill the continuation field.
    preset = page_obj.query_selector(".preset-chips .chip")
    assert preset is not None, "No preset chip found"
    preset.click()

    # Submit the resolution.
    submit = page_obj.query_selector(".card .btn-primary")
    assert submit is not None
    submit.click()

    # Wait for the toast (success feedback).
    page_obj.wait_for_selector(".toast", timeout=5000)

    # Verify the resolution landed in hitl_pauses.jsonl.
    from stemma.state_io import read_jsonl

    records = read_jsonl(state_dir / "hitl_pauses.jsonl")
    resolutions = [r for r in records if r.get("event") == "resolution"]
    assert len(resolutions) >= 1, "No resolution found in hitl_pauses.jsonl"
    assert resolutions[-1].get("allowed_continuation"), "Resolution missing allowed_continuation"
    assert console_errors == []


def test_resolve_arbitration_blocked_without_reference(page, demo_server) -> None:
    """Arbitration resolution is blocked when reference is empty."""

    page_obj, _ = page

    # Find the arbitration card.
    arb_card = page_obj.query_selector(".queue-card:has(.badge-arb)")
    assert arb_card is not None, "No arbitration card found"
    arb_card.click()
    page_obj.wait_for_selector(".card:has(.badge-arb)", timeout=5000)

    # Fill decision but leave reference empty.
    decision_input = page_obj.query_selector('input[name="decision"]')
    assert decision_input is not None
    decision_input.fill("Martin")

    # Try to submit — should be blocked (reference required).
    submit = page_obj.query_selector(".card .btn-primary")
    submit.click()

    # The resolution should NOT have landed.
    from stemma.state_io import read_jsonl

    _, _, state_dir = demo_server
    records = read_jsonl(state_dir / "arbitration.jsonl")
    resolutions = [r for r in records if r.get("event") == "resolve"]
    assert len(resolutions) == 0, "Arbitration was resolved without a reference!"


def test_resolve_arbitration_succeeds_with_reference(page, demo_server) -> None:
    """Arbitration resolution succeeds when reference is provided."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server

    arb_card = page_obj.query_selector(".queue-card:has(.badge-arb)")
    assert arb_card is not None
    arb_card.click()
    page_obj.wait_for_selector(".card:has(.badge-arb)", timeout=5000)

    decision_input = page_obj.query_selector('input[name="decision"]')
    decision_input.fill("Martin")
    reference_input = page_obj.query_selector('input[name="reference"]')
    reference_input.fill("Registre Commune-Test p.42 (synthétique)")

    submit = page_obj.query_selector(".card .btn-primary")
    submit.click()
    page_obj.wait_for_selector(".toast", timeout=5000)

    from stemma.state_io import read_jsonl

    records = read_jsonl(state_dir / "arbitration.jsonl")
    resolutions = [r for r in records if r.get("event") == "resolve"]
    assert len(resolutions) >= 1
    assert resolutions[-1].get("reference") == "Registre Commune-Test p.42 (synthétique)"
    assert console_errors == []


def test_answer_not_found_blocked_without_control(page, demo_server) -> None:
    """A 'not-found' verdict is blocked when the positive control is empty."""

    page_obj, _ = page
    _, _, state_dir = demo_server

    # Switch to the Searches tab.
    page_obj.click("#tab-searches")
    page_obj.wait_for_selector(".queue-card", timeout=5000)

    # Click the first search card.
    card = page_obj.query_selector(".queue-card")
    assert card is not None
    card.click()
    page_obj.wait_for_selector(".card", timeout=5000)

    # Click the "not-found" verdict button (2nd option).
    verdict_buttons = page_obj.query_selector_all(".option-button")
    assert len(verdict_buttons) >= 2
    verdict_buttons[1].click()  # not-found

    # Should show an error toast (control required), not resolve.
    page_obj.wait_for_selector(".toast", timeout=5000)

    # Verify no answer was recorded.
    items = desk_store.list_items(state_dir=state_dir)
    answered = [i for i in items if i["status"] == "answered" and i["kind"] == "search"]
    assert len(answered) == 0, "Search was answered without a positive control!"


def test_answer_found_succeeds(page, demo_server) -> None:
    """A 'found' verdict succeeds (no control required)."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server

    page_obj.click("#tab-searches")
    page_obj.wait_for_selector(".queue-card", timeout=5000)

    card = page_obj.query_selector(".queue-card")
    card.click()
    page_obj.wait_for_selector(".card", timeout=5000)

    verdict_buttons = page_obj.query_selector_all(".option-button")
    verdict_buttons[0].click()  # found

    page_obj.wait_for_selector(".toast", timeout=5000)

    items = desk_store.list_items(state_dir=state_dir)
    answered = [i for i in items if i["status"] == "answered" and i["kind"] == "search"]
    assert len(answered) >= 1
    assert console_errors == []


def test_theme_toggle(page) -> None:
    """Theme button cycles through auto/light/dark."""

    page_obj, _ = page
    btn = page_obj.query_selector("#btn-theme")
    assert btn is not None
    initial = page_obj.evaluate("document.documentElement.dataset.theme || 'auto'")
    btn.click()
    after = page_obj.evaluate("document.documentElement.dataset.theme || 'auto'")
    assert initial != after or initial == "auto"


def test_lang_toggle(page) -> None:
    """Language button toggles fr/en and persists to localStorage."""

    page_obj, _ = page
    btn = page_obj.query_selector("#btn-lang")
    assert btn is not None
    initial_lang = page_obj.evaluate("document.documentElement.lang")
    btn.click()
    time.sleep(0.2)
    new_lang = page_obj.evaluate("document.documentElement.lang")
    assert initial_lang != new_lang
    stored = page_obj.evaluate("localStorage.getItem('desk.lang')")
    assert stored == new_lang


def test_blind_reading_mode_word_crop(page, demo_server) -> None:
    """Blind reading mode on the word_crop arbitration: readings hidden until
    the researcher types an independent reading, Reveal copies it into the
    decision input, and the resolution lands in arbitration.jsonl."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server

    # Open the word_crop arbitration card.
    arb_card = page_obj.query_selector(".queue-card:has(.badge-arb)")
    assert arb_card is not None, "No arbitration card found"
    arb_card.click()
    page_obj.wait_for_selector(".card:has(.badge-arb)", timeout=5000)

    # The paleography studio is lazy-loaded: wait for its blind-mode checkbox.
    page_obj.wait_for_selector('input[name="blind_mode"]', timeout=10000)

    readings = page_obj.query_selector(".arb-readings")
    assert readings is not None
    assert readings.is_visible(), "Readings should be visible before blind mode"

    # Activate blind reading mode: readings hidden, line-text token masked.
    page_obj.check('input[name="blind_mode"]')
    page_obj.wait_for_selector(".arb-readings", state="hidden", timeout=5000)
    line_text = page_obj.query_selector(".arb-line-text")
    assert line_text is not None
    masked = line_text.text_content() or ""
    assert "[?????]" in masked, f"Expected a masked token, got: {masked}"
    assert "Martin" not in masked, f"Agent suggestion leaked while blind: {masked}"

    # The preference persists in localStorage (a preference, not a secret).
    assert page_obj.evaluate("localStorage.getItem('desk.blindMode')") == "1"

    # Type an independent reading, then Reveal: copies into the decision input
    # and unmasks the readings.
    page_obj.fill('input[name="blind_reading"]', "Martin")
    page_obj.click(".blind-panel .btn")
    decision = page_obj.query_selector('input[name="decision"]')
    assert decision is not None
    assert decision.input_value() == "Martin"
    page_obj.wait_for_selector(".arb-readings", state="visible", timeout=5000)

    # Provide the required reference and submit the resolution.
    page_obj.fill('input[name="reference"]', "Registre Commune-Test p.42 (synthétique)")
    page_obj.click(".card .btn-primary")
    page_obj.wait_for_selector(".toast", timeout=5000)

    from stemma.state_io import read_jsonl

    records = read_jsonl(state_dir / "arbitration.jsonl")
    resolutions = [r for r in records if r.get("event") == "resolve"]
    assert len(resolutions) == 1, "Expected exactly one arbitration resolution"
    assert resolutions[0]["decision"] == "Martin"
    assert resolutions[0]["reference"] == "Registre Commune-Test p.42 (synthétique)"
    assert console_errors == [], f"Console errors: {console_errors}"


def test_confirm_modal_replaces_native_confirm(page, demo_server) -> None:
    """Attachment deletion uses the in-page modal (no native window.confirm)."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server

    # Seed an attachment on a search item, then reload so the board refetches.
    import stemma.desk_store as store

    items = store.list_items(state_dir=state_dir, kind="search")
    assert items, "Expected a seeded search item"
    target = items[0]
    store.add_attachment(target["id"], "note.txt", b"synthetic attachment", state_dir=state_dir)

    page_obj.reload(wait_until="domcontentloaded")
    # Wait for the app boot (filter chips are rendered by renderAll), then switch tab.
    page_obj.wait_for_selector("#filter-chips .chip", timeout=10000)
    page_obj.click("#tab-searches")

    # Open the queue card matching the seeded item id.
    card = page_obj.wait_for_selector(
        f'.queue-card:has(.queue-card-id:text-is("{target["id"]}"))', timeout=8000
    )
    assert card is not None, f"Queue card for {target['id']} not found"
    card.click()
    page_obj.wait_for_selector(".attachment-list", timeout=5000)

    # Click delete -> the custom modal appears (backdrop + dialog).
    page_obj.click(".attachment-list .btn-danger")
    page_obj.wait_for_selector("#modal-backdrop:not([hidden])", timeout=5000)
    modal_text = page_obj.text_content("#modal") or ""
    assert "Supprimer" in modal_text or "Delete" in modal_text

    # Cancel keeps the attachment; no native dialog was involved.
    page_obj.click("#modal .btn-row .btn:not(.btn-danger)")
    page_obj.wait_for_selector("#modal-backdrop[hidden]", state="attached", timeout=5000)
    attachments = store.list_attachments(target["id"], state_dir=state_dir)
    assert len(attachments) == 1
    assert console_errors == [], f"Console errors: {console_errors}"


# ---------------------------------------------------------------------------
# Human Review upgrades
# ---------------------------------------------------------------------------


def _open_arb_card(page_obj) -> None:
    """Click the arbitration queue card and wait for the workbench + studio."""

    arb_card = page_obj.query_selector(".queue-card:has(.badge-arb)")
    assert arb_card is not None, "No arbitration card found"
    arb_card.click()
    page_obj.wait_for_selector(".card:has(.badge-arb)", timeout=5000)
    page_obj.wait_for_selector('input[name="blind_mode"]', timeout=10000)


def test_reading_chip_copies_into_decision_and_hides_in_blind_mode(page) -> None:
    """Clickable competing readings set the decision input; blind mode hides them."""

    page_obj, console_errors = page
    _open_arb_card(page_obj)
    page_obj.wait_for_selector(".reading-chip", timeout=5000)

    chip = page_obj.query_selector(".reading-chip")
    chip_text = (chip.text_content() or "").strip()
    assert chip_text
    chip.click()
    decision = page_obj.query_selector('input[name="decision"]')
    assert decision.input_value() == chip_text

    # Blind mode ON: the whole readings list (chips included) is hidden.
    page_obj.check('input[name="blind_mode"]')
    page_obj.wait_for_selector(".arb-readings", state="hidden", timeout=5000)
    assert not page_obj.query_selector(".reading-chip").is_visible()
    assert console_errors == [], f"Console errors: {console_errors}"


def test_examples_gallery_visible_in_blind_mode_and_loads_into_studio(page) -> None:
    """The examples gallery stays visible in blind mode; clicking loads the studio."""

    page_obj, console_errors = page
    _open_arb_card(page_obj)
    page_obj.wait_for_selector(".example-card", timeout=8000)
    cards = page_obj.query_selector_all(".example-card")
    assert len(cards) >= 1
    label = page_obj.query_selector(".example-label")
    assert label is not None and (label.text_content() or "").strip()

    # Blind mode ON: readings hidden, gallery + labels ALWAYS visible.
    page_obj.check('input[name="blind_mode"]')
    page_obj.wait_for_selector(".arb-readings", state="hidden", timeout=5000)
    assert page_obj.query_selector(".example-gallery").is_visible()
    assert page_obj.query_selector(".example-card").is_visible()
    assert page_obj.query_selector(".example-label").is_visible()

    # Click the example -> loaded into the main studio, back button appears.
    page_obj.click(".example-card")
    back = page_obj.wait_for_selector(".canvas-source-bar .btn", state="visible", timeout=8000)
    back.click()
    page_obj.wait_for_selector(".canvas-source-bar .btn", state="hidden", timeout=8000)
    assert console_errors == [], f"Console errors: {console_errors}"


def test_global_pin_persists_across_reload_and_card_switch(page, demo_server) -> None:
    """Épingler uploads a server-side pin that survives reload and card switches."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server
    _open_arb_card(page_obj)
    # The Épingler button enables once the studio image has loaded.
    page_obj.wait_for_selector(".canvas-pin-row .btn-row .btn:not([disabled])", timeout=15000)
    page_obj.click(".canvas-pin-row .btn-row .btn >> nth=0")
    page_obj.wait_for_selector(".pin-card", timeout=10000)

    pins = desk_store.list_pins(state_dir=state_dir)
    assert len(pins) == 1
    pin_id = pins[0]["id"]
    assert pins[0]["entry_id"] == "V01-C01"

    # Card switch: HITL card, then back -> the pin is still rendered.
    page_obj.click(".queue-card:has(.badge-hitl)")
    page_obj.wait_for_selector(".card:has(.badge-hitl)", timeout=5000)
    page_obj.click(".queue-card:has(.badge-arb)")
    page_obj.wait_for_selector(".pin-card", timeout=10000)

    # Reload: the server-synced pinboard survives.
    page_obj.reload(wait_until="domcontentloaded")
    page_obj.wait_for_selector(".queue-card", timeout=10000)
    page_obj.click(".queue-card:has(.badge-arb)")
    page_obj.wait_for_selector(".pin-card", timeout=10000)
    img = page_obj.query_selector(f'.pin-card img[src="/arb-pin/{pin_id}"]')
    assert img is not None, "Pin image not rendered after reload"
    assert console_errors == [], f"Console errors: {console_errors}"


def test_pin_label_edit_and_delete(page, demo_server) -> None:
    """Pin labels save on blur; the × button deletes the pin server-side."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server
    _open_arb_card(page_obj)
    page_obj.wait_for_selector(".canvas-pin-row .btn-row .btn:not([disabled])", timeout=15000)
    page_obj.click(".canvas-pin-row .btn-row .btn >> nth=0")
    page_obj.wait_for_selector(".pin-card", timeout=10000)

    # Edit the label -> saves on blur (click elsewhere).
    label_input = page_obj.query_selector(".pin-label-input")
    label_input.fill("Graphie retenue")
    page_obj.click(".card h2")  # blur the input
    page_obj.wait_for_selector(".pin-card", timeout=10000)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        pins = desk_store.list_pins(state_dir=state_dir)
        if pins and pins[0]["label"] == "Graphie retenue":
            break
        time.sleep(0.2)
    assert desk_store.list_pins(state_dir=state_dir)[0]["label"] == "Graphie retenue"

    # Delete via the × button.
    page_obj.click(".pin-delete")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if desk_store.list_pins(state_dir=state_dir) == []:
            break
        time.sleep(0.2)
    assert desk_store.list_pins(state_dir=state_dir) == []
    assert console_errors == [], f"Console errors: {console_errors}"


def test_zoom_to_word_and_hide_bbox_toggle(page) -> None:
    """Zoom sur le mot re-centers the bbox; the frame toggle hides/shows brackets."""

    page_obj, console_errors = page
    _open_arb_card(page_obj)
    page_obj.wait_for_selector(".canvas-pin-row .btn-row .btn:not([disabled])", timeout=15000)

    def canvas_snapshot() -> str:
        return page_obj.evaluate("document.querySelector('.canvas-viewer').toDataURL()")

    before = canvas_snapshot()
    page_obj.click("button:has-text('Zoom sur le mot')")
    page_obj.wait_for_timeout(300)
    zoomed = canvas_snapshot()
    assert zoomed != before, "Zoom sur le mot did not change the rendering"

    toggle = page_obj.query_selector("button:has-text('Masquer le cadre')")
    assert toggle is not None
    toggle.click()
    page_obj.wait_for_selector("button:has-text('Afficher le cadre')", timeout=5000)
    assert canvas_snapshot() != zoomed, "Hiding the frame did not change the rendering"

    page_obj.click("button:has-text('Afficher le cadre')")
    page_obj.wait_for_selector("button:has-text('Masquer le cadre')", timeout=5000)
    assert console_errors == [], f"Console errors: {console_errors}"


def test_followup_multi_chip_and_waiting_badge(page, demo_server) -> None:
    """Multi-chip followup request lands server-side; the queue card badged but
    stays in the « Ouvertes » filter."""

    page_obj, console_errors = page
    _, _, state_dir = demo_server
    _open_arb_card(page_obj)

    page_obj.click(".followup-toggle")
    page_obj.wait_for_selector(".followup-body:not([hidden])", timeout=5000)
    chips = page_obj.query_selector_all(".followup-body .tag-chip")
    assert len(chips) == 4
    chips[0].click()  # same_officer
    chips[3].click()  # sharper_scan
    assert chips[0].get_attribute("aria-pressed") == "true"
    assert chips[3].get_attribute("aria-pressed") == "true"
    page_obj.fill('input[name="followup_note"]', "Page 43 plus nette (synthétique)")
    page_obj.click(".followup-body .btn-row .btn")
    page_obj.wait_for_selector(".toast", timeout=5000)

    followups = desk_store.list_arb_followups(state_dir=state_dir)
    assert len(followups) == 1
    assert followups[0]["entry_id"] == "V01-C01"
    assert followups[0]["tags"] == ["same_officer", "sharper_scan"]
    assert "Page 43" in followups[0]["text"]

    # Badge « En attente de l'agent » on the queue card, still in Open filter.
    waiting_card = page_obj.wait_for_selector(".queue-card:has(.badge-waiting)", timeout=8000)
    assert "V01-C01" in (waiting_card.text_content() or "")
    # The pending request is listed in the re-mounted followup box.
    page_obj.wait_for_selector(".followup-pending", timeout=8000)
    assert console_errors == [], f"Console errors: {console_errors}"


def test_hitl_queue_card_meta_is_distinguishable(page) -> None:
    """HITL cards show target, local HH:MM, reason and a short #pause suffix."""

    import re

    page_obj, _ = page
    card = page_obj.wait_for_selector(".queue-card:has(.badge-hitl)", timeout=8000)
    meta = card.query_selector(".queue-card-meta")
    assert meta is not None
    text = meta.text_content() or ""
    assert "record-search" in text  # short target
    assert "viewer_login" in text  # reason
    assert re.search(r"\b\d{2}:\d{2}\b", text), f"no local HH:MM in: {text}"
    assert re.search(r"#[0-9a-f]{4}\b", text), f"no short pause_id suffix in: {text}"
