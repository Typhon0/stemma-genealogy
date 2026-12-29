from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from stemma.cli import main
from stemma.index_check import check_index, init_tombstones


def _write_source(root: Path, name: str = "synthetic.txt", data: bytes = b"synthetic source\n") -> Path:
    sources = root / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    path = sources / name
    path.write_bytes(data)
    return path


def _entry(path: Path, identifier: str = "SRC-001") -> dict:
    data = path.read_bytes()
    return {
        "id": identifier,
        "path": path.name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "evidence_level": "primary",
        "status": "active",
    }


def test_valid_en_index_and_read_only_check(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump({"sources": [_entry(source)]}, sort_keys=False), encoding="utf-8")
    before = index.read_bytes()
    report = check_index(index)
    assert report.valid, report
    assert report["entry_count"] == 1
    assert index.read_bytes() == before


def test_fr_legacy_keys_are_supported(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    entry = _entry(source)
    fr = {
        "id": entry["id"],
        "path": entry["path"],
        "sha256": entry["sha256"],
        "taille_octets": entry["size_bytes"],
        "niveau_preuve": "primaire",
        "url_origine": "https://example.test/source",
        "cote_ou_acte": "Synthetic reference",
        "individus": ["I1"],
        "statut": "actif",
    }
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump([fr], sort_keys=False), encoding="utf-8")
    report = check_index(index)
    assert report.valid, report
    assert report["entries"][0]["evidence_level"] == "primaire"


def test_blank_lines_duplicates_missing_unindexed_and_drift(tmp_path: Path) -> None:
    first = _write_source(tmp_path, "a.txt", b"a")
    second = _write_source(tmp_path, "b.txt", b"b")
    _write_source(tmp_path, "unindexed.txt", b"u")
    entry_a = _entry(first, "SRC-001")
    entry_b = _entry(second, "SRC-001")
    entry_b["path"] = "missing.txt"
    entry_b["sha256"] = entry_a["sha256"]
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(
        "sources:\n"
        + yaml.safe_dump([entry_a, entry_b], sort_keys=False)
        + "\n   \n",
        encoding="utf-8",
    )
    report = check_index(index)
    codes = set(report["error_codes"])
    assert {"blank_line", "duplicate_id", "missing_file", "duplicate_sha256"} & codes
    assert "duplicate_sha256" in report["warning_codes"]
    assert "unindexed_file" in report["warning_codes"]
    # Correct the structure, then change disk bytes to exercise drift.
    entry_b["id"] = "SRC-002"
    entry_b["path"] = second.name
    entry_b["sha256"] = hashlib.sha256(b"b").hexdigest()
    index.write_text(yaml.safe_dump([entry_a, entry_b], sort_keys=False), encoding="utf-8")
    second.write_bytes(b"changed")
    drift = check_index(index)
    assert "sha256_drift" in drift["error_codes"]


def test_tombstones_are_baseline_append_only_and_detect_reassignment(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    index = tmp_path / "sources" / "INDEX.yaml"
    entry = _entry(source)
    index.write_text(yaml.safe_dump([entry], sort_keys=False), encoding="utf-8")
    tombstones = tmp_path / "state" / "src_tombstones.jsonl"
    first = init_tombstones(index, tombstones)
    second = init_tombstones(index, tombstones)
    assert first["count"] == 1 and second["count"] == 0
    assert check_index(index, tombstones_path=tombstones).valid
    entry["path"] = "reassigned.txt"
    index.write_text(yaml.safe_dump([entry], sort_keys=False), encoding="utf-8")
    report = check_index(index, tombstones_path=tombstones)
    assert "tombstone_path_reassigned" in report["error_codes"]
    index.write_text("sources: []\n", encoding="utf-8")
    assert "tombstone_missing" in check_index(index, tombstones_path=tombstones)["error_codes"]


def test_duplicate_path_and_sha_warning_are_distinct(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    one = _entry(source, "SRC-001")
    two = _entry(source, "SRC-002")
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump([one, two], sort_keys=False), encoding="utf-8")
    report = check_index(index)
    assert "duplicate_path" in report["error_codes"]
    assert "duplicate_sha256" in report["warning_codes"]


@pytest.mark.parametrize("key", ["entrees", "Entrees", "ENTREES"])
def test_entrees_top_level_key_is_case_insensitive(tmp_path: Path, key: str) -> None:
    source = _write_source(tmp_path)
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump({key: [_entry(source)]}, sort_keys=False), encoding="utf-8")
    report = check_index(index)
    assert report.valid, report
    assert report["entry_count"] == 1
    assert report["entries"][0]["id"] == "SRC-001"


@pytest.mark.parametrize("header", ["|", ">-"])
def test_block_scalar_paragraph_blank_is_allowed(tmp_path: Path, header: str) -> None:
    source = _write_source(tmp_path)
    entry = _entry(source)
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(
        "sources:\n"
        "  - id: SRC-001\n"
        f"    path: {source.name}\n"
        f"    sha256: {entry['sha256']}\n"
        f"    size_bytes: {entry['size_bytes']}\n"
        f"    transcription: {header}\n"
        "      First synthetic paragraph.\n"
        "      \n"
        "      Second synthetic paragraph.\n",
        encoding="utf-8",
    )
    report = check_index(index)
    assert report.valid, report
    assert "blank_line" not in report["error_codes"]
    transcription = report["entries"][0]["transcription"]
    assert "First synthetic paragraph." in transcription
    assert "Second synthetic paragraph." in transcription


def test_structural_blank_after_block_scalar_is_rejected(tmp_path: Path) -> None:
    first = _write_source(tmp_path, "a.txt", b"a")
    second = _write_source(tmp_path, "b.txt", b"b")
    first_entry = _entry(first, "SRC-001")
    second_entry = _entry(second, "SRC-002")
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(
        "sources:\n"
        "  - id: SRC-001\n"
        f"    path: {first.name}\n"
        f"    sha256: {first_entry['sha256']}\n"
        "    transcription: |\n"
        "      First synthetic paragraph.\n"
        "\n"
        "  - id: SRC-002\n"
        f"    path: {second.name}\n"
        f"    sha256: {second_entry['sha256']}\n",
        encoding="utf-8",
    )
    report = check_index(index)
    assert "blank_line" in report["error_codes"]


def test_legacy_optional_metadata_keys_are_allowed(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    entry = _entry(source)
    metadata = {
        key: "synthetic"
        for key in (
            "date_document",
            "date_collecte",
            "document_date",
            "collected_date",
            "type",
            "transcription",
            "notes",
        )
    }
    entry.update(metadata)
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump([entry], sort_keys=False), encoding="utf-8")
    report = check_index(index)
    assert report.valid, report
    assert "unknown_key" not in report["warning_codes"]
    assert all(report["entries"][0][key] == "synthetic" for key in metadata)


def test_cli_index_check_is_compact_unless_entries_are_requested(tmp_path: Path, capsys) -> None:
    source = _write_source(tmp_path)
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(yaml.safe_dump([_entry(source)], sort_keys=False), encoding="utf-8")
    command = ["--root", str(tmp_path), "index-check", str(index)]
    assert main(command) == 0
    compact = json.loads(capsys.readouterr().out)
    assert "entries" not in compact
    assert compact["entry_count"] == 1
    for key in (
        "valid",
        "entry_count",
        "error_count",
        "warning_count",
        "errors",
        "warnings",
        "error_codes",
        "warning_codes",
    ):
        assert key in compact
    assert main([*command, "--include-entries"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert len(full["entries"]) == 1
