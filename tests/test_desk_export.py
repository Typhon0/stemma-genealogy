"""Lot 3 tests: offline HTML export, idempotent import, schema v1->v2 migration.

Pure stdlib + pytest only — NO Pillow (CI runs ``uv sync --extra dev``).
Synthetic fixtures only (Jean Dupont, Marie Martin, Commune-Test, example.test).
PNG fixtures are generated with zlib/struct, never committed as binaries.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import struct
import zlib
from pathlib import Path

import pytest

from stemma import arbitration, desk_store, hitl
from stemma.cli import main
from stemma.desk_export import (
    MAX_CROP_BYTES,
    MAX_IMPORT_ROWS,
    export_offline_html,
    import_offline_answers,
)
from stemma.desk_store import DeskError
from stemma.state_io import read_jsonl

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _png_bytes(width: int, height: int, rgb: tuple[int, int, int] = (240, 234, 216)) -> bytes:
    """Build a minimal valid 8-bit RGB PNG with pure stdlib (no Pillow)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = bytes(rgb) * width
    raw = b"".join(b"\x00" + row for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _write_png(path: Path, width: int = 60, height: int = 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_png_bytes(width, height))
    return path


def _seed_word_crop(state_dir: Path, crop_paths: list[Path], image_path: Path | None = None) -> dict:
    """Open one synthetic word_crop arbitration entry (no Pillow crops)."""

    return arbitration.add_entry(
        "V01-C01",
        "nom_mere",
        "Quelle est la graphie exacte du nom de la mère ?",
        readings=["Martin", "Martine"],
        kind="word_crop",
        bbox={"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.2, "unit": "normalized"},
        image_path=str(image_path) if image_path else None,
        crop_paths=[str(path) for path in crop_paths],
        line_text="épouse de Jean Dupont, née [?Martin|Martine] à Commune-Test",
        state_dir=state_dir,
        generate_crops=False,
    )


def _extract_csp(html: str) -> str:
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
    assert match is not None, "CSP meta tag missing"
    return match.group(1)


def _extract_inline_script(html: str) -> str:
    match = re.search(r"<script>(.*?)</script>", html, re.DOTALL)
    assert match is not None, "inline script missing"
    return match.group(1)


# ---------------------------------------------------------------------------
# Export: CSP, crops, symlink & scan policy
# ---------------------------------------------------------------------------


def test_export_csp_hash_matches_independently_recomputed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    csp = _extract_csp(html)
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "img-src data:" in csp
    assert "style-src 'unsafe-inline'" in csp
    digest_match = re.search(r"script-src 'sha256-([^']+)'", csp)
    assert digest_match is not None
    digest = digest_match.group(1)
    # Recompute the hash independently over the exact inline script bytes.
    script = _extract_inline_script(html)
    recomputed = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    assert digest == recomputed
    assert result["csp_sha256"] == digest
    assert "innerHTML" not in html
    assert "outerHTML" not in html
    assert "eval(" not in html


def test_export_embeds_valid_raster_crop_as_data_uri(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    crop = _write_png(state_dir / "arbitration-crops" / "word.png")
    _seed_word_crop(state_dir, [crop])
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    assert result["embedded_crops"] == 1
    assert result["omitted_crops"] == []
    encoded = base64.b64encode(crop.read_bytes()).decode("ascii")
    assert f"data:image/png;base64,{encoded}" in html


def test_export_omits_crop_over_500kib_cleanly(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    big = state_dir / "arbitration-crops" / "big.png"
    big.parent.mkdir(parents=True)
    # Valid PNG magic + padding past the 500 KiB cap (never decoded here).
    big.write_bytes(_png_bytes(60, 40) + b"\x00" * MAX_CROP_BYTES)
    assert big.stat().st_size > MAX_CROP_BYTES
    _seed_word_crop(state_dir, [big])
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    assert result["embedded_crops"] == 0
    assert len(result["omitted_crops"]) == 1
    omitted = result["omitted_crops"][0]
    assert omitted["entry_id"] == "V01-C01"
    assert omitted["crop"] == "big.png"
    assert "cap" in omitted["reason"]
    # Explicit note inside the HTML card, and no data URI for the big crop.
    assert "crop omitted" in html
    assert base64.b64encode(big.read_bytes()[:256]).decode("ascii") not in html


def test_export_never_embeds_full_page_scan(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    scan = _write_png(state_dir / "arbitration-crops" / "scan.png", 80, 60)
    crop = _write_png(state_dir / "arbitration-crops" / "word.png", 30, 20)
    _seed_word_crop(state_dir, [crop], image_path=scan)
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    assert result["embedded_crops"] == 1
    scan_b64 = base64.b64encode(scan.read_bytes()).decode("ascii")
    crop_b64 = base64.b64encode(crop.read_bytes()).decode("ascii")
    assert scan_b64 not in html, "full-page image_path scan must NEVER be embedded"
    assert crop_b64 in html
    # Even a tiny scan alone (no crops) embeds nothing.
    out2 = tmp_path / "export2.html"
    arbitration_state = tmp_path / "state2"
    arbitration_state.mkdir()
    scan2 = _write_png(arbitration_state / "scan.png", 10, 10)
    _seed_word_crop(arbitration_state, [], image_path=scan2)
    result2 = export_offline_html(out2, state_dir=arbitration_state)
    assert result2["embedded_crops"] == 0
    assert base64.b64encode(scan2.read_bytes()).decode("ascii") not in out2.read_text(encoding="utf-8")


def test_export_refuses_symlinked_crop_cleanly(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    real = _write_png(state_dir / "arbitration-crops" / "real.png")
    link = state_dir / "arbitration-crops" / "link.png"
    try:
        os.symlink(real, link)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    _seed_word_crop(state_dir, [link])
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)

    assert result["embedded_crops"] == 0
    assert len(result["omitted_crops"]) == 1
    assert "symlink" in result["omitted_crops"][0]["reason"]


def test_export_refuses_non_raster_crop(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    text_file = state_dir / "arbitration-crops" / "notes.txt"
    text_file.parent.mkdir(parents=True)
    text_file.write_text("not an image", encoding="utf-8")
    _seed_word_crop(state_dir, [text_file])
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)

    assert result["embedded_crops"] == 0
    assert len(result["omitted_crops"]) == 1
    assert "non-raster" in result["omitted_crops"][0]["reason"]


def test_export_escapes_script_breakout_and_line_separators(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desk_store.enqueue_decision(
        title="Piège </script><script>alert(1)</script> et séparateur \u2028 ligne",
        options=["Martin", "Martine"],
        state_dir=state_dir,
    )
    out = tmp_path / "export.html"

    export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    # Only the two legitimate closing tags (data block + inline JS) remain.
    assert html.count("</script>") == 2
    assert "<\\/script>" in html
    assert "\u2028" not in html
    assert "\\u2028" in html


# ---------------------------------------------------------------------------
# Export: advisory living-person check (masked only)
# ---------------------------------------------------------------------------


def test_export_living_warnings_masked_no_plaintext_leak(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "living_people.json").write_text(
        json.dumps([{"given": "Jean", "surname": "Dupont", "full_name": "Jean Dupont"}]),
        encoding="utf-8",
    )
    desk_store.enqueue_decision(
        title="Graphie de Jean Dupont à vérifier",
        options=["Martin", "Martine"],
        state_dir=state_dir,
    )
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)
    html = out.read_text(encoding="utf-8")

    assert result["living_warnings"], "expected at least one masked living warning"
    warnings_json = json.dumps(result["living_warnings"], ensure_ascii=False)
    assert "Jean Dupont" not in warnings_json, "plaintext living name leaked into living_warnings"
    masked = {warning["masked_match"] for warning in result["living_warnings"]}
    assert masked == {"J... D..."}
    for warning in result["living_warnings"]:
        assert set(warning) == {"where", "masked_match", "snippet_hash"}
    # Subtle warning banner present in the HTML, without plaintext names.
    assert 'class="banner"' in html
    banner = re.search(r'<div class="banner"[^>]*>(.*?)</div>', html, re.DOTALL)
    assert banner is not None
    assert "Jean Dupont" not in banner.group(1)


def test_export_living_check_skipped_without_registry(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desk_store.enqueue_decision(title="Graphie de Jean Dupont", options=["A", "B"], state_dir=state_dir)
    out = tmp_path / "export.html"

    result = export_offline_html(out, state_dir=state_dir)

    assert result["living_warnings"] == []
    assert 'class="banner"' not in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Import: idempotent round-trip through the live validation functions
# ---------------------------------------------------------------------------


def _seed_import_state(state_dir: Path) -> dict[str, str]:
    """Seed one item per importable action; return their IDs."""

    search = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    other_search = desk_store.enqueue_search(site="geneanet", surname="Moreau", state_dir=state_dir)
    decision = desk_store.enqueue_decision(title="Graphie ?", options=["Martin", "Martine"], state_dir=state_dir)
    letter = desk_store.enqueue_search(
        site="ad02",
        task="letter",
        surname="Dupont",
        title="Demande de relevé — Commune-Test",
        human_because="Courrier postal requis",
        state_dir=state_dir,
    )
    pause = hitl.record_pause(
        portal="familysearch",
        target="record-search",
        tab_url="https://example.test/login",
        reason="viewer_login",
        message="Connexion requise.",
        state_dir=state_dir,
    )
    _seed_word_crop(state_dir, [])
    return {
        "search": search["id"],
        "other_search": other_search["id"],
        "decision": decision["id"],
        "letter": letter["id"],
        "pause": pause["pause_id"],
        "arb": "V01-C01",
    }


def _roundtrip_payload(ids: dict[str, str]) -> dict:
    return {
        "desk_answers": [
            {"key": "k-answer", "action": "answer", "item_id": ids["search"], "verdict": "found", "note": "vu"},
            {"key": "k-choose", "action": "choose", "item_id": ids["decision"], "choice": "Martin"},
            {"key": "k-sent", "action": "sent", "item_id": ids["letter"], "note": "poste"},
            {"key": "k-park", "action": "park", "item_id": ids["other_search"], "reason": "attente"},
            {
                "key": "k-hitl",
                "action": "resolve-hitl",
                "pause_id": ids["pause"],
                "allowed_continuation": "manual_done",
            },
            {"key": "k-bad-control", "action": "answer", "item_id": ids["other_search"], "verdict": "not-found"},
            {"key": "k-bad-ref", "action": "resolve-arb", "entry_id": ids["arb"], "decision": "Martin"},
            {"action": "park", "item_id": ids["other_search"]},
            {
                "key": "k-arb",
                "action": "resolve-arb",
                "entry_id": ids["arb"],
                "decision": "Martin",
                "reference": "Registre Commune-Test p.42 (synthétique)",
            },
        ]
    }


def test_import_roundtrip_idempotent_and_refused_rows(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    ids = _seed_import_state(state_dir)
    payload = _roundtrip_payload(ids)
    source = tmp_path / "reponses.json"
    source.write_text(json.dumps(payload), encoding="utf-8")

    first = import_offline_answers(source, state_dir=state_dir)
    assert first["imported"] == 6
    assert first["skipped_duplicates"] == 0
    assert len(first["refused"]) == 3
    refused_keys = {row["key"] for row in first["refused"]}
    assert refused_keys == {"k-bad-control", "k-bad-ref", ""}
    errors = " | ".join(row["error"] for row in first["refused"])
    assert "positive control" in errors
    assert "reference" in errors
    assert "key" in errors

    # Refused rows are NOT recorded in imported_keys.
    assert not desk_store.has_imported_key("k-bad-control", state_dir=state_dir)
    assert not desk_store.has_imported_key("k-bad-ref", state_dir=state_dir)
    assert desk_store.has_imported_key("k-answer", state_dir=state_dir)

    # Re-importing the same file: everything valid is skipped, nothing duplicated.
    second = import_offline_answers(source, state_dir=state_dir)
    assert second["imported"] == 0
    assert second["skipped_duplicates"] == 6
    assert len(second["refused"]) == 3

    arb_records = read_jsonl(state_dir / "arbitration.jsonl")
    assert len([r for r in arb_records if r.get("event") == "resolve"]) == 1
    hitl_records = read_jsonl(state_dir / "hitl_pauses.jsonl")
    assert len([r for r in hitl_records if r.get("event") == "resolution"]) == 1
    conn = sqlite3.connect(str(state_dir / "desk.db"))
    try:
        answer_events = conn.execute("SELECT COUNT(*) FROM events WHERE event_type = 'answer'").fetchone()[0]
        choose_events = conn.execute("SELECT COUNT(*) FROM events WHERE event_type = 'choose'").fetchone()[0]
        sent_events = conn.execute("SELECT COUNT(*) FROM events WHERE event_type = 'sent'").fetchone()[0]
        park_events = conn.execute("SELECT COUNT(*) FROM events WHERE event_type = 'park'").fetchone()[0]
        keys = conn.execute("SELECT COUNT(*) FROM imported_keys").fetchone()[0]
    finally:
        conn.close()
    assert (answer_events, choose_events, sent_events, park_events) == (1, 1, 1, 1)
    assert keys == 6

    # The valid rows actually applied through the live validation functions.
    assert desk_store.get_item(ids["search"], state_dir=state_dir)["status"] == "answered"
    assert desk_store.get_item(ids["decision"], state_dir=state_dir)["answer_json"]["choice"] == "Martin"
    assert desk_store.get_item(ids["letter"], state_dir=state_dir)["answer_json"]["sent"] is True
    assert desk_store.get_item(ids["other_search"], state_dir=state_dir)["status"] == "parked"
    assert hitl.get_active_pauses(state_dir=state_dir) == []
    resolved = arbitration.resolved_entries(state_dir=state_dir)
    assert len(resolved) == 1
    assert resolved[0]["reference"] == "Registre Commune-Test p.42 (synthétique)"


def test_import_accepts_dict_and_raw_json_string(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    ids = _seed_import_state(state_dir)
    payload = {"desk_answers": [{"key": "k-say", "action": "say", "item_id": ids["search"], "text": "Vu au registre"}]}

    via_dict = import_offline_answers(payload, state_dir=state_dir)
    assert via_dict["imported"] == 1
    via_string = import_offline_answers(json.dumps({"desk_answers": [
        {"key": "k-say-2", "action": "say", "item_id": ids["search"], "text": "-bis"},
    ]}), state_dir=state_dir)
    assert via_string["imported"] == 1
    messages = desk_store.get_item(ids["search"], state_dir=state_dir)["messages"]
    assert len([m for m in messages if m["role"] == "human"]) == 2


def test_import_validation_errors(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    with pytest.raises(DeskError):
        import_offline_answers({"nope": []}, state_dir=state_dir)
    with pytest.raises(DeskError):
        import_offline_answers({"desk_answers": "not-a-list"}, state_dir=state_dir)
    with pytest.raises(DeskError):
        import_offline_answers(
            {
                "desk_answers": [
                    {"key": f"k{i}", "action": "park", "item_id": "S001"} for i in range(MAX_IMPORT_ROWS + 1)
                ]
            },
            state_dir=state_dir,
        )
    with pytest.raises(DeskError):
        import_offline_answers("not json at all", state_dir=state_dir)
    with pytest.raises(DeskError):
        import_offline_answers(42, state_dir=state_dir)


def test_import_unknown_action_and_unknown_item_refused(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    payload = {
        "desk_answers": [
            {"key": "k1", "action": "explode", "item_id": "S001"},
            {"key": "k2", "action": "park", "item_id": "S999"},
            {"key": "k3", "action": "park", "item_id": "S001", "reason": "ok"},
        ]
    }
    result = import_offline_answers(payload, state_dir=state_dir)
    assert result["imported"] == 1
    assert len(result["refused"]) == 2
    assert "unknown action" in result["refused"][0]["error"]
    assert "Unknown desk item" in result["refused"][1]["error"]


# ---------------------------------------------------------------------------
# desk_store schema v1 -> v2 migration
# ---------------------------------------------------------------------------


def test_schema_v1_to_v3_migration_preserves_data(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "desk.db"
    conn = sqlite3.connect(str(db_path))
    try:
        # Rebuild a genuine v1 database: every current base table except
        # imported_keys (v2) and the v3 arb_followups/arb_pins tables.
        for statement in desk_store._SCHEMA_STATEMENTS:
            if "imported_keys" in statement:
                continue
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO items (id, kind, status, title, created_at, updated_at)"
            " VALUES ('S001', 'search', 'open', 'Legacy item',"
            " '2024-01-01T00:00:00+00:00', '2024-01-01T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    # Reads on the unmigrated v1 DB must not crash on the missing tables.
    assert desk_store.has_imported_key("k1", state_dir=state_dir) is False
    assert desk_store.list_pins(state_dir=state_dir) == []
    assert desk_store.list_arb_followups(state_dir=state_dir) == []

    # First write migrates v1 -> v3 additively.
    desk_store.enqueue_search(site="geneanet", surname="Martin", state_dir=state_dir)

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "imported_keys" in tables
        assert "arb_followups" in tables
        assert "arb_pins" in tables
        legacy = conn.execute("SELECT title, status FROM items WHERE id = 'S001'").fetchone()
        assert legacy == ("Legacy item", "open")
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2
    finally:
        conn.close()

    # Idempotency helpers work on the migrated database.
    assert desk_store.record_imported_key("k1", "S002", state_dir=state_dir) is True
    assert desk_store.record_imported_key("k1", "S002", state_dir=state_dir) is False
    assert desk_store.has_imported_key("k1", state_dir=state_dir) is True
    assert desk_store.has_imported_key("k2", state_dir=state_dir) is False


def test_schema_version_constant_is_three() -> None:
    assert desk_store.SCHEMA_VERSION == 3


# ---------------------------------------------------------------------------
# CLI smoke tests
# ---------------------------------------------------------------------------


def test_cli_desk_export_and_import(tmp_path: Path, config, capsys: pytest.CaptureFixture[str]) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    out = tmp_path / "desk-export.html"

    assert main(["--root", str(config.root), "desk", "export", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert '"csp_sha256"' in printed
    assert out.is_file()
    assert "Content-Security-Policy" in out.read_text(encoding="utf-8")

    answers = tmp_path / "reponses.json"
    answers.write_text(
        json.dumps({"desk_answers": [{"key": "cli-1", "action": "answer", "item_id": item["id"], "verdict": "found"}]}),
        encoding="utf-8",
    )
    assert main(["--root", str(config.root), "desk", "import", str(answers)]) == 0
    assert '"imported": 1' in capsys.readouterr().out
    # Re-import: duplicate skipped, still exit 0 (no refused rows).
    assert main(["--root", str(config.root), "desk", "import", str(answers)]) == 0
    assert '"skipped_duplicates": 1' in capsys.readouterr().out


def test_cli_desk_import_stdin_and_refused_exit_code(
    tmp_path: Path, config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)

    good = json.dumps(
        {"desk_answers": [{"key": "stdin-1", "action": "park", "item_id": item["id"], "reason": "attente"}]}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(good))
    assert main(["--root", str(config.root), "desk", "import", "-"]) == 0
    assert '"imported": 1' in capsys.readouterr().out

    bad = json.dumps(
        {"desk_answers": [{"key": "stdin-2", "action": "answer", "item_id": item["id"], "verdict": "not-found"}]}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(bad))
    assert main(["--root", str(config.root), "desk", "import", "-"]) == 1
    assert '"refused"' in capsys.readouterr().out
