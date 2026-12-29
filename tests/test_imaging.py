from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from stemma.imaging import ImagingError, detect_contact_sheet, enhance_crop, prepare_image, verify_crop_sidecar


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


# ---------------------------------------------------------------------------
# v0.1.3: full-resolution RGB overview, raw crop companion, gentle paleo_auto,
# symmetric padding.
# ---------------------------------------------------------------------------


def _gray_source(tmp_path: Path, size: tuple[int, int] = (1600, 1200)) -> Path:
    Image = pytest.importorskip("PIL.Image")
    source = tmp_path / "gray_large.png"
    Image.new("L", size, 200).save(source)
    return source


def test_overview_full_native_resolution_rgb_bright_red_border(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    source = _gray_source(tmp_path)
    result = enhance_crop(
        source,
        (400, 300, 800, 600),
        tmp_path / "crop.png",
        pad_right=0,
        pad_bottom=0,
        pad_left=0,
        pad_top=0,
        overview_marked=True,
        overview_max_dim=None,
    )
    overview_path = Path(result["overview_marked"])
    assert overview_path.is_file()
    with Image.open(overview_path) as overview:
        # Grayscale L source is converted to RGB before drawing.
        assert overview.mode == "RGB"
        # Native full resolution: no downscale when overview_max_dim is None.
        assert overview.size == (1600, 1200)
        # Top edge of the crop rectangle is bright red (220, 30, 30).
        r, g, b = overview.getpixel((500, 301))
        assert r > 180 and g < 60 and b < 60, (r, g, b)
        # Left edge is also bright red.
        r, g, b = overview.getpixel((401, 450))
        assert r > 180 and g < 60 and b < 60, (r, g, b)
        # Interior stays the original grayscale content, not red.
        r, g, b = overview.getpixel((600, 450))
        assert not (r > 180 and g < 60 and b < 60), (r, g, b)


def test_overview_max_dim_caps_long_edge(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    source = _gray_source(tmp_path)
    result = enhance_crop(
        source,
        (400, 300, 800, 600),
        tmp_path / "crop_capped.png",
        pad_right=0,
        pad_bottom=0,
        pad_left=0,
        pad_top=0,
        overview_marked=True,
        overview_max_dim=800,
    )
    with Image.open(Path(result["overview_marked"])) as overview:
        assert overview.mode == "RGB"
        assert overview.size == (800, 600)


def test_overview_max_dim_config_override_and_validation(config, tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    source = _gray_source(tmp_path)
    config.vision["overview_max_dim"] = 800
    result = enhance_crop(
        source,
        (400, 300, 800, 600),
        tmp_path / "crop_cfg.png",
        config=config,
        pad_right=0,
        pad_bottom=0,
        pad_left=0,
        pad_top=0,
        overview_marked=True,
    )
    with Image.open(Path(result["overview_marked"])) as overview:
        assert max(overview.size) == 800
    # Non-positive values are refused whether from config or override.
    config.vision["overview_max_dim"] = 0
    with pytest.raises(ImagingError):
        enhance_crop(
            source,
            (400, 300, 800, 600),
            tmp_path / "crop_bad_cfg.png",
            config=config,
            overview_marked=True,
        )
    with pytest.raises(ImagingError):
        enhance_crop(
            source,
            (400, 300, 800, 600),
            tmp_path / "crop_bad_override.png",
            overview_marked=True,
            overview_max_dim=-5,
        )


def test_companion_raw_crop_lossless_native_resolution(config, image_file: Path, tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    output = tmp_path / "crop.png"
    # Small box (< 1600 px) with paleo_auto: the processed crop is upscaled
    # 2x, but the raw companion must stay at native effective_box dimensions.
    result = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        output,
        config=config,
        preset="paleo_auto",
        pad_right=0,
        pad_bottom=0,
        pad_left=0,
        pad_top=0,
    )
    raw_crop_path = Path(result["raw_crop_path"])
    assert raw_crop_path.is_file()
    assert raw_crop_path.name == "crop_raw.png"
    with Image.open(raw_crop_path) as raw:
        assert raw.size == (90, 90)  # exact effective_box, NOT upscaled
        assert raw.format == "PNG"
    # The processed crop IS upscaled (90x90 -> 180x180 at factor 2.0).
    with Image.open(output) as processed:
        assert processed.size == (180, 180)
    # raw_crop_sha256 matches the exact bytes on disk.
    assert result["raw_crop_sha256"] == hashlib.sha256(raw_crop_path.read_bytes()).hexdigest()
    # Pixel-for-pixel identical to the source region (lossless).
    with Image.open(image_file) as src:
        expected = src.crop((10, 10, 100, 100))
        with Image.open(raw_crop_path) as raw:
            assert raw.tobytes() == expected.tobytes()
    # Sidecar carries the same fields.
    sidecar = json.loads(Path(result["sidecar_path"]).read_text(encoding="utf-8"))
    assert sidecar["raw_crop_path"] == str(raw_crop_path)
    assert sidecar["raw_crop_sha256"] == result["raw_crop_sha256"]
    assert sidecar["pad_left"] == 0
    assert sidecar["pad_top"] == 0


def test_save_raw_crop_false_skips_companion(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        tmp_path / "no_raw.png",
        config=config,
        save_raw_crop=False,
    )
    assert result["raw_crop_path"] is None
    assert result["raw_crop_sha256"] is None
    assert not (tmp_path / "no_raw_raw.png").exists()


def test_full_page_crop_has_no_raw_companion(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(image_file, output_path=tmp_path / "full.png", config=config)
    assert result["is_act_crop"] is False
    assert result["raw_crop_path"] is None
    assert result["raw_crop_sha256"] is None


def test_paleo_auto_preserves_faint_ink_on_black_border(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    size = 400
    border = 100  # 25% of the dimension on each side
    image = Image.new("L", (size, size), 0)  # pure-black border
    for x in range(border, size - border):
        for y in range(border, size - border):
            image.putpixel((x, y), 245)  # white paper
    # Faint cursive line (155), three pixels thick for filter robustness.
    for x in range(border, size - border):
        for dy in range(3):
            image.putpixel((x, size // 2 + dy), 155)

    result, _ = prepare_image(image, preset="paleo_auto", upscale=1)
    line_pixel = result.getpixel((size // 2, size // 2 + 1))
    paper_pixel = result.getpixel((size // 2, size // 2 + 30))
    # The faint line remains distinctly darker than the paper (not clipped
    # to white by aggressive cutoff or blown out by harsh sharpening).
    assert line_pixel < paper_pixel - 30, (line_pixel, paper_pixel)
    # The black border stays black (cutoff=0 does not lift it).
    border_pixel = result.getpixel((10, 10))
    assert border_pixel < 30, border_pixel


def test_high_contrast_preset_unchanged(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    image = Image.new("L", (100, 100), 180)
    for x in range(20, 80):
        image.putpixel((x, 50), 60)
    result, _ = prepare_image(image, preset="high_contrast", upscale=1)
    line_pixel = result.getpixel((50, 50))
    paper_pixel = result.getpixel((50, 80))
    assert line_pixel < paper_pixel


def test_symmetric_padding_extends_left_top(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(
        image_file,
        (50, 40, 100, 100),
        tmp_path / "sym.png",
        config=config,
        pad_left=30,
        pad_top=25,
        pad_right=0,
        pad_bottom=0,
        overview_marked=False,
    )
    # effective_box = (max(0, 50-30), max(0, 40-25), 100, 100) = (20, 15, 100, 100)
    assert result["crop_rect"] == {"x": 20, "y": 15, "w": 80, "h": 85}
    assert result["pad_left"] == 30
    assert result["pad_top"] == 25
    assert result["pad_right"] == 0
    assert result["pad_bottom"] == 0


def test_symmetric_padding_clamped_to_zero(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(
        image_file,
        (10, 5, 100, 100),
        tmp_path / "clamp.png",
        config=config,
        pad_left=30,
        pad_top=25,
        pad_right=0,
        pad_bottom=0,
        overview_marked=False,
    )
    # effective_box = (max(0, 10-30), max(0, 5-25), 100, 100) = (0, 0, 100, 100)
    assert result["crop_rect"] == {"x": 0, "y": 0, "w": 100, "h": 100}


def test_symmetric_padding_float_fraction(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(
        image_file,
        (50, 40, 100, 100),
        tmp_path / "frac.png",
        config=config,
        pad_left=0.1,
        pad_top=0.1,
        pad_right=0,
        pad_bottom=0,
        overview_marked=False,
    )
    # 0.1 * 240 = 24 -> left = max(0, 50-24) = 26; 0.1 * 160 = 16 -> top = max(0, 40-16) = 24.
    assert result["pad_left"] == 24
    assert result["pad_top"] == 16
    assert result["crop_rect"] == {"x": 26, "y": 24, "w": 74, "h": 76}


def test_default_zero_left_top_padding_preserves_v41_behavior(config, image_file: Path, tmp_path: Path) -> None:
    # Identical call shape to the v4.1 hardening test: only right/bottom pads.
    result = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        tmp_path / "v41.png",
        config=config,
        pad_right=60,
        pad_bottom=60,
        overview_marked=False,
    )
    assert result["crop_rect"] == {"x": 10, "y": 10, "w": 150, "h": 150}
    assert result["pad_left"] == 0
    assert result["pad_top"] == 0
    assert result["box"] == [10, 10, 100, 100]


def test_mcp_enhance_crop_default_symmetric_padding(config, image_file: Path, monkeypatch) -> None:
    from stemma import server

    monkeypatch.setattr(server, "_config", lambda: config)
    staged = config.staging_path / "page.png"
    staged.write_bytes(image_file.read_bytes())
    config.crops_path.mkdir(parents=True, exist_ok=True)
    # Box far from edges on the 240x160 fixture image.
    result = server.enhance_crop(
        str(staged), [80, 60, 120, 100], output_path=str(config.crops_path / "mcp_sym.png")
    )
    # The MCP tool passes pad_left=40, pad_top=40; imaging defaults add
    # pad_right=60, pad_bottom=60.
    assert result["pad_left"] == 40
    assert result["pad_top"] == 40
    # effective = (max(0, 80-40), max(0, 60-40), min(120+60, 240), min(100+60, 160))
    #           = (40, 20, 180, 160)
    assert result["crop_rect"] == {"x": 40, "y": 20, "w": 140, "h": 140}
    assert result["is_act_crop"] is True
    # Full-page box=None still behaves identically (no left/top padding).
    full = server.enhance_crop(str(staged), None, output_path=str(config.crops_path / "mcp_full.png"))
    assert full["is_act_crop"] is False
    assert full["crop_rect"] == {"x": 0, "y": 0, "w": 240, "h": 160}
