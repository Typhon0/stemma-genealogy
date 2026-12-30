from __future__ import annotations

import sys
from pathlib import Path

import pytest

from stemma.arbitration import (
    MAX_EXAMPLES,
    ArbitrationError,
    add_entry,
    add_example,
    export_word_annotation,
    image_changed,
    list_entries,
    resolve_entry,
)
from stemma.state_io import read_jsonl


def _scan(tmp_path: Path, name: str = "scan.png") -> Path:
    Image = pytest.importorskip("PIL.Image")
    path = tmp_path / name
    Image.new("RGB", (200, 100), "white").save(path)
    return path


def test_legacy_reading_entries_keep_exact_shape(config) -> None:
    opened = add_entry("V01-C01", "birth_date", "Which date?", [{"text": "1900"}, {"text": "1901"}], config=config)
    assert set(opened) == {
        "event",
        "id",
        "entry_id",
        "field",
        "question",
        "readings",
        "crop_paths",
        "gedcom_consequence",
        "reference",
        "independence_group",
        "independence_note",
        "status",
        "created_at",
    }
    assert "kind" not in opened
    entries = list_entries(config)
    assert entries[0]["kind"] == "reading"  # legacy default surfaced by list_entries
    resolved = resolve_entry("V01-C01", "1900", "ref", config=config)
    assert "resolved_image_sha256" not in resolved
    assert list_entries(config)[0]["kind"] == "reading"


def test_kind_validation(config) -> None:
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="bogus", config=config)
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="lead", config=config)


def test_bbox_validation(config) -> None:
    for bad in [(-0.1, 0.0, 0.5, 0.5), (0.0, -0.1, 0.5, 0.5), (0.0, 0.0, 0.0, 0.5), (0.0, 0.0, 0.5, -1.0)]:
        with pytest.raises(ArbitrationError):
            add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", bbox=bad, config=config)
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", bbox=(0.1, 0.1, 0.2), config=config)
    with pytest.raises(ArbitrationError):
        # Looks normalized but overflows the image: refused, not reinterpreted.
        add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", bbox=(0.5, 0.5, 0.6, 0.6), config=config)
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C01",
            "f",
            "q?",
            ["x"],
            kind="word_crop",
            bbox={"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "unit": "em"},
            config=config,
        )
    normalized = add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", bbox=(0.1, 0.2, 0.3, 0.1), config=config)
    assert normalized["bbox"] == {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1, "unit": "normalized"}
    pixel = add_entry(
        "V01-C02", "f", "q?", ["x"], kind="word_crop", bbox={"x": 10, "y": 10, "w": 50, "h": 20}, config=config
    )
    assert pixel["bbox"]["unit"] == "pixel"
    explicit = add_entry(
        "V01-C03",
        "f",
        "q?",
        ["x"],
        kind="word_crop",
        bbox={"x": 0.5, "y": 0.5, "w": 0.4, "h": 0.4, "unit": "pixel"},
        config=config,
    )
    assert explicit["bbox"]["unit"] == "pixel"


def test_line_text_uncertainty_markup_required_for_word_crop(config) -> None:
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", line_text="no markers here", config=config)
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", line_text="   ", config=config)
    entry = add_entry(
        "V01-C01",
        "f",
        "q?",
        ["x"],
        kind="word_crop",
        line_text="le [?Dupont] ou [Dupont|Dupond] puis [illegible] fin",
        config=config,
    )
    assert entry["tokens"] == ["[?Dupont]", "[Dupont|Dupond]", "[illegible]"]
    assert entry["line_text"].startswith("le [?Dupont]")
    # Reading entries keep line_text without the markup requirement.
    reading = add_entry("V01-C02", "f", "q?", ["x"], line_text="plain reading", config=config)
    assert reading["tokens"] == []


