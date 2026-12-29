from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from stemma.cli import main
from stemma.config import ConfigError, RepoGuard
from stemma.connectors.cdp import CDPError, discover_cdp_url
from stemma.connectors.iiif import fetch_public, resolve_manifest
from stemma.dates import convert_republican_date, parse_gedcom_date
from stemma.gedcom_model import parse_gedcom
from stemma.imaging import detect_contact_sheet, enhance_crop, verify_crop_sidecar
from stemma.source_integrity import write_bytes_noclobber


def test_bom_option_and_string_path_are_honored(tmp_path: Path) -> None:
    path = tmp_path / "tree.ged"
    path.write_bytes(b"\xef\xbb\xbf0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 TRLR\n")
    allowed = parse_gedcom(path, forbid_bom=False)
    assert "bom" not in {issue.code for issue in allowed.issues}
    assert parse_gedcom(str(path), forbid_bom=False).check().valid
    assert parse_gedcom_date("ABT not-a-date").precision == "unknown"


def test_republican_ordinals_complementary_days_and_roman_validation() -> None:
    pytest.importorskip("convertdate")
    assert convert_republican_date("1ère Vendémiaire an 1") == "1792-09-22"
    assert convert_republican_date("jours complémentaires 1 an 1") == "1793-09-17"
    with pytest.raises(ValueError):
        convert_republican_date("IIII Vendémiaire an 1")


def test_one_pixel_orthogonal_grid_is_detected(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    Draw = pytest.importorskip("PIL.ImageDraw")
    path = tmp_path / "thin-grid.png"
    image = Image.new("RGB", (400, 400), "white")
    draw = Draw.Draw(image)
    for box in ((20, 20, 180, 180), (220, 20, 380, 180), (20, 220, 180, 380), (220, 220, 380, 380)):
        draw.rectangle(box, fill="#eeeeee")
    draw.line((200, 0, 200, 399), fill="#333333", width=1)
    draw.line((0, 200, 399, 200), fill="#333333", width=1)
    image.save(path)
    assert detect_contact_sheet(path) is True


def test_config_aliases_and_strict_phase(config, monkeypatch: pytest.MonkeyPatch) -> None:
    assert config.paths["tree"] == config.gedcom_path
    assert config.get_path("source_index") == config.index_path
    monkeypatch.setenv("STEMMA_PHASE", "2")
    assert RepoGuard.active_phase() == 2
    monkeypatch.setenv("STEMMA_PHASE", "3")
    with pytest.raises(ConfigError):
        RepoGuard.active_phase()


def test_relative_noclobber_and_sidecar_stay_under_root(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    written = write_bytes_noclobber("nested/source.bin", b"synthetic", allowed_root=root)
    assert written == root / "nested" / "source.bin"
    outside = tmp_path / "outside.bin"
    with pytest.raises(PermissionError):
        write_bytes_noclobber(outside, b"synthetic", allowed_root=root)
    assert not outside.with_name("outside.bin.error.json").exists()
    assert (root / ".errors" / "outside.bin.error.json").is_file()


def test_simple_opener_and_direct_iiif_json() -> None:
    manifest = {"items": [{"id": "https://example.test/canvas/1", "label": "One"}]}
    response = fetch_public("https://example.test/manifest", opener=lambda url: manifest)
    assert response.json() == manifest
    locator = resolve_manifest(manifest, portal="agatha")
    assert locator.idx_0 == 0


def test_cdp_explicit_empty_probe_list_does_not_fallback(config) -> None:
    config.connectors["cdp_probe_urls"] = ["http://should-not-be-used.test"]
    calls = []
    with pytest.raises(CDPError):
        discover_cdp_url(config, probe_urls=[], env={}, opener=lambda url: calls.append(url))
    assert calls == []


def test_cli_propagates_mcp_status_and_audit(monkeypatch: pytest.MonkeyPatch, config, capsys) -> None:
    import stemma.server as server

    monkeypatch.setattr(server, "main", lambda: 7)
    assert main(["mcp"]) == 7
    assert capsys.readouterr().out == ""
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    assert main(["--root", str(config.root), "gedcom-check", "--audit"]) == 0


def test_full_page_enhancement_is_not_an_act_crop(config, image_file: Path, tmp_path: Path) -> None:
    result = enhance_crop(image_file, output_path=tmp_path / "full.png", config=config)
    assert result["is_act_crop"] is False
    assert verify_crop_sidecar(result["output_path"]) is False


def test_competing_noclobber_writers_have_one_winner(tmp_path: Path) -> None:
    root = tmp_path / "staging"

    def write(index: int) -> str:
        try:
            write_bytes_noclobber("same.bin", bytes([index]), allowed_root=root)
            return "ok"
        except FileExistsError:
            return "exists"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(write, range(16)))
    assert results.count("ok") == 1
    assert results.count("exists") == 15
    assert not list(root.glob("*.part"))
