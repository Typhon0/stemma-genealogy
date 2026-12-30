"""Tests for the v4.2.1 commit-2 portal helpers.

All fixtures are 100% synthetic (example.test portals, injected openers,
fetchers, and a fake CDP client).  CI runs ``uv sync --extra dev`` only (no
``mcp``/``vision`` extras), so every test that encodes or validates PNG/JPEG
images guards itself with ``pytest.importorskip("PIL.Image")``.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from stemma.connectors import ad02, ad60, agatha
from stemma.connectors.iiif import HTTPResult
from stemma.hitl import HitlPauseError, get_active_pauses, record_pause
from stemma.phase2 import apply_phase2, plan_phase2
from stemma.source_integrity import SourceLocator
from stemma.state_io import read_jsonl

CLEAN_PAGE_HTML = "<html><body><p>ordinary public page</p></body></html>"
ANUBIS_PAGE_HTML = "<html><head><title>Making sure you're not a bot</title></head><body>anubis</body></html>"

STALE_GEDCOM = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
2 SOUR @S1@
3 QUAY 3
1 NOTE Birth date is ABT 1900 according to an old note
0 @S1@ SOUR
1 TITL Synthetic source
0 TRLR
"""


def _png_bytes(width: int = 240, height: int = 160) -> bytes:
    """Build a synthetic non-blank PNG; callers must importorskip PIL first."""

    from PIL import Image

    image = Image.new("RGB", (width, height), "white")
    for x in range(20, max(width - 20, 21), 20):
        for y in range(20, max(height - 20, 21), 20):
            image.putpixel((x, y), (0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeCDPClient:
    """Synthetic CDP client: scripted page HTML and image response."""

    def __init__(self, page_html: str, image_response: HTTPResult) -> None:
        self.page_html = page_html
        self.image_response = image_response
        self.eval_calls: list[str] = []
        self.fetch_calls: list[str] = []

    def eval(self, expression: str, target_id: str | None = None, url_match: str | None = None) -> str:
        self.eval_calls.append(expression)
        return self.page_html

    def fetch_binary_response(
        self,
        url: str,
        *,
        target_id: str | None = None,
        url_match: str | None = None,
    ) -> HTTPResult:
        self.fetch_calls.append(url)
        return self.image_response


# ---------------------------------------------------------------------------
# agatha: default Referer header and caller overrides
# ---------------------------------------------------------------------------


def _capture_opener(captured: dict[str, str]):
    def opener(url, headers=None, timeout=None):
        captured.update(headers or {})
        return HTTPResult(200, {}, b'{"items": []}', url)

    return opener


def test_agatha_fetch_public_iiif_sends_default_referer(config) -> None:
    captured: dict[str, str] = {}
    # Mock the opener, NOT a fetcher: _portal.download_source() calls an
    # injected fetcher as fetcher(url) with exactly 1 argument, so headers
    # are only observable on the opener path.
    result = agatha.fetch_public_iiif(
        "https://example.test/iiif",
        config=config,
        opener=_capture_opener(captured),
    )
    assert result.status == 200
    assert captured.get("Referer") == "https://agatha.arch.be/"


def test_agatha_connector_sends_default_referer(config) -> None:
    captured: dict[str, str] = {}
    connector = agatha.AgathaConnector(config)
    connector.fetch_public_iiif("https://example.test/iiif", opener=_capture_opener(captured))
    assert captured.get("Referer") == "https://agatha.arch.be/"


def test_agatha_caller_headers_override_default_referer(config) -> None:
    for caller_headers in ({"Referer": "https://override.test/"}, {"referer": "https://override.test/"}):
        captured: dict[str, str] = {}
        agatha.fetch_public_iiif(
            "https://example.test/iiif",
            config=config,
            opener=_capture_opener(captured),
            headers=caller_headers,
        )
        referer_keys = [key for key in captured if key.lower() == "referer"]
        assert len(referer_keys) == 1, captured
        assert captured[referer_keys[0]] == "https://override.test/"


def test_merge_headers_case_insensitive_dedup() -> None:
    assert agatha._merge_headers(None) == {"Referer": "https://agatha.arch.be/"}
    lowered = agatha._merge_headers({"referer": "https://custom.test/"})
    assert lowered == {"referer": "https://custom.test/"}
    assert "Referer" not in lowered
    mixed = agatha._merge_headers({"Referer": "https://custom.test/", "X-Extra": "1"})
    assert mixed == {"Referer": "https://custom.test/", "X-Extra": "1"}


def test_agatha_download_source_fetcher_keeps_one_arg_signature(config, image_file: Path) -> None:
    data = image_file.read_bytes()
    seen: list[str] = []

    def fetcher(url):  # exactly one positional argument, historical contract
        seen.append(url)
        return data

    result = agatha.download_source(
        "https://example.test/image.png",
        "agatha_one_arg.png",
        config=config,
        fetcher=fetcher,
        headers={"X-Ignored-By-Fetcher": "1"},
    )
    assert result["duplicate"] is False
    assert seen == ["https://example.test/image.png"]


# ---------------------------------------------------------------------------
# agatha: clean public protocol helpers (stdlib-only, zero bypass)
# ---------------------------------------------------------------------------


def test_build_cs_form_params_omits_none_and_includes_keys() -> None:
    assert agatha.build_cs_form_params() == {}
    params = agatha.build_cs_form_params(action="search", bookpart_id=42, name="Jean", skipped=None)
    assert params == {"CS_FORM": "search", "BOOKPART_ID": "42", "name": "Jean"}
    assert "skipped" not in params
    assert agatha.build_cs_form_params(bookpart_id="bp-7") == {"BOOKPART_ID": "bp-7"}
    assert agatha.build_cs_form_params(action="") == {}


def test_build_ajax_url_validates_scheme_and_merges_params() -> None:
    with pytest.raises(ValueError):
        agatha.build_ajax_url("ftp://example.test/ajax")
    with pytest.raises(ValueError):
        agatha.build_ajax_url("example.test/ajax")
    with pytest.raises(ValueError):
        agatha.build_ajax_url("")
    url = agatha.build_ajax_url(
        "https://example.test/ajax?existing=1&keep=2",
        params={"existing": "override", "new": "3", "skipped": None},
    )
    parts = urlsplit(url)
    assert parts.scheme == "https" and parts.netloc == "example.test" and parts.path == "/ajax"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert dict(pairs) == {"existing": "override", "keep": "2", "new": "3"}
    # Never duplicate keys blindly.
    assert len(pairs) == len({key for key, _ in pairs})


def test_parse_bookpart_options_html_with_entities() -> None:
    html = (
        '<select><option value="101">Births &amp; Marriages</option>'
        '<option value="102">Deaths &lt;1900&gt;</option></select>'
    )
    assert agatha.parse_bookpart_options(html) == [
        {"bookpart_id": "101", "label": "Births & Marriages"},
        {"bookpart_id": "102", "label": "Deaths <1900>"},
    ]


def test_parse_bookpart_options_json_list_dict_and_string() -> None:
    payload = [
        {"id": "101", "label": "Births"},
        {"bookpart_id": "102", "text": "Deaths"},
        {"value": "103", "name": "Marriages"},
    ]
    assert agatha.parse_bookpart_options(payload) == [
        {"bookpart_id": "101", "label": "Births"},
        {"bookpart_id": "102", "label": "Deaths"},
        {"bookpart_id": "103", "label": "Marriages"},
    ]
    assert agatha.parse_bookpart_options({"options": [{"id": "1", "label": "One"}]}) == [
        {"bookpart_id": "1", "label": "One"}
    ]
    assert agatha.parse_bookpart_options({"id": "9", "label": "Nine"}) == [{"bookpart_id": "9", "label": "Nine"}]
    assert agatha.parse_bookpart_options('[{"id": "5", "label": "Five"}]') == [{"bookpart_id": "5", "label": "Five"}]


def test_parse_bookpart_options_deduplicates_and_skips_blanks() -> None:
    html = (
        '<option value="1">One</option>'
        '<option value="1">One duplicate</option>'
        '<option value="">Blank value</option>'
        '<option value="2">Two</option>'
    )
    assert agatha.parse_bookpart_options(html) == [
        {"bookpart_id": "1", "label": "One"},
        {"bookpart_id": "2", "label": "Two"},
    ]
    payload = [
        {"id": "1", "label": "One"},
        {"id": "", "label": "Blank"},
        {"id": "1", "label": "Duplicate"},
        {"id": "2"},
        {"label": "No id at all"},
    ]
    assert agatha.parse_bookpart_options(payload) == [
        {"bookpart_id": "1", "label": "One"},
        {"bookpart_id": "2", "label": "2"},
    ]
    assert agatha.parse_bookpart_options("") == []
    assert agatha.parse_bookpart_options("not json at all") == []


# ---------------------------------------------------------------------------
# ad60: génere image URL helpers
# ---------------------------------------------------------------------------


def test_build_genere_image_url_validates_scheme_and_dimensions() -> None:
    with pytest.raises(ValueError):
        ad60.build_genere_image_url("ftp://example.test/img", l=100, h=100)
    with pytest.raises(ValueError):
        ad60.build_genere_image_url("https://example.test/img", l=0, h=100)
    with pytest.raises(ValueError):
        ad60.build_genere_image_url("https://example.test/img", l=100, h=-1)
    with pytest.raises(ValueError):
        ad60.build_genere_image_url("https://example.test/img", l=100, h=100, ol=0)
    with pytest.raises(ValueError):
        ad60.build_genere_image_url("https://example.test/img", l=100, h=100, oh="abc")


def test_build_genere_image_url_preserves_unrelated_query_params() -> None:
    url = ad60.build_genere_image_url(
        "https://example.test/img?existing=keep&l=1",
        l=800,
        h=600,
        ol=1600,
        oh=1200,
        extra="x",
    )
    parts = urlsplit(url)
    assert parts.scheme == "https" and parts.path == "/img"
    assert dict(parse_qsl(parts.query)) == {
        "existing": "keep",
        "l": "800",
        "h": "600",
        "ol": "1600",
        "oh": "1200",
        "extra": "x",
    }
    without_native = ad60.build_genere_image_url("https://example.test/img", l=800, h=600)
    assert dict(parse_qsl(urlsplit(without_native).query)) == {"l": "800", "h": "600"}


def test_parse_genere_image_params_positive_values_and_native_size() -> None:
    params = ad60.parse_genere_image_params("https://example.test/img?l=800&h=600&ol=1600&oh=1200")
    assert params["l"] == 800
    assert params["h"] == 600
    assert params["ol"] == 1600
    assert params["oh"] == 1200
    assert params["native_size"] == (1600, 1200)


def test_parse_genere_image_params_ignores_missing_and_invalid() -> None:
    params = ad60.parse_genere_image_params("https://example.test/img?l=800&h=abc&ol=-5&oh=0")
    assert params["l"] == 800
    assert "h" not in params
    assert "ol" not in params
    assert "oh" not in params
    assert params["native_size"] is None
    assert ad60.parse_genere_image_params("https://example.test/img?l=800&h=600")["native_size"] is None
    assert ad60.parse_genere_image_params("https://example.test/img?l=1&h=1&ol=100")["native_size"] is None
    assert ad60.parse_genere_image_params("https://example.test/img?l=1&h=1&oh=100")["native_size"] is None


def test_ad60_download_source_auto_derives_native_size_and_flags_downgrade(config) -> None:
    pytest.importorskip("PIL.Image")
    data = _png_bytes(400, 300)
    result = ad60.download_source(
        "https://example.test/img?l=400&h=300&ol=1600&oh=1200",
        "ad60_auto.png",
        config=config,
        fetcher=lambda url: data,
    )
    assert result["duplicate"] is False
    check = result["native_ratio_check"]
    assert check["checked"] is True
    assert check["native_size"] == [1600, 1200]
    assert check["actual_size"] == [400, 300]
    assert check["downgraded"] is True
    assert any(warning["code"] == "resolution_downgrade" for warning in result["warnings"])


def test_ad60_download_source_explicit_native_size_overrides_url(config) -> None:
    pytest.importorskip("PIL.Image")
    data = _png_bytes(400, 300)
    result = ad60.download_source(
        "https://example.test/img?l=400&h=300&ol=1600&oh=1200",
        "ad60_explicit.png",
        config=config,
        fetcher=lambda url: data,
        native_size=(400, 300),
    )
    check = result["native_ratio_check"]
    assert check["native_size"] == [400, 300]
    assert check["downgraded"] is False
    assert "warnings" not in result


def test_ad60_download_source_without_native_params_skips_ratio_check(config) -> None:
    pytest.importorskip("PIL.Image")
    data = _png_bytes(400, 300)
    result = ad60.download_source(
        "https://example.test/img?l=400&h=300",
        "ad60_plain.png",
        config=config,
        fetcher=lambda url: data,
    )
    assert result["duplicate"] is False
    assert "native_ratio_check" not in result


def test_ad60_connector_download_auto_derives_native_size(config) -> None:
    pytest.importorskip("PIL.Image")
    data = _png_bytes(400, 300)
    connector = ad60.AD60Connector(config, fetcher=lambda url: data)
    result = connector.download("https://example.test/img?l=400&h=300&ol=1600&oh=1200", "ad60_connector.png")
    assert result["native_ratio_check"]["native_size"] == [1600, 1200]
    assert result["native_ratio_check"]["downgraded"] is True


# ---------------------------------------------------------------------------
# ad02: fetch_via_cdp (passive HITL, zero bypass)
# ---------------------------------------------------------------------------


def test_fetch_via_cdp_raises_on_preexisting_pause_without_any_cdp_call(config) -> None:
    record_pause("ad02", "record-1", "https://example.test/tab", "anubis", "Human needed", config=config)
    client = FakeCDPClient(CLEAN_PAGE_HTML, HTTPResult(200, {}, b"", "https://example.test/img.png"))
    locator = SourceLocator(portal="ad02", record="record-1")
    with pytest.raises(HitlPauseError):
        ad02.fetch_via_cdp(client, "https://example.test/img.png", "x.png", locator=locator, config=config)
    assert client.eval_calls == []
    assert client.fetch_calls == []


def test_fetch_via_cdp_preexisting_pause_without_locator_also_blocks(config) -> None:
    record_pause("ad02", None, "https://example.test/tab", "recaptcha", "Human needed", config=config)
    client = FakeCDPClient(CLEAN_PAGE_HTML, HTTPResult(200, {}, b"", "https://example.test/img.png"))
    with pytest.raises(HitlPauseError):
        ad02.fetch_via_cdp(client, "https://example.test/img.png", "x.png", config=config)
    assert client.eval_calls == []
    assert client.fetch_calls == []


def test_fetch_via_cdp_raises_on_anubis_in_initial_page_html(config) -> None:
    client = FakeCDPClient(ANUBIS_PAGE_HTML, HTTPResult(200, {}, b"", "https://example.test/img.png"))
    with pytest.raises(HitlPauseError):
        ad02.fetch_via_cdp(client, "https://example.test/img.png", "x.png", config=config)
    assert len(client.eval_calls) == 1
    assert client.fetch_calls == []
    assert get_active_pauses("ad02", config=config)


def test_fetch_via_cdp_image_403_still_pauses_and_writes_nothing(config) -> None:
    client = FakeCDPClient(
        CLEAN_PAGE_HTML,
        HTTPResult(403, {"Content-Type": "text/html"}, b"<html>Access denied</html>", "https://example.test/img.png"),
    )
    with pytest.raises(HitlPauseError):
        ad02.fetch_via_cdp(client, "https://example.test/img.png", "blocked.png", config=config)
    assert client.fetch_calls == ["https://example.test/img.png"]
    assert list(config.staging_path.iterdir()) == []
    assert get_active_pauses("ad02", config=config)


def test_fetch_via_cdp_html_anubis_image_response_still_pauses_and_writes_nothing(config) -> None:
    client = FakeCDPClient(
        CLEAN_PAGE_HTML,
        HTTPResult(200, {"Content-Type": "text/html"}, ANUBIS_PAGE_HTML.encode(), "https://example.test/img.png"),
    )
    with pytest.raises(HitlPauseError):
        ad02.fetch_via_cdp(client, "https://example.test/img.png", "anubis.png", config=config)
    assert client.fetch_calls == ["https://example.test/img.png"]
    assert list(config.staging_path.iterdir()) == []


def test_fetch_via_cdp_clean_png_validates_writes_noclobber_and_records_ledger(config) -> None:
    pytest.importorskip("PIL.Image")
    data = _png_bytes()
    client = FakeCDPClient(
        CLEAN_PAGE_HTML,
        HTTPResult(200, {"Content-Type": "image/png"}, data, "https://example.test/img.png"),
    )
    result = ad02.fetch_via_cdp(client, "https://example.test/img.png", "clean.png", config=config)
    assert result["duplicate"] is False
    written = Path(result["written_path"])
    assert written.is_file()
    assert written.read_bytes() == data
    assert written.resolve().is_relative_to(config.staging_path.resolve())
    ledger = read_jsonl(config.state_path / "download_ledger.jsonl")
    assert any(record.get("path") == str(written) and record.get("portal") == "ad02" for record in ledger)
    # Byte-identical refetch under a new name dedups instead of writing.
    second = ad02.fetch_via_cdp(client, "https://example.test/img.png", "second.png", config=config)
    assert second["duplicate"] is True
    assert not (config.staging_path / "second.png").exists()
    # No-clobber: different bytes to the same destination are refused.
    other = FakeCDPClient(
        CLEAN_PAGE_HTML,
        HTTPResult(200, {"Content-Type": "image/png"}, _png_bytes(100, 80), "https://example.test/img2.png"),
    )
    with pytest.raises(FileExistsError):
        ad02.fetch_via_cdp(other, "https://example.test/img2.png", "clean.png", config=config)
    assert written.read_bytes() == data


# ---------------------------------------------------------------------------
# phase2: lint_stale warnings are reported, strictly non-blocking
# ---------------------------------------------------------------------------


def test_apply_phase2_reports_lint_stale_warnings_on_dry_run_and_apply(config, monkeypatch) -> None:
    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(STALE_GEDCOM, encoding="utf-8", newline="\n")
    original = config.gedcom_path.read_bytes()
    manifest = plan_phase2(config)

    dry = apply_phase2(config, manifest)
    assert dry["dry_run"] is True and dry["valid"] is True
    json.dumps(dry)  # strict: no default=str, so a non-JSON value (e.g. a GedcomLine) fails here
    for warning in dry["warnings"]:
        if warning["code"] == "stale_uncertainty_note":
            assert isinstance(warning["line"], int)
    dry_codes = [warning["code"] for warning in dry["warnings"]]
    assert dry_codes == ["stale_uncertainty_note"]
    warning = dry["warnings"][0]
    assert warning["severity"] == "warning"
    assert warning["xref"] == "@I1@"
    assert warning["path"].endswith("data/tree.ged")
    assert config.gedcom_path.read_bytes() == original

    monkeypatch.setenv("STEMMA_PHASE", "2")
    applied = apply_phase2(config, manifest, dry_run=False)
    assert applied["dry_run"] is False and applied["valid"] is True
    json.dumps(applied)  # strict: no default=str
    for warning in applied["warnings"]:
        if isinstance(warning, dict) and warning["code"] == "stale_uncertainty_note":
            assert isinstance(warning["line"], int)
    assert applied["applied"] == [str(config.gedcom_path)]
    # Lint-stale dict warnings are unchanged; the committed GEDCOM write may
    # add plain-string living-refresh warnings (e.g. living_registry_missing).
    assert [warning["code"] for warning in applied["warnings"] if isinstance(warning, dict)] == dry_codes
    assert config.gedcom_path.read_text(encoding="utf-8") == STALE_GEDCOM


def test_apply_phase2_without_stale_notes_reports_no_warnings(config) -> None:
    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(config.gedcom_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    manifest = plan_phase2(config)
    dry = apply_phase2(config, manifest)
    assert dry["valid"] is True
    assert dry["warnings"] == []


# ---------------------------------------------------------------------------
# pytest live marker: opt-in only, deselected by default
# ---------------------------------------------------------------------------


def test_live_marker_is_registered_and_excluded_by_default(pytestconfig) -> None:
    addopts = pytestconfig.getini("addopts")
    addopts_str = " ".join(addopts) if isinstance(addopts, list) else str(addopts)
    assert "not live" in addopts_str
    markers = pytestconfig.getini("markers")
    assert any("live" in str(marker) for marker in markers)


@pytest.mark.live
def test_live_opt_in_smoke() -> None:
    """Opt-in live smoke test; deselected by the default ``-m 'not live'``.

    Run explicitly with ``.venv/bin/python -m pytest -m live``.  This
    placeholder performs no network access; real live tests opt in with the
    same marker.
    """

    assert True