def test_image_path_symlink_refused_and_sha256_persisted(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    entry = add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", image_path=scan, config=config)
    assert entry["image_path"] == str(scan.resolve())
    assert len(entry["image_sha256"]) == 64
    link = tmp_path / "link.png"
    link.symlink_to(scan)
    with pytest.raises(ArbitrationError):
        add_entry("V01-C02", "f", "q?", ["x"], kind="word_crop", image_path=link, config=config)
    with pytest.raises(ArbitrationError):
        add_entry("V01-C03", "f", "q?", ["x"], kind="word_crop", image_path=tmp_path / "missing.png", config=config)


def test_iiif_region_computed_via_build_word_annotation(config) -> None:
    entry = add_entry(
        "V01-C01",
        "word",
        "Which word?",
        [{"text": "Dupont"}, {"text": "Dupond"}],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.1),
        iiif_service_url="https://example.test/iiif/image1",
        config=config,
    )
    assert entry["iiif_service_url"] == "https://example.test/iiif/image1"
    assert entry["iiif_region"] == "https://example.test/iiif/image1/pct:10.00,20.00,30.00,10.00/max/0/default.jpg"
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C02",
            "f",
            "q?",
            ["x"],
            kind="word_crop",
            iiif_service_url="http://insecure.example.test/iiif",
            config=config,
        )
    # Pixel bbox: no pct: region can be computed honestly.
    pixel = add_entry(
        "V01-C03",
        "f",
        "q?",
        ["x"],
        kind="word_crop",
        bbox={"x": 10, "y": 10, "w": 50, "h": 20},
        iiif_service_url="https://example.test/iiif/image1",
        config=config,
    )
    assert "iiif_region" not in pixel


def test_export_word_annotation(config) -> None:
    add_entry(
        "V01-C01",
        "word",
        "Which word?",
        [{"text": "Dupont"}, {"text": "Dupond"}],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.1),
        iiif_service_url="https://example.test/iiif/image1",
        config=config,
    )
    annotation = export_word_annotation("V01-C01", config=config)
    assert annotation["body"]["value"] == "Dupont"  # first reading while open
    assert annotation["status"] == "tentative"
    assert annotation["target"]["selector"]["value"] == "xywh=percent:10.00,20.00,30.00,10.00"
    assert annotation["entry_id"] == "V01-C01"
    resolve_entry("V01-C01", "Dupond", "ref", config=config)
    resolved = export_word_annotation("V01-C01", config=config)
    assert resolved["body"]["value"] == "Dupond" and resolved["status"] == "confirmed"
    with pytest.raises(ArbitrationError):
        export_word_annotation("V99-C99", config=config)
    add_entry("V01-C02", "f", "q?", ["x"], config=config)  # reading entry: nothing to export
    with pytest.raises(ArbitrationError):
        export_word_annotation("V01-C02", config=config)


def test_word_crop_generates_crops_with_pillow(config, tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    scan = _scan(tmp_path)
    entry = add_entry(
        "V01-C01",
        "word",
        "Which word?",
        [{"text": "Dupont"}],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.2),
        image_path=scan,
        config=config,
    )
    assert entry["crop_status"] == "generated"
    crops_dir = config.state_path / "arbitration-crops"
    word = crops_dir / "V01-C01-word.png"
    line = crops_dir / "V01-C01-line.png"
    assert word.is_file() and line.is_file()
    assert [str(word), str(line)] == entry["crop_paths"][-2:]
    from PIL import Image

    with Image.open(word) as image:
        assert image.size == (60, 20)  # 0.3*200 x 0.2*100
    with Image.open(line) as image:
        assert image.size[0] == 200  # full-width line strip
    # generate_crops=False skips cleanly.
    skipped = add_entry(
        "V01-C02",
        "word",
        "q?",
        ["x"],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.2),
        image_path=scan,
        generate_crops=False,
        config=config,
    )
    assert skipped["crop_status"] == "skipped" and skipped["crop_paths"] == []
    # No image/bbox: queued as pending.
    pending = add_entry("V01-C03", "word", "q?", ["x"], kind="word_crop", config=config)
    assert pending["crop_status"] == "pending"


