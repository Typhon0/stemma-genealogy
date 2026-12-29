"""Hardening regression tests for the v4.2a security & correctness pass.

All fixtures are 100% synthetic (Jean Dupont, Marie Martin, Commune-Test,
example.test portals, injected transports).  Covers the six v4.2a blocks:
MCP path confinement and imaging hardening, hardened HTTP transport, HITL /
Throttle / WAF markers / pre-download dedup, binary integrity and HTTP 200
placeholder handling, IIIF Presentation 3.0 / Image API 2.1, and
possibly_living / dates / phase2 / secret-scanning hardening.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import socket
from datetime import date
from pathlib import Path
from urllib.error import HTTPError

import pytest
import yaml

from stemma import server
from stemma.connectors._http import (
    MAX_JSON_BYTES,
    TransportError,
    assert_public_url,
    fetch_url,
)
from stemma.connectors.iiif import HTTPResult, PublicAccessError, fetch_public, resolve_manifest
from stemma.connectors.matchid import MatchidClient, MatchidError
from stemma.connectors.throttle import QuarantinedHostError, Throttle, retry_after_seconds
from stemma.imaging import MAX_IMAGE_PIXELS, ImagingError, _open_image, enhance_crop
from stemma.source_integrity import detect_mime_magic, validate_image_file, write_bytes_noclobber

HEAD = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"


def _gedcom(*records: str) -> str:
    return HEAD + "".join(records) + "0 TRLR\n"


def _png_bytes(width: int, height: int, color: str = "white") -> bytes:
    Image = pytest.importorskip("PIL.Image")
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _noisy_png_bytes(width: int = 120, height: int = 90) -> bytes:
    Image = pytest.importorskip("PIL.Image")
    import random

    rng = random.Random(42)
    image = Image.new("RGB", (width, height))
    for x in range(width):
        for y in range(height):
            image.putpixel((x, y), (rng.randrange(256), rng.randrange(256), rng.randrange(256)))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeResponse:
    """Minimal chunked response for the injected ``connect`` transport."""

    def __init__(self, status: int, headers: dict, body: bytes, url: str):
        self.status = status
        self.headers = headers
        self._body = body
        self._pos = 0
        self.url = url
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = len(self._body) - self._pos
        chunk = self._body[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


def _redirect(url: str, location: str) -> HTTPError:
    return HTTPError(url, 302, "Found", {"Location": location}, io.BytesIO(b""))


# ---------------------------------------------------------------------------
# Block 1: MCP path confinement and imaging hardening
# ---------------------------------------------------------------------------


def test_mcp_enhance_crop_confines_output_and_image_paths(
    config, image_file: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    staged_image = config.staging_path / "page.png"
    staged_image.write_bytes(image_file.read_bytes())
    # Accepted: image under staging/, output under crops root.
    result = server.enhance_crop(
        str(staged_image), [0, 0, 50, 50], output_path=str(config.crops_path / "ok.png")
    )
    assert Path(result["output_path"]).is_file()
    # Refused: output outside the crops root.
    with pytest.raises(PermissionError):
        server.enhance_crop(str(staged_image), [0, 0, 50, 50], output_path=str(tmp_path / "evil.png"))
    # Refused: image outside staging/sources/crops roots.
    with pytest.raises(PermissionError):
        server.enhance_crop(str(image_file), [0, 0, 50, 50], output_path=str(config.crops_path / "x.png"))


def test_mcp_enhance_crop_refuses_symlinks_and_clobber(config, image_file: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    staged_image = config.staging_path / "page.png"
    staged_image.write_bytes(image_file.read_bytes())
    config.crops_path.mkdir(parents=True, exist_ok=True)
    # Symlinked output path (even inside the crops root) is refused.
    link = config.crops_path / "link.png"
    link.symlink_to(tmp_path / "target.png")
    with pytest.raises(ImagingError):
        server.enhance_crop(str(staged_image), [0, 0, 50, 50], output_path=str(link))
    # Symlinked image path escaping the roots is refused.
    escape = config.staging_path / "escape.png"
    escape.symlink_to(image_file)
    with pytest.raises(PermissionError):
        server.enhance_crop(str(escape), [0, 0, 50, 50], output_path=str(config.crops_path / "y.png"))
    # Dangling symlinked image path is refused.
    dangling = config.staging_path / "dangling.png"
    dangling.symlink_to(tmp_path / "missing" / "nope.png")
    with pytest.raises(PermissionError):
        server.enhance_crop(str(dangling), [0, 0, 50, 50], output_path=str(config.crops_path / "z.png"))
    # No-clobber: a second crop to the same output is refused.
    output = str(config.crops_path / "once.png")
    server.enhance_crop(str(staged_image), [0, 0, 50, 50], output_path=output)
    with pytest.raises(FileExistsError):
        server.enhance_crop(str(staged_image), [0, 0, 50, 50], output_path=output)


def test_mcp_gedcom_and_index_paths_confined_to_root(config, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    outside = tmp_path / "outside.ged"
    outside.write_text(_gedcom(), encoding="utf-8")
    with pytest.raises(PermissionError):
        server.gedcom_query("Jean", gedcom_path=str(outside))
    with pytest.raises(PermissionError):
        server.index_check(str(tmp_path / "INDEX.yaml"))
    # Accepted: paths under the repository root.
    assert server.gedcom_query("Jean", gedcom_path=str(config.gedcom_path))["total"] >= 1
    assert isinstance(server.index_check(str(config.index_path)), dict)


def test_mcp_vision_paths_confined(config, image_file: Path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    with pytest.raises(PermissionError):
        server.vision_screen(str(image_file))
    with pytest.raises(PermissionError):
        server.vision_transcribe(str(image_file))


def test_open_image_applies_exif_orientation_before_crop(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    path = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (40, 20), "red")
    exif = image.getexif()
    exif[0x0112] = 6  # rotate 90° CW on display
    image.save(path, format="JPEG", exif=exif)
    opened = _open_image(path)
    try:
        assert (opened.width, opened.height) == (20, 40)
    finally:
        opened.close()
    # A box valid only in the displayed orientation crops without error.
    result = enhance_crop(path, (0, 0, 20, 40), tmp_path / "crop.png", overview_marked=False)
    assert Path(result["output_path"]).is_file()


def test_max_image_pixels_enforced_before_load(image_file: Path) -> None:
    assert MAX_IMAGE_PIXELS == 120_000_000
    with pytest.raises(ImagingError):
        _open_image(image_file, max_pixels=100)
    with pytest.raises(ImagingError):
        enhance_crop(image_file, (0, 0, 10, 10), max_pixels=100)


def test_atomic_writes_leave_no_partial_files(config, image_file: Path, tmp_path: Path, monkeypatch) -> None:
    import stemma.imaging as imaging

    real_replace = os.replace

    def failing_replace(src, dst):
        raise OSError("simulated crash")

    monkeypatch.setattr(imaging.os, "replace", failing_replace)
    with pytest.raises(OSError):
        enhance_crop(image_file, (0, 0, 50, 50), tmp_path / "atomic.png", config=config)
    monkeypatch.setattr(imaging.os, "replace", real_replace)
    assert not list(tmp_path.glob("*.part"))
    assert not (tmp_path / "atomic.png").exists()


def test_sidecar_detects_tampered_source_sha256(config, image_file: Path, tmp_path: Path) -> None:
    from stemma.imaging import crop_sidecar_status, verify_crop_sidecar

    result = enhance_crop(image_file, (0, 0, 50, 50), tmp_path / "crop.png", config=config)
    crop = Path(result["output_path"])
    assert verify_crop_sidecar(crop) is True
    image_file.write_bytes(image_file.read_bytes() + b"tampered-source")
    status = crop_sidecar_status(crop)
    assert status["checks"]["source_sha256_matches"] is False
    assert status["valid"] is False
    assert verify_crop_sidecar(crop) is False


# ---------------------------------------------------------------------------
# Block 2: hardened HTTP transport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.test/x",
        "http://127.0.0.1/x",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/x",
        "http://[::ffff:127.0.0.1]/x",
        "http://[64:ff9b::1]/x",
        "http://10.0.0.5/x",
    ],
)
def test_fetch_public_rejects_forbidden_schemes_and_literal_ips(url: str) -> None:
    with pytest.raises(PublicAccessError) as excinfo:
        fetch_public(url, opener=lambda u, **k: HTTPResult(200, {}, b"{}", u))
    assert excinfo.value.reason in {"scheme_not_allowed", "non_public_ip"}
    assert excinfo.value.status_code is None


def test_dns_preconnect_check_rejects_private_resolution(monkeypatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("10.0.0.5", 80))]
    )
    with pytest.raises(TransportError) as excinfo:
        assert_public_url("http://example.test/", resolve_dns=True)
    assert excinfo.value.code == "non_public_ip"
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("93.184.216.34", 80))]
    )
    assert_public_url("http://example.test/", resolve_dns=True)


def test_redirect_cross_origin_https_strips_sensitive_headers() -> None:
    calls = []

    def connect(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _redirect("https://a.test/start", "https://b.test/mid")
        return FakeResponse(200, {"Content-Type": "application/json"}, b"{}", request.full_url)

    result = fetch_url(
        "https://a.test/start",
        headers={
            "User-Agent": "ua",
            "Accept": "application/json",
            "Cookie": "c",
            "Authorization": "Bearer x",
            "X-API-Key": "k",
        },
        connect=connect,
    )
    assert result.status == 200 and result.url == "https://b.test/mid"
    assert len(calls) == 2
    second = {name.lower() for name in calls[1].headers}
    assert "cookie" not in second and "authorization" not in second and "x-api-key" not in second
    assert "user-agent" in second and "accept" in second


def test_redirect_limits_downgrade_and_plaintext_rules() -> None:
    # More than 5 hops is refused.
    def endless(request, timeout):
        raise _redirect(request.full_url, f"https://a.test/hop{len(request.full_url)}")

    with pytest.raises(TransportError) as excinfo:
        fetch_url("https://a.test/start", connect=endless)
    assert excinfo.value.code == "too_many_redirects"
    # HTTPS -> HTTP downgrade is refused.
    with pytest.raises(TransportError) as excinfo:
        fetch_url("https://a.test/x", connect=lambda r, t: (_ for _ in ()).throw(_redirect(r.full_url, "http://a.test/y")))
    assert excinfo.value.code == "downgrade_refused"
    # Cross-origin plaintext HTTP redirect is refused.
    with pytest.raises(TransportError) as excinfo:
        fetch_url("http://a.test/x", connect=lambda r, t: (_ for _ in ()).throw(_redirect(r.full_url, "http://b.test/y")))
    assert excinfo.value.code == "plaintext_redirect_refused"
    # Same-origin HTTP redirect is allowed.
    calls = []

    def same_origin(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _redirect(request.full_url, "http://a.test/y")
        return FakeResponse(200, {}, b"ok", request.full_url)

    assert fetch_url("http://a.test/x", connect=same_origin).body == b"ok"


def test_decompressed_stream_cap_and_content_length_truncation() -> None:
    bomb = gzip.compress(b"A" * 200_000)
    with pytest.raises(TransportError) as excinfo:
        fetch_url(
            "https://a.test/bomb",
            max_bytes=1024,
            connect=lambda r, t: FakeResponse(200, {"Content-Encoding": "gzip"}, bomb, r.full_url),
        )
    assert excinfo.value.code == "response_too_large"
    # Under the cap, gzip is decompressed on the fly.
    small = gzip.compress(b"hello world")
    result = fetch_url(
        "https://a.test/ok",
        connect=lambda r, t: FakeResponse(200, {"Content-Encoding": "gzip"}, small, r.full_url),
    )
    assert result.body == b"hello world"
    # A lying Content-Length is detected as truncation.
    with pytest.raises(TransportError) as excinfo:
        fetch_url(
            "https://a.test/truncated",
            connect=lambda r, t: FakeResponse(200, {"Content-Length": "100"}, b"x" * 50, r.full_url),
        )
    assert excinfo.value.code == "truncated_response"
    # An honest Content-Length passes.
    result = fetch_url(
        "https://a.test/honest",
        connect=lambda r, t: FakeResponse(200, {"Content-Length": "5"}, b"hello", r.full_url),
    )
    assert result.body == b"hello"


def test_http_error_is_closed_and_body_bounded() -> None:
    fp = io.BytesIO(b"error body")
    error = HTTPError("https://a.test/x", 404, "Not Found", {}, fp)

    def connect(request, timeout):
        raise error

    result = fetch_url("https://a.test/x", connect=connect)
    assert result.status == 404
    assert fp.closed is True
    # A huge error body is bounded by the cap instead of OOMing.
    big = HTTPError("https://a.test/y", 500, "Err", {}, io.BytesIO(b"z" * (MAX_JSON_BYTES + 5_000_000)))
    result = fetch_url("https://a.test/y", max_bytes=1024, connect=lambda r, t: (_ for _ in ()).throw(big))
    assert result.status == 500
    assert len(result.body) <= 1024


def test_fetch_public_calls_throttle_and_never_decodes_binary() -> None:
    waits = []

    class FakeThrottle:
        def wait(self, url):
            waits.append(url)

    response = HTTPResult(200, {"Content-Type": "image/png"}, b"\x89PNG\r\n\x1a\nrecaptcha-bytes", "https://a.test/img")
    result = fetch_public(
        "https://a.test/img",
        opener=lambda u, **k: response,
        throttle=FakeThrottle(),
    )
    assert waits == ["https://a.test/img"]
    # Binary image payloads are never scanned for challenge markers.
    assert result.body == response.body
    # JSON payloads are not scanned either.
    json_response = HTTPResult(200, {"Content-Type": "application/json"}, b'{"note": "altcha just a moment"}', "https://a.test/j")
    assert fetch_public("https://a.test/j", opener=lambda u, **k: json_response).status == 200


def test_fetch_public_classifies_challenges_only_on_interactive_statuses() -> None:
    html = b"<html><title>Just a moment...</title></html>"
    # 403 + HTML challenge -> reason "challenge".
    with pytest.raises(PublicAccessError) as excinfo:
        fetch_public("https://a.test/x", opener=lambda u, **k: HTTPResult(403, {"Content-Type": "text/html"}, html, u))
    assert excinfo.value.reason == "challenge" and excinfo.value.status_code == 403
    # 404 + HTML challenge page -> plain http_error, never a challenge.
    with pytest.raises(PublicAccessError) as excinfo:
        fetch_public("https://a.test/x", opener=lambda u, **k: HTTPResult(404, {"Content-Type": "text/html"}, html, u))
    assert excinfo.value.reason == "http_error" and excinfo.value.status_code == 404
    # Clean non-200 message phrasing.
    with pytest.raises(PublicAccessError) as excinfo:
        fetch_public("https://a.test/x", opener=lambda u, **k: HTTPResult(500, {}, b"oops", u))
    assert str(excinfo.value) == "Public endpoint returned HTTP 500"


# ---------------------------------------------------------------------------
# Block 3: HITL, Throttle, WAF markers, pre-download dedup
# ---------------------------------------------------------------------------


def test_download_source_hitl_only_for_interactive_statuses(config) -> None:
    from stemma.connectors._portal import ConnectorError, download_source
    from stemma.hitl import HitlPauseError, get_active_pauses

    for status in (404, 500):
        with pytest.raises(ConnectorError):
            download_source(
                "https://example.test/x.png",
                f"s{status}.png",
                portal="agatha",
                config=config,
                fetcher=lambda url, s=status: HTTPResult(
                    s, {"Content-Type": "text/html"}, b"<html>Just a moment...</html>", url
                ),
            )
        assert get_active_pauses("agatha", config=config) == []
    for status in (401, 403, 429):
        with pytest.raises(HitlPauseError):
            download_source(
                "https://example.test/x.png",
                f"s{status}.png",
                portal="agatha",
                config=config,
                fetcher=lambda url, s=status: HTTPResult(s, {}, b"denied", url),
            )
        assert get_active_pauses("agatha", config=config)


def test_fetch_public_iiif_404_never_pauses(config) -> None:
    from stemma.connectors._portal import fetch_public_iiif
    from stemma.hitl import get_active_pauses

    with pytest.raises(PublicAccessError) as excinfo:
        fetch_public_iiif(
            "https://example.test/missing",
            portal="agatha",
            config=config,
            opener=lambda u, **k: HTTPResult(404, {}, b"nope", u),
        )
    assert excinfo.value.status_code == 404
    assert get_active_pauses("agatha", config=config) == []
    # Legacy unstructured error with an exact HTTP 403 pattern still pauses.
    def legacy_opener(url, **kwargs):
        raise PublicAccessError("Public endpoint returned HTTP 403")

    with pytest.raises(Exception):
        fetch_public_iiif("https://example.test/legacy", portal="ad02", config=config, opener=legacy_opener)
    assert get_active_pauses("ad02", config=config)


@pytest.mark.parametrize(
    "headers,body,status,expected_reason",
    [
        ({"cf-mitigated": "challenge", "Content-Type": "text/html"}, b"<html></html>", 403, "cloudflare"),
        ({"Content-Type": "text/html"}, b"<html><title>Just a moment...</title></html>", 403, "cloudflare"),
        ({"Content-Type": "text/html"}, b"<html>/TSPD/ challenge</html>", 429, "tspd"),
        ({"Content-Type": "text/html"}, b"<html>altcha widget</html>", 401, "altcha"),
    ],
)
def test_waf_markers_detected_in_scope(config, headers, body, status, expected_reason) -> None:
    from stemma.connectors._portal import download_source
    from stemma.hitl import HitlPauseError, get_active_pauses

    with pytest.raises(HitlPauseError):
        download_source(
            "https://example.test/waf.png",
            "waf.png",
            portal="agatha",
            config=config,
            fetcher=lambda url: HTTPResult(status, headers, body, url),
        )
    pauses = get_active_pauses("agatha", config=config)
    assert pauses and pauses[-1]["reason"] == expected_reason


def test_waf_markers_never_fire_on_json_or_binary(config, image_file: Path) -> None:
    from stemma.connectors._portal import detect_hitl, download_source
    from stemma.hitl import get_active_pauses

    payload = image_file.read_bytes() + b"altcha just a moment /TSPD/"
    result = download_source(
        "https://example.test/img.png",
        "img.png",
        portal="agatha",
        config=config,
        fetcher=lambda url: HTTPResult(200, {"Content-Type": "image/png"}, payload, url),
    )
    assert result["duplicate"] is False
    assert get_active_pauses("agatha", config=config) == []
    # Explicit JSON/binary Content-Types are never scanned, even on 403.
    assert (
        detect_hitl(
            {"html": b'{"x": "altcha just a moment /TSPD/ recaptcha"}'},
            portal="agatha",
            config=config,
            headers={"Content-Type": "application/json"},
            status=403,
        )
        is False
    )
    assert (
        detect_hitl(
            {"html": payload},
            portal="agatha",
            config=config,
            headers={"Content-Type": "image/png"},
            status=403,
        )
        is False
    )
    assert get_active_pauses("agatha", config=config) == []


def test_retry_after_hardening(config) -> None:
    import math

    for bad in ("inf", "-inf", "nan"):
        with pytest.raises(ValueError):
            retry_after_seconds(bad)
    assert retry_after_seconds("-5") == 0.0
    assert retry_after_seconds("120") == 120.0
    assert retry_after_seconds("99999") == 3600.0  # capped
    assert math.isfinite(retry_after_seconds(" Wed, 01 Jan 2025 00:01:00 GMT ", now=1_735_689_600.0))
    # Case-insensitive header lookup.
    limiter = Throttle(config)
    assert limiter.record_response("https://example.test/s", {"headers": {"RETRY-AFTER": "30"}}) == 30.0
    assert limiter.record_response("https://example.test/s", retry_after="99999") == 3600.0


def test_atomic_write_json_rejects_nan(tmp_path: Path) -> None:
    from stemma.state_io import atomic_write_json

    with pytest.raises(ValueError):
        atomic_write_json(tmp_path / "state.json", {"value": float("nan")})


def test_matchid_fail_fast_on_long_retry_after(config) -> None:
    class FakeThrottle:
        def __init__(self, retry_s):
            self.retry_s = retry_s
            self.waits = []

        def wait(self, url):
            self.waits.append(url)

        def record_response(self, url, response):
            return self.retry_s

        def headers(self):
            return {"User-Agent": "stemma-genealogy/0.1"}

    calls = []

    def transport(url, headers=None):
        calls.append(url)
        return HTTPResult(429, {"Retry-After": "120"}, b"busy", url)

    throttle = FakeThrottle(120.0)
    client = MatchidClient(
        config,
        base_url="https://example.test/search",
        transport=transport,
        throttle=throttle,
        fail_fast_retry_after_s=10.0,
    )
    with pytest.raises(MatchidError) as excinfo:
        client.search("Jean Dupont")
    assert excinfo.value.code == "rate_limited"
    assert excinfo.value.retry_after_s == 120.0
    assert excinfo.value.remedy
    # No retry sleep was performed.
    assert len(throttle.waits) == 1 and len(calls) == 1


def test_server_matchid_search_returns_structured_rate_limited(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)

    def fake_search(*args, **kwargs):
        raise MatchidError(
            "MatchID returned HTTP 429 with Retry-After 120s",
            code="rate_limited",
            retry_after_s=120.0,
            remedy="Wait for the persisted delay to expire before retrying",
        )

    monkeypatch.setattr("stemma.connectors.matchid.matchid_search", fake_search)
    result = server.matchid_search("Jean Dupont")
    assert result["code"] == "rate_limited"
    assert result["retry_after_s"] == 120.0
    assert result["remedy"] and result["error"]


def test_logical_dedup_runs_before_any_fetch(config, image_file: Path) -> None:
    from stemma.connectors._portal import download_source
    from stemma.source_integrity import SourceLocator

    data = image_file.read_bytes()
    locator = SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-1")
    fetches = []

    def fetcher(url):
        fetches.append(url)
        return data

    first = download_source(
        "https://example.test/a.png", "a.png", portal="agatha", config=config, locator=locator, fetcher=fetcher
    )
    assert first["duplicate"] is False and len(fetches) == 1
    second = download_source(
        "https://example.test/b.png", "b.png", portal="agatha", config=config, locator=locator, fetcher=fetcher
    )
    assert second["duplicate"] is True and second["duplicate_kind"] == "logical"
    assert len(fetches) == 1  # zero network calls on repeat
    assert not (config.staging_path / "b.png").exists()


def test_throttle_hourly_budget_and_403_quarantine(config) -> None:
    now = [1_000.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    limiter = Throttle(config, clock=lambda: now[0], sleep=sleep, min_delay_s=0, max_requests_per_hour=2)
    limiter.wait("https://example.test/a")
    limiter.wait("https://example.test/a")
    waited = limiter.wait("https://example.test/a")
    assert sleeps == [3600.0] and waited == 3600.0
    # HTTP 403 quarantines the host; wait() raises immediately without sleeping.
    sleeps.clear()
    limiter.record_response("https://example.test/b", HTTPResult(403, {}, b"no", "https://example.test/b"))
    with pytest.raises(QuarantinedHostError):
        limiter.wait("https://example.test/b")
    assert sleeps == []


# ---------------------------------------------------------------------------
# Block 4: binary integrity and HTTP 200 placeholder handling
# ---------------------------------------------------------------------------


def test_bounded_read_rejects_fifo_and_symlink(tmp_path: Path) -> None:
    from stemma.source_integrity import _read_regular_file_bounded

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        _read_regular_file_bounded(fifo, 1024)
    target = tmp_path / "real.png"
    target.write_bytes(_png_bytes(4, 4))
    link = tmp_path / "link.png"
    link.symlink_to(target)
    with pytest.raises(OSError):
        _read_regular_file_bounded(link, 1024)
    result = validate_image_file(link)
    assert result["valid"] is False and result["errors"][0]["code"] == "read_error"
    # Size cap is enforced.
    with pytest.raises(OSError):
        _read_regular_file_bounded(target, 4)


def test_write_noclobber_refuses_dangling_symlink_before_resolve(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    root.mkdir()
    dangling = root / "dangling.bin"
    dangling.symlink_to(tmp_path / "missing" / "target.bin")
    with pytest.raises(PermissionError):
        write_bytes_noclobber(dangling, b"x", allowed_root=root)
    assert not (tmp_path / "missing" / "target.bin").exists()
    # Symlinked parent directory inside the root is refused too.
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PermissionError):
        write_bytes_noclobber(root / "linked" / "escape.bin", b"x", allowed_root=root)
    assert not (outside / "escape.bin").exists()


def test_svg_detection_is_case_insensitive() -> None:
    assert detect_mime_magic(b"   <SVG xmlns='http://www.w3.org/2000/svg'>") == "image/svg+xml"
    assert detect_mime_magic(b"<!-- comment --><svg viewBox='0 0 1 1'/>") == "image/svg+xml"
    assert detect_mime_magic(b"\x89PNG\r\n\x1a\nfixture") == "image/png"


def test_png_missing_iend_is_rejected(tmp_path: Path) -> None:
    data = _png_bytes(8, 8)
    assert data[-12:-8] == b"\x00\x00\x00\x00IEND" or b"IEND" in data[-12:]
    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(data[:-12])  # strip the IEND chunk
    result = validate_image_file(truncated)
    assert result["valid"] is False
    assert "truncated_image" in {error["code"] for error in result["errors"]}
    whole = tmp_path / "whole.png"
    whole.write_bytes(data)
    assert validate_image_file(whole)["valid"] is True


def _jpeg_with_exif_thumbnail_and_truncated_scan() -> bytes:
    # APP1 carries a complete thumbnail JPEG (with its own FF D9); the main
    # scan that follows has no EOI, so only a SOS-aware parser notices.
    thumbnail = b"\xff\xd8\xff\xd9"
    app1_payload = b"Exif\x00\x00" + thumbnail
    app1 = b"\xff\xe1" + (len(app1_payload) + 2).to_bytes(2, "big") + app1_payload
    sos_header = b"\x00\x08\x01\x01\x00\x00\x3f\x00"
    scan = b"\x01\x02\xff\x00\x03\x04"  # entropy data with a stuffed byte, no EOI
    return b"\xff\xd8" + app1 + b"\xff\xda" + sos_header + scan


def test_jpeg_exif_thumbnail_never_masks_truncated_scan(tmp_path: Path) -> None:
    truncated = tmp_path / "thumb-truncated.jpg"
    truncated.write_bytes(_jpeg_with_exif_thumbnail_and_truncated_scan())
    result = validate_image_file(truncated)
    assert result["mime"] == "image/jpeg"
    assert result["valid"] is False
    assert "truncated_image" in {error["code"] for error in result["errors"]}
    # A real JPEG with a proper EOI passes.
    Image = pytest.importorskip("PIL.Image")
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(buffer, format="JPEG")
    whole = tmp_path / "whole.jpg"
    whole.write_bytes(buffer.getvalue())
    assert validate_image_file(whole)["valid"] is True


def test_blank_pages_with_identical_dhash_do_not_block(config) -> None:
    from stemma.connectors._portal import download_source
    from stemma.source_integrity import SourceLocator

    first_data = _png_bytes(240, 160, "white")
    second_data = _png_bytes(300, 200, "white")  # different bytes, same blank dhash
    first_file = config.staging_path / "blank1.png"
    first_file.write_bytes(first_data)
    second_file = config.staging_path / "blank2.png"
    second_file.write_bytes(second_data)
    first_dhash = validate_image_file(first_file)["dhash"]
    second_dhash = validate_image_file(second_file)["dhash"]
    assert first_dhash == second_dhash and first_data != second_data
    first = download_source(
        "https://example.test/b1.png",
        "b1.png",
        portal="agatha",
        config=config,
        locator=SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-1"),
        fetcher=lambda url: first_data,
    )
    assert first["duplicate"] is False
    # Same perceptual hash under a distinct (record, canvas): no blocking error.
    second = download_source(
        "https://example.test/b2.png",
        "b2.png",
        portal="agatha",
        config=config,
        locator=SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-2"),
        fetcher=lambda url: second_data,
    )
    assert second["duplicate"] is False


def test_corroborated_placeholder_blocks_and_uncorroborated_warns(config) -> None:
    from stemma.connectors._portal import ConnectorError, download_source
    from stemma.source_integrity import SourceLocator

    tiny = _png_bytes(1, 1, "white")
    assert len(tiny) < 2048
    download_source(
        "https://example.test/t1.png",
        "t1.png",
        portal="agatha",
        config=config,
        locator=SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-1"),
        fetcher=lambda url: tiny,
    )
    # Byte-identical tiny payload under a distinct record + small-size signal.
    with pytest.raises(ConnectorError) as excinfo:
        download_source(
            "https://example.test/t2.png",
            "t2.png",
            portal="agatha",
            config=config,
            locator=SourceLocator(portal="agatha", record="rec-2", canvas_id="canvas-1"),
            fetcher=lambda url: tiny,
        )
    assert excinfo.value.code == "suspected_block_placeholder"
    assert not (config.staging_path / "t2.png").exists()
    # Byte-identical large noisy payload without corroborating signals: soft flag.
    noisy = _noisy_png_bytes()
    assert len(noisy) >= 2048
    download_source(
        "https://example.test/n1.png",
        "n1.png",
        portal="agatha",
        config=config,
        locator=SourceLocator(portal="agatha", record="rec-3", canvas_id="canvas-1"),
        fetcher=lambda url: noisy,
    )
    soft = download_source(
        "https://example.test/n2.png",
        "n2.png",
        portal="agatha",
        config=config,
        locator=SourceLocator(portal="agatha", record="rec-4", canvas_id="canvas-1"),
        fetcher=lambda url: noisy,
    )
    assert soft["duplicate"] is True
    assert soft["suspected_block_placeholder"] is True
    assert any(w["code"] == "suspected_block_placeholder" for w in soft["warnings"])


# ---------------------------------------------------------------------------
# Block 5: IIIF Presentation 3.0 and Image API 2.1
# ---------------------------------------------------------------------------


def test_iiif_presentation3_annotation_page_body_service_list() -> None:
    manifest = {
        "items": [
            {
                "id": "https://example.test/canvas/1",
                "type": "Canvas",
                "items": [
                    {
                        "id": "https://example.test/page/1",
                        "type": "AnnotationPage",
                        "items": [
                            {
                                "id": "https://example.test/annotation/1",
                                "type": "Annotation",
                                "body": {
                                    "id": "https://example.test/images/1.jpg",
                                    "type": "Image",
                                    "service": [
                                        {
                                            "id": "https://example.test/iiif/img1",
                                            "type": "ImageService3",
                                            "profile": "level1",
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }
    locator = resolve_manifest(manifest, 0)
    assert locator.final_url == "https://example.test/iiif/img1/full/max/0/default.jpg"
    assert locator.final_url != "https://example.test/page/1"


def test_iiif_image_api_2_service_uses_full_full() -> None:
    manifest = {
        "items": [
            {
                "id": "https://example.test/canvas/1",
                "type": "Canvas",
                "items": [
                    {
                        "id": "https://example.test/page/1",
                        "type": "AnnotationPage",
                        "items": [
                            {
                                "type": "Annotation",
                                "body": {
                                    "type": "Image",
                                    "service": {
                                        "@id": "https://example.test/iiif/img2",
                                        "@type": "ImageService2",
                                        "profile": "http://iiif.io/api/image/2/level2.json",
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }
    locator = resolve_manifest(manifest, 0)
    assert locator.final_url == "https://example.test/iiif/img2/full/full/0/default.jpg"


def test_iiif_never_returns_annotation_page_id_and_keeps_v2_resource() -> None:
    # An AnnotationPage without paintable content yields no image URL.
    manifest = {
        "items": [
            {
                "id": "https://example.test/canvas/1",
                "type": "Canvas",
                "items": [{"id": "https://example.test/page/1", "type": "AnnotationPage", "items": []}],
            }
        ]
    }
    locator = resolve_manifest(manifest, 0)
    assert locator.final_url == "https://example.test/canvas/1"
    # Presentation 2.x images[].resource keeps working.
    v2 = {
        "items": [
            {
                "@id": "https://example.test/canvas/9",
                "images": [
                    {
                        "@type": "oa:Annotation",
                        "resource": {
                            "@id": "https://example.test/images/9.jpg",
                            "@type": "dctypes:Image",
                            "service": {
                                "@id": "https://example.test/iiif/img9",
                                "@type": "ImageService2",
                                "profile": "http://iiif.io/api/image/2/level1.json",
                            },
                        },
                    }
                ],
            }
        ]
    }
    locator = resolve_manifest(v2, 0)
    assert locator.final_url == "https://example.test/iiif/img9/full/full/0/default.jpg"
    direct = {
        "items": [
            {
                "@id": "https://example.test/canvas/10",
                "images": [{"resource": {"@id": "https://example.test/images/10.jpg", "@type": "dctypes:Image"}}],
            }
        ]
    }
    assert resolve_manifest(direct, 0).final_url == "https://example.test/images/10.jpg"


# ---------------------------------------------------------------------------
# Block 6: possibly_living, dates, phase2, secret scanning
# ---------------------------------------------------------------------------


def test_possibly_living_death_markers_and_metadata_dates() -> None:
    from stemma.gedcom_model import parse_gedcom, possibly_living

    document = parse_gedcom(
        _gedcom(
            "0 @I1@ INDI\n1 NAME Ancestor /Old/\n1 BIRT\n2 DATE 1 JAN 1750\n1 CHAN\n2 DATE 2 JAN 2025\n",
            "0 @I2@ INDI\n1 NAME After /Death/\n1 BIRT\n2 DATE 1 JAN 1960\n1 DEAT\n2 DATE AFT 1990\n",
            "0 @I3@ INDI\n1 NAME Future /Death/\n1 BIRT\n2 DATE 1 JAN 1960\n1 DEAT\n2 DATE 1 JAN 2099\n",
            "0 @I4@ INDI\n1 NAME Bare /Death/\n1 BIRT\n2 DATE 1 JAN 1960\n1 DEAT\n",
            "0 @I5@ INDI\n1 NAME Confirmed /Dead/\n1 BIRT\n2 DATE 1 JAN 1960\n1 DEAT Y\n",
            "0 @I6@ INDI\n1 NAME Buried /Long/\n1 BIRT\n2 DATE 1 JAN 1800\n1 BURI\n2 DATE 1 JAN 1870\n",
            "0 @I7@ INDI\n1 NAME Negative /Death/\n1 BIRT\n2 DATE 1 JAN 1960\n1 DEAT N\n",
        )
    )
    flagged = {issue.xref for issue in possibly_living(document, today=date(2025, 1, 1))}
    # CHAN/DATE metadata never counts; AFT/future/bare/N death markers stay living.
    assert flagged == {"@I2@", "@I3@", "@I4@", "@I7@"}


def test_inverted_ranges_are_unparsed_and_flagged() -> None:
    from stemma.dates import parse_gedcom_date
    from stemma.gedcom_model import parse_gedcom

    for raw in ("BET 1850 AND 1840", "FROM 1860 TO 1850"):
        parsed = parse_gedcom_date(raw)
        assert parsed.precision == "unknown" and parsed.qualifier == "unparsed"
    document = parse_gedcom(_gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE BET 1850 AND 1840\n"))
    assert "invalid_date" in {issue.code for issue in document.issues}
    # Ordered ranges still parse.
    assert parse_gedcom_date("BET 1850 AND 1860").precision == "between"
    assert parse_gedcom_date("FROM 1850 TO 1860").precision == "period"


def test_ambiguous_numeric_date_warning() -> None:
    from stemma.dates import parse_gedcom_date
    from stemma.gedcom_model import parse_gedcom

    parsed = parse_gedcom_date("04/05/1841")
    assert parsed.ambiguous is True
    assert parsed.start == (1841, 5, 4)  # day-first FR/BE/NL convention kept
    assert parse_gedcom_date("25/12/1841").ambiguous is False
    assert parse_gedcom_date("1 JAN 1900").ambiguous is False
    document = parse_gedcom(_gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 04/05/1841\n"))
    warnings = [issue for issue in document.issues if issue.code == "ambiguous_numeric_date"]
    assert len(warnings) == 1 and warnings[0].severity == "warning"


def test_phase2_toctou_destination_changes_are_refused(config) -> None:
    from stemma.phase2 import Phase2Error, apply_phase2, plan_phase2

    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(config.gedcom_path.read_text(encoding="utf-8"), encoding="utf-8")
    manifest = plan_phase2(config)
    entry = manifest["files"][0]
    assert entry["destination_existed"] is True and entry["destination_sha256"]
    # Content changed between plan and apply.
    config.gedcom_path.write_text(config.gedcom_path.read_text(encoding="utf-8") + "0 @I9@ INDI\n", encoding="utf-8")
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest)
    # Existence changed between plan and apply.
    config.gedcom_path.unlink()
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest)
    # The verify+apply section runs under the state lock.
    assert (config.state_path / "phase2.lock").exists()


def test_phase2_tombstone_violation_in_staged_index_is_refused(config) -> None:
    from stemma.phase2 import Phase2Error, apply_phase2

    source = config.sources_path / "a.png"
    source.write_bytes(b"synthetic source")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    tombstones = config.state_path / "src_tombstones.jsonl"
    tombstones.write_text(
        json.dumps({"event": "baseline", "id": "SRC-001", "path": "a.png", "sha256": digest}) + "\n",
        encoding="utf-8",
    )
    staged_index = config.staging_path / "sources" / "INDEX.yaml"
    staged_index.parent.mkdir(parents=True, exist_ok=True)
    staged_index.write_text(
        yaml.safe_dump([{"id": "SRC-001", "path": "a.png", "sha256": "0" * 64}]),
        encoding="utf-8",
    )
    manifest = {
        "version": 1,
        "files": [
            {
                "source": str(staged_index.resolve()),
                "destination": "sources/INDEX.yaml",
                "sha256": hashlib.sha256(staged_index.read_bytes()).hexdigest(),
                "allowed": True,
            }
        ],
    }
    with pytest.raises(Phase2Error):
        apply_phase2(config, manifest)


def test_expanded_url_secret_detection_without_false_positives() -> None:
    from stemma.gedcom_model import parse_gedcom

    secret_urls = [
        "https://example.test/x?api_key=abc",
        "https://example.test/x?apikey=abc",
        "https://example.test/x?access_token=abc",
        "https://example.test/x?sig=abc",
        "https://example.test/x?signature=abc",
        "https://example.test/x?secret=abc",
        "https://example.test/x?password=abc",
        "https://example.test/x?passwd=abc",
        "https://example.test/x?session=abc",
        "https://example.test/x?jsessionid=abc",
        "https://example.test/x?token%3Dabc",
        'https://example.test/x?data={"token": "abc"}',
        "https://example.test/x?data={'api_key': 'abc'}",
        "https://user:pass@example.test/secure",
    ]
    clean_urls = [
        "https://example.test/author=john",
        "https://example.test/monkey=1",
        "https://example.test/design=1",
        "https://example.test/plain",
    ]
    lines = "".join(f"1 URL {url}\n" for url in secret_urls + clean_urls)
    document = parse_gedcom(_gedcom("0 @S1@ SOUR\n1 TITL Synthetic\n" + lines))
    secret_issues = [issue for issue in document.issues if issue.code == "secret_in_url"]
    assert len(secret_issues) == len(secret_urls)


def test_home_path_detection_covers_posix_macos_windows(config) -> None:
    from stemma.phase2 import audit_staged

    (config.root / "data" / "mac.log").write_text("saved to /Users/synthetic/secret\n", encoding="utf-8")
    (config.root / "data" / "win.log").write_text("saved to C:\\Users\\synthetic\\secret\n", encoding="utf-8")
    (config.root / "data" / "posix.log").write_text("saved to /home/synthetic/secret\n", encoding="utf-8")
    report = audit_staged(config, ["data/mac.log", "data/win.log", "data/posix.log"])
    flagged = {error["path"] for error in report["errors"] if error["code"] == "absolute_home_path"}
    assert flagged == {"data/mac.log", "data/win.log", "data/posix.log"}
