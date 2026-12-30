"""Living registry auto-refresh, manual preservation, status, and redaction tests.

Synthetic fixtures only (Jean Dupont, Marie Martin, Commune-Test).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path

import pytest

from stemma import desk_store, living, phase2
from stemma.phase2 import Phase2Error, apply_phase2, plan_phase2

LIVING_GEDCOM_V1 = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1990
0 TRLR
"""

LIVING_GEDCOM_V2 = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1990
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 BIRT
2 DATE 1 JAN 1995
0 TRLR
"""

TODAY = date(2025, 6, 1)


def _write_gedcom(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _stage_gedcom(config, text: str) -> Path:
    staged = config.staging_path / "data" / "tree.ged"
    return _write_gedcom(staged, text)


# ---------------------------------------------------------------------------
# from_tree(write=True): manual entry preservation
# ---------------------------------------------------------------------------


def test_add_living_person_tags_source_manual(tmp_path: Path) -> None:
    state = tmp_path / "state"
    entry = living.add_living_person("Lucas Dupont", state_dir=state)
    assert entry["source"] == "manual"
    stored = living.load_living_list(state_dir=state)
    assert stored[0]["source"] == "manual"


def test_from_tree_preserves_source_manual_entries(tmp_path: Path) -> None:
    ged = _write_gedcom(tmp_path / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    living.add_living_person("Lucas Dupont", state_dir=state)
    result = living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    entries = living.load_living_list(state_dir=state)
    assert {entry["full_name"] for entry in entries} == {"Jean Dupont", "Marie Martin", "Lucas Dupont"}
    lucas = next(entry for entry in entries if entry["full_name"] == "Lucas Dupont")
    assert lucas["source"] == "manual"
    assert "xref" not in lucas
    assert result["count"] == 3
    # Non-sensitive meta sidecar written next to the registry.
    meta = json.loads((state / living.LIVING_META_FILE).read_text(encoding="utf-8"))
    assert meta["count"] == 3
    assert meta["gedcom_sha256"] == hashlib.sha256(ged.read_bytes()).hexdigest()
    assert meta["gedcom_size"] == ged.stat().st_size
    assert meta["gedcom_mtime_ns"] == ged.stat().st_mtime_ns
    assert meta["updated_at"]
    assert "Jean" not in json.dumps(meta) and "Dupont" not in json.dumps(meta)


def test_from_tree_preserves_legacy_no_xref_entries(tmp_path: Path) -> None:
    ged = _write_gedcom(tmp_path / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    state.mkdir()
    legacy = [{"given": "Anna", "surname": "Durand", "full_name": "Anna Durand", "masked": "A... D..."}]
    (state / living.LIVING_FILE).write_text(json.dumps(legacy), encoding="utf-8")
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    entries = living.load_living_list(state_dir=state)
    assert "Anna Durand" in {entry["full_name"] for entry in entries}
    anna = next(entry for entry in entries if entry["full_name"] == "Anna Durand")
    assert "xref" not in anna
    # The registry stays a plain JSON list (backwards compatible).
    assert isinstance(json.loads((state / living.LIVING_FILE).read_text(encoding="utf-8")), list)


def test_from_tree_manual_wins_and_merges_xref(tmp_path: Path) -> None:
    ged = _write_gedcom(tmp_path / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    entries = living.load_living_list(state_dir=state)
    jean_tree = next(entry for entry in entries if entry["full_name"] == "Jean Dupont")
    assert jean_tree["xref"] == "@I1@"
    # Replace the tree entry with a manual duplicate that lacks an xref.
    manual = {
        "given": "Jean",
        "surname": "Dupont",
        "full_name": "Jean Dupont",
        "masked": "J... D...",
        "source": "manual",
    }
    others = [entry for entry in entries if entry["full_name"] != "Jean Dupont"]
    living.save_living_list([*others, manual], state_dir=state)
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    entries = living.load_living_list(state_dir=state)
    jeans = [entry for entry in entries if entry["full_name"] == "Jean Dupont"]
    assert len(jeans) == 1
    assert jeans[0]["source"] == "manual"
    assert jeans[0]["xref"] == "@I1@"  # xref merged from the GEDCOM entry
    # A second refresh keeps the manual entry (still tagged manual).
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    jeans = [entry for entry in living.load_living_list(state_dir=state) if entry["full_name"] == "Jean Dupont"]
    assert len(jeans) == 1 and jeans[0]["source"] == "manual"


# ---------------------------------------------------------------------------
# living_status
# ---------------------------------------------------------------------------


def test_living_status_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    state = tmp_path / "state"
    state.mkdir()
    assert living.living_status(state_dir=state) == {
        "exists": False,
        "count": 0,
        "stale": True,
        "updated_at": None,
        "reason": "missing",
    }


def test_living_status_meta_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.save_living_list(
        [{"given": "Jean", "surname": "Dupont", "full_name": "Jean Dupont", "masked": "J... D..."}],
        state_dir=state,
    )
    assert living.living_status(state_dir=state) == {
        "exists": True,
        "count": 1,
        "stale": True,
        "updated_at": None,
        "reason": "meta_missing",
    }


def test_living_status_ok_without_rehashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    ged = _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)

    def raiser(path: object) -> str:
        raise AssertionError("sha256_file must not be called when the stat is unchanged")

    monkeypatch.setattr(living, "sha256_file", raiser)
    status = living.living_status(state_dir=state)
    assert status["exists"] is True
    assert status["stale"] is False
    assert status["reason"] == "ok"
    assert status["count"] == 2
    assert status["updated_at"]


def test_living_status_stat_change_same_content_still_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    ged = _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    st = ged.stat()
    os.utime(ged, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    # Stat differs -> SHA-256 fallback -> same content -> still ok.
    status = living.living_status(state_dir=state)
    assert status["stale"] is False
    assert status["reason"] == "ok"


def test_living_status_gedcom_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    ged = _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    _write_gedcom(ged, LIVING_GEDCOM_V1)
    status = living.living_status(state_dir=state)
    assert status["stale"] is True
    assert status["reason"] == "gedcom_changed"
    assert status["count"] == 2  # still read live from the registry


def test_living_status_count_is_live_after_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    ged = _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    living.add_living_person("Lucas Dupont", state_dir=state)
    status = living.living_status(state_dir=state)
    assert status["count"] == 3  # live from living_people.json, never meta["count"]
    meta = json.loads((state / living.LIVING_META_FILE).read_text(encoding="utf-8"))
    assert meta["count"] == 2
    assert status["stale"] is False  # the GEDCOM itself is untouched


def test_living_status_gedcom_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    ged = _write_gedcom(tmp_path / "data" / "tree.ged", LIVING_GEDCOM_V2)
    state = tmp_path / "state"
    living.from_tree(ged, write=True, state_dir=state, today=TODAY)
    ged.unlink()
    status = living.living_status(state_dir=state)
    assert status["stale"] is True
    assert status["reason"] == "gedcom_missing"


# ---------------------------------------------------------------------------
# redact_living_text
# ---------------------------------------------------------------------------


def test_redact_living_text_basic(tmp_path: Path) -> None:
    state = tmp_path / "state"
    living.save_living_list(
        [{"given": "Jean", "surname": "Dupont", "full_name": "Jean Dupont", "masked": "J... D..."}],
        state_dir=state,
    )
    assert living.redact_living_text("Jean Dupont was here.", state_dir=state) == "J... D... was here."
    assert living.redact_living_text("", state_dir=state) == ""
    assert living.redact_living_text("Nobody here.", state_dir=state) == "Nobody here."


def test_redact_living_text_empty_registry(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    assert living.redact_living_text("Jean Dupont", state_dir=state) == "Jean Dupont"


def test_redact_living_text_contained_span_keeps_enclosing_mask(tmp_path: Path) -> None:
    state = tmp_path / "state"
    living.save_living_list(
        [
            {"given": "Jean Pierre", "surname": "Dupont", "full_name": "Jean Pierre Dupont", "masked": "J... D..."},
            {"given": "Pierre", "surname": "Dupont", "full_name": "Pierre Dupont", "masked": "P... D..."},
        ],
        state_dir=state,
    )
    assert living.redact_living_text("Jean Pierre Dupont", state_dir=state) == "J... D..."


def test_redact_living_text_overlap_joins_distinct_masks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    living.save_living_list(
        [
            {"given": "Jean Pierre", "surname": "Dupont", "full_name": "Jean Pierre Dupont", "masked": "J... D..."},
            {"given": "Dupont", "surname": "Marie", "full_name": "Dupont Marie", "masked": "D... M..."},
        ],
        state_dir=state,
    )
    redacted = living.redact_living_text("Jean Pierre Dupont Marie", state_dir=state)
    assert redacted == "J... D... / D... M..."
    assert "Jean" not in redacted and "Pierre" not in redacted
    assert "Dupont" not in redacted and "Marie" not in redacted


# ---------------------------------------------------------------------------
# desk_store surfaces living_status (zero PII)
# ---------------------------------------------------------------------------


def test_desk_store_surfaces_living_status(config) -> None:
    living.from_tree(config.gedcom_path, write=True, config=config)
    snapshot = desk_store.get_board_snapshot(config=config)
    assert set(snapshot["living_status"]) == {"exists", "stale", "count", "reason"}
    assert snapshot["living_status"]["exists"] is True
    summary = desk_store.get_inbox_view("summary", config=config)
    assert set(summary["living_status"]) == {"exists", "stale", "count", "reason"}
    serialized = json.dumps(snapshot["living_status"]) + json.dumps(summary["living_status"])
    assert "Jean" not in serialized and "Dupont" not in serialized


# ---------------------------------------------------------------------------
# apply_phase2: living refresh only after a committed GEDCOM write
# ---------------------------------------------------------------------------


def test_apply_phase2_non_dry_run_requires_phase_or_authorizer(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _stage_gedcom(config, LIVING_GEDCOM_V2)
    plan = plan_phase2(config)
    with pytest.raises(Phase2Error, match="STEMMA_PHASE=2"):
        apply_phase2(config, manifest=plan, dry_run=False)
    # CI path: STEMMA_PHASE=2 keeps working without any authorizer.
    monkeypatch.setenv("STEMMA_PHASE", "2")
    result = apply_phase2(config, manifest=plan, dry_run=False)
    assert result["dry_run"] is False
    # No living registry exists -> warning, not an error.
    assert "living_registry_missing" in [str(w) for w in result["warnings"]]


def test_apply_phase2_refreshes_living_after_commit(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _write_gedcom(config.gedcom_path, LIVING_GEDCOM_V1)
    living.from_tree(config.gedcom_path, write=True, config=config)
    assert len(living.load_living_list(config=config)) == 1
    _stage_gedcom(config, LIVING_GEDCOM_V2)
    plan = plan_phase2(config)
    # Dry-run: no write, no refresh.
    dry = apply_phase2(config, manifest=plan, dry_run=True)
    assert "living_refreshed" not in dry
    assert len(living.load_living_list(config=config)) == 1
    assert config.gedcom_path.read_text(encoding="utf-8") == LIVING_GEDCOM_V1
    # Committed apply: the living registry refreshes from the new tree.
    result = apply_phase2(config, manifest=plan, dry_run=False, _authorized_by="cli_tty")
    assert result["living_refreshed"] is True
    assert result["living_count"] == 2
    assert {entry["full_name"] for entry in living.load_living_list(config=config)} == {
        "Jean Dupont",
        "Marie Martin",
    }
    status = living.living_status(config=config)
    assert status["stale"] is False and status["count"] == 2


def test_apply_phase2_non_gedcom_write_skips_refresh(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _write_gedcom(config.gedcom_path, LIVING_GEDCOM_V1)
    living.from_tree(config.gedcom_path, write=True, config=config)
    (config.staging_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    plan = plan_phase2(config)
    result = apply_phase2(config, manifest=plan, dry_run=False, _authorized_by="human_desk")
    assert "living_refreshed" not in result
    assert len(living.load_living_list(config=config)) == 1


def test_apply_phase2_rollback_skips_living_refresh(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _write_gedcom(config.gedcom_path, LIVING_GEDCOM_V1)
    living.from_tree(config.gedcom_path, write=True, config=config)
    registry_before = (config.state_path / living.LIVING_FILE).read_text(encoding="utf-8")
    _stage_gedcom(config, LIVING_GEDCOM_V2)
    (config.staging_path / "a.txt").write_text("a\n", encoding="utf-8")
    plan = plan_phase2(config)
    real_atomic_write = phase2._atomic_write
    calls = {"n": 0}

    def flaky_write(path: Path, data: bytes, atomic: bool) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated write failure")
        real_atomic_write(path, data, atomic)

    monkeypatch.setattr(phase2, "_atomic_write", flaky_write)
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest=plan, dry_run=False, _authorized_by="cli_tty")
    # Rolled back: no partial write, no refresh.
    assert not (config.root / "a.txt").exists()
    assert config.gedcom_path.read_text(encoding="utf-8") == LIVING_GEDCOM_V1
    assert (config.state_path / living.LIVING_FILE).read_text(encoding="utf-8") == registry_before


def test_apply_phase2_refresh_failure_becomes_warning(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _write_gedcom(config.gedcom_path, LIVING_GEDCOM_V1)
    living.from_tree(config.gedcom_path, write=True, config=config)
    _stage_gedcom(config, LIVING_GEDCOM_V2)
    plan = plan_phase2(config)

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(living, "from_tree", boom)
    result = apply_phase2(config, manifest=plan, dry_run=False, _authorized_by="mcp_opt_in")
    # The committed apply is NOT rolled back; the failure is a warning.
    assert result["living_refreshed"] is False
    assert any("living_refresh_failed" in str(w) and "boom" in str(w) for w in result["warnings"])
    assert config.gedcom_path.read_text(encoding="utf-8") == LIVING_GEDCOM_V2