def test_word_crop_without_pillow_queues_cleanly(config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PIL.Image")
    scan = _scan(tmp_path)
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    monkeypatch.setitem(sys.modules, "PIL.ImageOps", None)
    entry = add_entry(
        "V01-C01",
        "word",
        "q?",
        ["x"],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.2),
        image_path=scan,
        config=config,
    )
    assert entry["crop_status"] == "no_pillow"
    assert entry["crop_paths"] == []  # unchanged, queued for a later run
    assert entry["image_sha256"]  # the core operation still succeeded


def test_image_changed_detection_and_resolve_guard(config, tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    from PIL import Image

    scan = _scan(tmp_path)
    add_entry(
        "V01-C01",
        "word",
        "q?",
        ["x"],
        kind="word_crop",
        bbox=(0.1, 0.2, 0.3, 0.2),
        image_path=scan,
        generate_crops=False,
        config=config,
    )
    entry = list_entries(config)[0]
    assert image_changed(entry) is False
    assert image_changed({"id": "V99-C99"}) is False  # no hash pinned
    Image.new("RGB", (200, 100), "black").save(scan)  # the scan changed
    assert image_changed(list_entries(config)[0]) is True
    with pytest.raises(ArbitrationError):
        resolve_entry("V01-C01", "x", "ref", config=config)
    resolved = resolve_entry("V01-C01", "x", "ref", image_changed_ok=True, config=config)
    assert resolved["resolved_image_sha256"]
    merged = list_entries(config)[0]
    assert merged["status"] == "resolved"
    assert image_changed(merged) is False  # compared against the resolved hash now
    # Missing file: not evidence of change.
    scan.unlink()
    assert image_changed(merged) is False


def test_resolve_guard_only_applies_to_word_crop(config, tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    from PIL import Image

    scan = _scan(tmp_path)
    add_entry("V01-C01", "f", "q?", ["x"], image_path=scan, config=config)  # reading kind
    Image.new("RGB", (200, 100), "black").save(scan)
    resolved = resolve_entry("V01-C01", "x", "ref", config=config)  # no guard for reading kind
    assert resolved["status"] == "resolved"
    assert "resolved_image_sha256" not in resolved


def test_word_crop_append_only_history(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    add_entry(
        "V01-C01",
        "word",
        "q?",
        ["x"],
        kind="word_crop",
        bbox=(0.1, 0.1, 0.2, 0.2),
        image_path=scan,
        generate_crops=False,
        config=config,
    )
    resolve_entry("V01-C01", "x", "ref", config=config)
    history = read_jsonl(config.state_path / "arbitration.jsonl")
    assert [record["event"] for record in history] == ["open", "resolve"]
    assert history[0]["kind"] == "word_crop"
    assert history[1]["resolved_image_sha256"] == history[0]["image_sha256"]
    with pytest.raises(ArbitrationError):
        add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", config=config)  # never overwritten


# ---------------------------------------------------------------------------
# Handwriting examples (Human Review upgrades)
# ---------------------------------------------------------------------------


def test_examples_validation(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    # Valid examples: label stripped, bbox normalized, note stripped, sha pinned.
    entry = add_entry(
        "V01-C01",
        "f",
        "q?",
        ["x"],
        kind="word_crop",
        config=config,
        examples=[
            {"label": "  Graphie A  ", "image_path": str(scan), "bbox": (0.1, 0.2, 0.3, 0.1), "note": " net "},
            {"label": "Graphie B", "image_path": str(scan)},
        ],
    )
    examples = entry["examples"]
    assert [e["label"] for e in examples] == ["Graphie A", "Graphie B"]
    assert examples[0]["note"] == "net" and examples[1]["note"] == ""
    assert examples[0]["bbox"] == {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1, "unit": "normalized"}
    assert "bbox" not in examples[1]
    assert examples[0]["image_path"] == str(scan.resolve())
    assert len(examples[0]["image_sha256"]) == 64
    # No examples given -> the key is OMITTED (100% backwards compatible).
    plain = add_entry("V01-C02", "f", "q?", ["x"], config=config)
    assert "examples" not in plain
    assert "examples" not in list_entries(config)[1]
    # Mapping form also parses examples.
    mapped = add_entry(
        {"entry_id": "V01-C03", "field": "f", "question": "q?", "readings": ["x"],
         "examples": [{"label": "L", "image_path": str(scan)}]},
        config=config,
    )
    assert mapped["examples"][0]["label"] == "L"
    # Invalid examples are refused.
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples=[{"image_path": str(scan)}])  # no label
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples=[{"label": "  ", "image_path": str(scan)}])
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples=[{"label": "x" * 81, "image_path": str(scan)}])
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples=[{"label": "L"}])  # no image_path
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C04", "f", "q?", ["x"], config=config,
            examples=[{"label": "L", "image_path": str(tmp_path / "missing.png")}],
        )
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C04", "f", "q?", ["x"], config=config,
            examples=[{"label": "L", "image_path": str(scan), "note": "x" * 501}],
        )
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C04", "f", "q?", ["x"], config=config,
            examples=[{"label": "L", "image_path": str(scan), "bbox": (0.5, 0.5, 0.6, 0.6)}],
        )
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples="not-a-sequence")
    # Cap: MAX_EXAMPLES.
    too_many = [{"label": f"L{i}", "image_path": str(scan)} for i in range(MAX_EXAMPLES + 1)]
    with pytest.raises(ArbitrationError):
        add_entry("V01-C04", "f", "q?", ["x"], config=config, examples=too_many)
    ok_cap = add_entry("V01-C05", "f", "q?", ["x"], config=config, examples=too_many[:MAX_EXAMPLES])
    assert len(ok_cap["examples"]) == MAX_EXAMPLES


