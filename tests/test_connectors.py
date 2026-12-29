from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from stemma.connectors import ad02, ad60, agatha
from stemma.connectors.cdp import CDPError, discover_cdp_url
from stemma.connectors.iiif import HTTPResult, resolve_manifest
from stemma.connectors.matchid import MatchidClient
from stemma.connectors.throttle import Throttle, retry_after_seconds
from stemma.hitl import HitlPauseError, get_active_pauses
from stemma.source_integrity import detect_mime_magic, validate_image_file, write_bytes_noclobber


def test_magic_mime_image_validation_and_phash(image_file: Path) -> None:
    assert detect_mime_magic(b"\x89PNG\r\n\x1a\n" + b"fixture") == "image/png"
    assert detect_mime_magic(b"\xff\xd8\xffixture") == "image/jpeg"
    assert detect_mime_magic(b"%PDF-1.4\n") == "application/pdf"
    result = validate_image_file(image_file, blur=True)
    assert result["valid"], result
    assert result["mime"] == "image/png"
    assert result["width"] == 240 and result["height"] == 160
    assert len(result["dhash"]) == 16
    assert result["blur_score"] is not None


def test_no_clobber_write_and_error_sidecar(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    destination = root / "source.bin"
    written = write_bytes_noclobber(destination, b"synthetic", allowed_root=root)
    assert written.read_bytes() == b"synthetic"
    with pytest.raises(FileExistsError):
        write_bytes_noclobber(destination, b"replacement", allowed_root=root)
    assert destination.read_bytes() == b"synthetic"
    sidecar = destination.with_name(destination.name + ".error.json")
    assert sidecar.is_file()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["error"] == "FileExistsError"
    assert not destination.with_name(destination.name + ".part").exists()
    with pytest.raises(PermissionError):
        write_bytes_noclobber(tmp_path / "outside.bin", b"x", allowed_root=root)


def test_throttle_persists_retry_after_and_uses_generic_ua(config) -> None:
    now = [1_000.0]
    sleeps = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = Throttle(config, clock=lambda: now[0], sleep=sleep)
    assert limiter.headers()["User-Agent"] == "stemma-genealogy/0.1"
    assert limiter.record_response("https://example.test/search", retry_after="120") == 120
    limiter.wait("https://example.test/search")
    assert sleeps[0] == 120
    assert limiter.path.is_file()
    http_date = "Wed, 01 Jan 2025 00:01:00 GMT"
    expected = retry_after_seconds(http_date, now=1_735_689_600.0)
    assert expected == 60


def test_cdp_dynamic_probe_is_verified_and_not_a_port_scan(config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_CDP_URL", raising=False)
    config.connectors["cdp_probe_urls"] = ["http://cdp-one.test", "http://cdp-two.test"]
    calls = []

    def opener(url, **kwargs):
        calls.append(url)
        if "one" in url:
            raise OSError("synthetic unavailable")
        return {"webSocketDebuggerUrl": "ws://cdp-two.test/devtools/browser/synthetic"}

    assert discover_cdp_url(config, opener=opener).startswith("ws://")
    assert calls == ["http://cdp-one.test/json/version", "http://cdp-two.test/json/version"]
    with pytest.raises(CDPError):
        discover_cdp_url(config, probe_urls=[], opener=lambda url, **kwargs: {})


def test_iiif_manifest_requires_unique_canvas_and_builds_locator() -> None:
    manifest = {
        "items": [
            {"id": "https://example.test/canvas/1", "label": {"en": ["One"]}, "images": []},
            {"id": "https://example.test/canvas/2", "label": {"en": ["Two"]}, "images": []},
        ]
    }
    with pytest.raises(Exception):
        resolve_manifest(manifest)
    locator = resolve_manifest(manifest, "Two", portal="agatha", record="synthetic")
    assert locator.idx_0 == 1 and locator.idx_1 == 2
    assert locator.canvas_id.endswith("/2") and locator.portal == "agatha"


class FakeThrottle:
    def __init__(self):
        self.retry_records = []
        self.waits = []

    def wait(self, url):
        self.waits.append(url)

    def record_response(self, url, response):
        self.retry_records.append((url, response.status))

    def headers(self):
        return {"User-Agent": "stemma-genealogy/0.1"}


def test_matchid_pagination_and_one_429_retry(config) -> None:
    throttle = FakeThrottle()
    calls = []

    def transport(url, headers):
        calls.append((url, headers))
        page = int(parse_qs(urlparse(url).query)["page"][0])
        if page == 1 and len(calls) == 1:
            return HTTPResult(429, {"Retry-After": "0"}, b"busy", url)
        if page == 1:
            payload = [{"id": "synthetic-1"}, {"id": "synthetic-2"}]
        else:
            payload = [{"id": "synthetic-3"}]
        return HTTPResult(200, {}, json.dumps(payload).encode(), url)

    client = MatchidClient(config, base_url="https://example.test/search", transport=transport, throttle=throttle)
    result = client.search("Jean Dupont", size=2, max_pages=3)
    assert result["pages_fetched"] == 2
    assert result["count"] == 3
    assert len(throttle.retry_records) == 1
    assert "living persons" in result["living_persons_note"]
    assert all(headers["User-Agent"] == "stemma-genealogy/0.1" for _, headers in calls)


def test_all_pilot_portals_pause_on_hitl_and_allow_public_200(config) -> None:
    for module in (agatha, ad02, ad60):
        assert module.detect_hitl({"html": "<p>ordinary page</p>"}, config=config) is False
        with pytest.raises(HitlPauseError):
            module.detect_hitl({"html": "<div class='recaptcha'>challenge</div>"}, config=config)
        assert get_active_pauses(module.PORTAL, config=config)
    response = HTTPResult(200, {}, b'{"items": []}', "https://example.test/iiif")
    result = agatha.fetch_public_iiif(
        "https://example.test/iiif",
        config=config,
        opener=lambda url, **kwargs: response,
    )
    assert result.status == 200
    config.connectors["portals"] = {"agatha": {"allow_public_iiif": False}}
    with pytest.raises(Exception):
        agatha.fetch_public_iiif("https://example.test/iiif", config=config, opener=lambda url, **kwargs: response)


def test_public_challenge_becomes_pause_not_bypass(config) -> None:
    response = HTTPResult(200, {}, b"<html>recaptcha</html>", "https://example.test/challenge")
    with pytest.raises(HitlPauseError):
        ad02.fetch_public_iiif(
            "https://example.test/challenge",
            config=config,
            opener=lambda url, **kwargs: response,
        )
    assert get_active_pauses("ad02", config=config)


def test_portal_download_validates_dedups_and_never_clobbers(config, image_file: Path) -> None:
    data = image_file.read_bytes()
    first = agatha.download_source(
        "https://example.test/image.png",
        "first.png",
        config=config,
        fetcher=lambda url: data,
    )
    assert first["duplicate"] is False
    assert Path(first["written_path"]).is_file()
    second = agatha.download_source(
        "https://example.test/image.png",
        "second.png",
        config=config,
        fetcher=lambda url: data,
    )
    assert second["duplicate"] is True
    assert not (config.staging_path / "second.png").exists()
    with pytest.raises(FileExistsError):
        agatha.download_source(
            "https://example.test/other.png",
            "first.png",
            config=config,
            fetcher=lambda url: data + b"different",
        )
