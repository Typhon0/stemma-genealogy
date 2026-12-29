from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from stemma.arbitration import add_entry, list_entries, resolve_entry
from stemma.hitl import get_active_pauses, record_pause, resolve_pause
from stemma.phase2 import Phase2Error, apply_phase2, audit_staged, plan_phase2
from stemma.registry import RegistryError, add_registry_entry, load_registry, query_registry
from stemma.sas import SasError, purge_staging
from stemma.state_io import read_jsonl


def test_arbitration_is_append_only_and_resolves_with_reference(config) -> None:
    opened = add_entry(
        "V01-C01",
        "birth_date",
        "Which birth date is literal?",
        [{"text": "1900"}, {"text": "1901"}],
        ["/tmp/synthetic-crop.png"],
        "Set BIRT DATE after human decision",
        config=config,
    )
    assert opened["status"] == "open"
    with pytest.raises(ValueError):
        add_entry("V01-C01", "other", "Duplicate?", ["x"], config=config)
    resolve_entry("V01-C01", "1900", "Synthetic act reference", config=config)
    current = list_entries(config)
    assert current[0]["status"] == "resolved"
    assert current[0]["decision"] == "1900"
    history = read_jsonl(config.state_path / "arbitration.jsonl")
    assert len(history) == 2
    assert history[0]["status"] == "open" and history[1]["status"] == "resolved"


def test_hitl_pause_resolution_preserves_full_history(config) -> None:
    pause = record_pause("agatha", "record-1", "https://example.test/tab", "recaptcha", "Human needed", config=config)
    assert get_active_pauses("agatha", config=config)[0]["pause_id"] == pause["pause_id"]
    resolve_pause(pause["pause_id"], "Continue manually after validation", "synthetic note", config=config)
    assert get_active_pauses(config=config) == []
    history = read_jsonl(config.state_path / "hitl_pauses.jsonl")
    assert [item["event"] for item in history] == ["pause", "resolution"]
    assert history[0]["status"] == "active"


def test_registry_combines_legacy_and_appends_and_rejects_grid_empty(config, tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(yaml.safe_dump([{"id": "R1", "portal": "agatha", "status": "purged"}]), encoding="utf-8")
    config.paths["registry_legacy_readonly"] = legacy
    add_registry_entry({"id": "R2", "portal": "ad02", "status": "purged"}, config=config)
    assert {entry["id"] for entry in load_registry(config)} == {"R1", "R2"}
    assert query_registry("ad02", config=config)[0]["id"] == "R2"
    with pytest.raises(RegistryError):
        add_registry_entry({"id": "R3", "verified_empty": True, "screened_by": "grid review"}, config=config)
    assert legacy.read_text(encoding="utf-8") == yaml.safe_dump([{"id": "R1", "portal": "agatha", "status": "purged"}])


def test_phase2_plan_dry_run_apply_and_explicit_paths(config, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(config.gedcom_path.read_text(encoding="utf-8"), encoding="utf-8")
    original = config.gedcom_path.read_bytes()
    manifest = plan_phase2(config)
    assert config.gedcom_path.read_bytes() == original
    assert manifest["files"][0]["destination"] == "data/tree.ged"
    dry = apply_phase2(config, manifest)
    assert dry["dry_run"] is True and config.gedcom_path.read_bytes() == original
    assert dry["stage_commands"] == [["git", "add", "--", str(config.gedcom_path)]]
    monkeypatch.setenv("STEMMA_PHASE", "1")
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest, dry_run=False)
    monkeypatch.setenv("STEMMA_PHASE", "2")
    applied = apply_phase2(config, manifest, dry_run=False)
    assert applied["applied"] == [str(config.gedcom_path)]
    assert config.gedcom_path.read_bytes() == original


def test_phase2_rejects_stale_hash_without_replacing_destination(config) -> None:
    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(config.gedcom_path.read_text(encoding="utf-8"), encoding="utf-8")
    manifest = plan_phase2(config)
    original = config.gedcom_path.read_bytes()
    staged.write_text(staged.read_text(encoding="utf-8") + "0 @I9@ INDI\n", encoding="utf-8")
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest, dry_run=False)
    assert config.gedcom_path.read_bytes() == original


def test_audit_staged_blocks_unsafe_paths_and_warns_about_journal(config) -> None:
    report = audit_staged(config, ["staging/raw.png", ".env", "partial.part", "data/tree.ged"])
    assert not report["valid"]
    assert {item["reason"] for item in report["blocked"]} == {"staging_directory", "dotenv_file", "partial_file"}
    assert any(item["code"] == "journal_missing" for item in report["warnings"])


def test_sas_dry_run_then_recoverable_move_and_scope_refusal(config) -> None:
    disposable = config.staging_path / " disposable.txt"
    disposable.write_text("synthetic", encoding="utf-8")
    dry = purge_staging(config, allowlist_globs=["*.txt"])
    assert dry["dry_run"] is True and disposable.exists()
    moved = purge_staging(config, dry_run=False, allowlist_globs=["*.txt"])
    assert moved["count"] == 1
    assert not disposable.exists()
    destination = Path(moved["moved"][0]["to"])
    assert destination.is_file() and ".trash" in destination.parts
    with pytest.raises(SasError):
        purge_staging(config, allowlist_globs=["../state/*"])


def test_sas_can_verify_index_hash_before_move(config) -> None:
    source = config.sources_path / "source.txt"
    source.write_bytes(b"synthetic source")
    import hashlib

    entry = {"id": "SRC-001", "path": "source.txt", "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    config.index_path.write_text(yaml.safe_dump([entry]), encoding="utf-8")
    staged = config.staging_path / "source.txt"
    staged.write_bytes(b"different")
    with pytest.raises(SasError):
        purge_staging(config, dry_run=False, allowlist_globs=["*.txt"], verify_index=True)
    staged.write_bytes(source.read_bytes())
    result = purge_staging(config, dry_run=False, allowlist_globs=["*.txt"], verify_index=True)
    assert result["count"] == 1


def test_registry_loads_legacy_purges_top_level(config, tmp_path: Path) -> None:
    legacy = tmp_path / "legacy-purges.yaml"
    legacy.write_text(
        "purges:\n"
        "  - id: R1\n"
        "    portal: agatha\n"
        "    status: purged\n",
        encoding="utf-8",
    )
    assert load_registry(config, legacy_path=legacy) == [
        {"id": "R1", "portal": "agatha", "status": "purged"}
    ]
