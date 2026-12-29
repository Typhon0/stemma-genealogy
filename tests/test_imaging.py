from __future__ import annotations

from pathlib import Path

import pytest

from stemma.imaging import detect_contact_sheet, enhance_crop, verify_crop_sidecar


def test_wide_double_page_spread_is_not_rejected_on_aspect_ratio(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    Draw = pytest.importorskip("PIL.ImageDraw")
    path = tmp_path / "open-book.png"
    image = Image.new("RGB", (1200, 400), "white")
    draw = Draw.Draw(image)
    draw.rectangle((30, 30, 570, 370), fill="black")
    draw.rectangle((630, 30, 1170, 370), fill="black")
    # One central vertical fold, deliberately no horizontal grid gutter.
    draw.rectangle((590, 0, 610, 399), fill="white")
    image.save(path)
    assert detect_contact_sheet(path) is False


def test_actual_two_by_two_grid_and_explicit_names_are_rejected(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    Draw = pytest.importorskip("PIL.ImageDraw")
    path = tmp_path / "panels.png"
    image = Image.new("RGB", (400, 400), "white")
    draw = Draw.Draw(image)
    for box in ((20, 20, 180, 180), (220, 20, 380, 180), (20, 220, 180, 380), (220, 220, 380, 380)):
        draw.rectangle(box, fill="black")
    image.save(path)
    assert detect_contact_sheet(path) is True
    named = tmp_path / "grid_synthetic.png"
    image.save(named)
    assert detect_contact_sheet(named) is True
    planche = tmp_path / "planche-synthetic.png"
    image.save(planche)
    assert detect_contact_sheet(planche) is True


def test_crop_sidecar_hashes_exact_bytes_and_detects_tamper(config, image_file: Path) -> None:
    result = enhance_crop(image_file, (10, 10, 100, 100), slug="act-synthetic", config=config)
    crop = Path(result["output_path"])
    assert crop.is_file()
    assert Path(result["sidecar_path"]).is_file()
    assert result["is_act_crop"] is True
    assert result["box"] == [10, 10, 100, 100]
    assert verify_crop_sidecar(crop) is True
    crop.write_bytes(crop.read_bytes() + b"tamper")
    assert verify_crop_sidecar(crop) is False


def test_crop_sidecar_must_assert_act_crop(config, image_file: Path, tmp_path: Path) -> None:
    output = tmp_path / "not-act.png"
    result = enhance_crop(image_file, (0, 0, 20, 20), output, is_act_crop=False)
    assert verify_crop_sidecar(result["output_path"]) is False


def test_shared_upscale_policy_is_bounded(config, image_file: Path, tmp_path: Path) -> None:
    output = tmp_path / "bounded.png"
    result = enhance_crop(image_file, (0, 0, 100, 100), output, upscale=1000)
    assert result["upscale"] >= 1
    from PIL import Image

    with Image.open(output) as image:
        assert max(image.size) <= 4096