def test_examples_symlink_refused(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    link = tmp_path / "link.png"
    link.symlink_to(scan)
    with pytest.raises(ArbitrationError):
        add_entry(
            "V01-C01", "f", "q?", ["x"], config=config,
            examples=[{"label": "L", "image_path": str(link)}],
        )
    add_entry("V01-C01", "f", "q?", ["x"], config=config)
    with pytest.raises(ArbitrationError):
        add_example("V01-C01", "L", link, config=config)


def test_add_example_append_only_and_projection(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    add_entry("V01-C01", "f", "q?", ["x"], kind="word_crop", config=config)
    first = add_example("V01-C01", "Graphie A", scan, bbox=(0.1, 0.1, 0.2, 0.2), note="n1", config=config)
    assert first["event"] == "example_added"
    assert first["id"] == "V01-C01" and first["entry_id"] == "V01-C01"
    assert first["example"]["label"] == "Graphie A"
    assert first["created_at"]
    second = add_example("V01-C01", "Graphie B", scan, config=config)
    assert second["example"]["note"] == ""
    # Projection: examples appended in order with stable indices 0..N-1.
    entry = list_entries(config)[0]
    assert [e["label"] for e in entry["examples"]] == ["Graphie A", "Graphie B"]
    # The JSONL history is append-only: open + 2 example_added events.
    history = read_jsonl(config.state_path / "arbitration.jsonl")
    assert [record["event"] for record in history] == ["open", "example_added", "example_added"]
    # Unknown entry and resolved entry are refused.
    with pytest.raises(ArbitrationError):
        add_example("V99-C99", "L", scan, config=config)
    resolve_entry("V01-C01", "x", "ref", config=config)
    with pytest.raises(ArbitrationError):
        add_example("V01-C01", "L", scan, config=config)
    # Examples survive resolution in the projection.
    resolved = list_entries(config, status="resolved")[0]
    assert [e["label"] for e in resolved["examples"]] == ["Graphie A", "Graphie B"]


def test_add_example_cap(config, tmp_path: Path) -> None:
    scan = _scan(tmp_path)
    add_entry("V01-C01", "f", "q?", ["x"], config=config)
    for index in range(MAX_EXAMPLES):
        add_example("V01-C01", f"L{index}", scan, config=config)
    with pytest.raises(ArbitrationError):
        add_example("V01-C01", "overflow", scan, config=config)
    assert len(list_entries(config)[0]["examples"]) == MAX_EXAMPLES
