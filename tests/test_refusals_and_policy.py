"""Tests for C1: refusals taxonomy, portal policy, sanitizer, positive control.

All fixtures are 100% synthetic (Jean Dupont, Marie Martin, Commune-Test,
example.test).  Real archive hostnames appear only where the curated policy
data itself is under test.  Everything runs offline.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml

from stemma.archive_policy import POLICY_STATUSES, classify_host
from stemma.config import StemmaConfig
from stemma.connectors._portal import assert_host_allowed, detect_hitl, download_source
from stemma.connectors._sanitize import inspect_text, sanitize_text, sanitize_value
from stemma.connectors.iiif import HTTPResult, _label, resolve_manifest
from stemma.connectors.matchid import MatchidClient
from stemma.connectors.refusals import REFUSAL_KINDS, classify_refusal
from stemma.hitl import HitlPauseError, get_active_pauses, record_pause
from stemma.registry import (
    POSITIVE_STATUSES,
    REFUSAL_STATUSES,
    RegistryError,
    add_registry_entry,
    validate_registry_entry,
)
from stemma.search_links import build_search_links
from stemma.state_io import append_jsonl, read_jsonl

BIDI = chr(0x202E)  # RIGHT-TO-LEFT OVERRIDE
ZWNJ = chr(0x200C)
ZWJ = chr(0x200D)
SOFT_HYPHEN = chr(0x00AD)
TAG_CHAR = chr(0xE0020)
HTML_HEADERS = {"Content-Type": "text/html"}
JSON_HEADERS = {"Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# classify_refusal: status taxonomy
# ---------------------------------------------------------------------------


def test_refusal_kinds_constant() -> None:
    assert REFUSAL_KINDS == ("captcha", "login", "too-many", "blocked", "error", "paywall")


@pytest.mark.parametrize("status", [404, 410])
def test_missing_address_is_never_a_refusal(status: int) -> None:
    assert classify_refusal(status=status) is None
    # Even a challenge-looking body does not turn 404/410 into a refusal.
    assert classify_refusal(status=status, body="<title>captcha</title>", headers=HTML_HEADERS) is None


@pytest.mark.parametrize(
    "status,expected",
    [
        (429, "too-many"),
        (401, "login"),
        (402, "paywall"),
        (403, "blocked"),
        (407, "blocked"),
        (451, "blocked"),
        (408, "error"),
        (500, "error"),
        (503, "error"),
    ],
)
def test_status_fallback_taxonomy(status: int, expected: str) -> None:
    assert classify_refusal(status=status) == expected


def test_no_status_no_body_is_not_a_refusal() -> None:
    assert classify_refusal() is None
    assert classify_refusal(status=200) is None
    assert classify_refusal(status=301) is None


# ---------------------------------------------------------------------------
# classify_refusal: body scanning scope
# ---------------------------------------------------------------------------


def test_cloudflare_challenge_beats_bare_403() -> None:
    body = "<html><body>cf-challenge running</body></html>"
    assert classify_refusal(status=403, body=body, headers=HTML_HEADERS) == "captcha"


def test_cf_mitigated_header_on_html() -> None:
    headers = {"Content-Type": "text/html", "cf-mitigated": "challenge"}
    assert classify_refusal(status=403, body="<html></html>", headers=headers) == "captcha"


def test_cf_mitigated_header_missing_content_type_interactive_status() -> None:
    assert classify_refusal(status=429, body="", headers={"cf-mitigated": "challenge"}) == "captcha"


def test_cf_mitigated_ignored_on_missing_content_type_ok_status() -> None:
    # Without a Content-Type, the header is only honored on interactive statuses.
    assert classify_refusal(status=200, body="", headers={"cf-mitigated": "challenge"}) is None


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "image/png", "application/pdf", "application/octet-stream"],
)
def test_explicit_non_html_content_type_never_scans_body(content_type: str) -> None:
    body = '{"password": "x", "note": "access denied captcha just a moment"}'
    headers = {"Content-Type": content_type}
    # Only the HTTP status applies; the body text is never inspected.
    assert classify_refusal(status=403, body=body, headers=headers) == "blocked"
    assert classify_refusal(status=200, body=body, headers=headers) is None
    assert classify_refusal(status=429, body=body, headers=headers) == "too-many"


def test_json_with_password_and_access_denied_is_not_scanned() -> None:
    body = json.dumps({"error": "password required", "detail": "access denied"})
    assert classify_refusal(status=200, body=body, headers=JSON_HEADERS) is None


def test_long_html_page_with_login_link_is_not_a_refusal() -> None:
    paragraph = "<p>Ordinary public content with a <a href='/login'>login</a> link and password policy notes.</p>"
    body = f"<html><head><title>Public archive</title></head><body>{paragraph * 100}</body></html>"
    assert len(body) > 60_000 or len(body) > 1500
    assert classify_refusal(status=200, body=body, headers=HTML_HEADERS) is None


@pytest.mark.parametrize(
    "body,expected",
    [
        ("<html><head><title>Access denied</title></head><body></body></html>", "blocked"),
        ("<html><head><title>Accès refusé</title></head><body></body></html>", "blocked"),
        ("<html><head><title>Captcha</title></head><body></body></html>", "captcha"),
        ("<html><body><p>access denied</p></body></html>", "blocked"),
        ("<html><body><p>mot de passe requis</p></body></html>", "login"),
        ("<html><body><p>too many requests</p></body></html>", "too-many"),
        ("<html><body><p>abonnement requis</p></body></html>", "paywall"),
        ("<html><body><p>service unavailable</p></body></html>", "error"),
    ],
)
def test_short_html_or_title_keywords_are_detected(body: str, expected: str) -> None:
    assert classify_refusal(status=200, body=body, headers=HTML_HEADERS) == expected


def test_generic_keywords_do_not_match_inside_long_body_text() -> None:
    # The keyword is present in a long page but neither in <title> nor in
    # short visible text: no generic match, and status 200 gives no fallback.
    body = (
        "<html><head><title>Public archive</title></head><body>"
        + ("<p>filler text</p>" * 200)
        + "<p>captcha</p></body></html>"
    )
    assert classify_refusal(status=200, body=body, headers=HTML_HEADERS) is None


def test_strong_signatures_match_anywhere_in_long_html() -> None:
    body = "<html><body>" + ("<p>filler</p>" * 300) + "<script>var px-captcha = true;</script></body></html>"
    assert classify_refusal(status=200, body=body, headers=HTML_HEADERS) == "captcha"


@pytest.mark.parametrize(
    "signature",
    [
        "_cf_chl_opt",
        "captcha-delivery.com",
        "anubis_challenge",
        "incapsula incident id",
        "Error code: 1020",
        "The requested URL was rejected",
    ],
)
def test_strong_signature_gallery(signature: str) -> None:
    body = f"<html><body><p>{signature}</p></body></html>"
    kind = classify_refusal(status=403, body=body, headers=HTML_HEADERS)
    assert kind in {"captcha", "blocked"}


def test_page_specific_match_beats_status_fallback() -> None:
    # HTTP 403 would fall back to "blocked", but the page is a login wall.
    body = "<html><head><title>Sign in to continue</title></head><body></body></html>"
    assert classify_refusal(status=403, body=body, headers=HTML_HEADERS) == "login"


def test_body_bytes_are_decoded_and_capped() -> None:
    body = b"<html><head><title>Acc\xc3\xa8s refus\xc3\xa9</title></head></html>" + b"x" * 100_000
    assert classify_refusal(status=200, body=body, headers=HTML_HEADERS) == "blocked"


# ---------------------------------------------------------------------------
# _sanitize.py
# ---------------------------------------------------------------------------


def test_sanitize_text_strips_invisible_cf_but_keeps_zwj_zwnj() -> None:
    result = sanitize_text(f"Jean{ZWNJ}Dupont{SOFT_HYPHEN}{ZWJ}")
    assert result["text"] == f"Jean{ZWNJ}Dupont{ZWJ}"
    assert result["stripped_count"] == 1
    assert result["flags"] == ["invisible_cf"]


def test_sanitize_text_strips_unicode_tags() -> None:
    result = sanitize_text(f"a{TAG_CHAR}b{chr(0xE007E)}c")
    assert result["text"] == "abc"
    assert result["stripped_count"] == 2
    assert result["flags"] == ["unicode_tags"]


@pytest.mark.parametrize("codepoint", [0x202A, 0x202E, 0x2066, 0x2069])
def test_sanitize_text_strips_bidi_controls(codepoint: int) -> None:
    result = sanitize_text(f"a{chr(codepoint)}b")
    assert result["text"] == "ab"
    assert result["flags"] == ["bidi_override"]


def test_sanitize_text_preserves_french_diacritics_and_punctuation() -> None:
    text = "Émile Zola, née à Liège; ça va? 100% — l'été\n2e ligne: (test) [ok]"
    result = sanitize_text(text)
    assert result["text"] == text
    assert result["stripped_count"] == 0
    assert result["flags"] == []


def test_inspect_text_flags_dangerous_entities_and_percent_encodings() -> None:
    result = inspect_text("evil &#x202E; and %E2%80%AE and &#8238;")
    assert result["safe"] is False
    kinds = {finding["kind"] for finding in result["findings"]}
    assert kinds == {"html_entity", "percent_encoding"}
    assert len(result["findings"]) == 3
    assert "bidi_override" in result["flags"]


def test_inspect_text_never_flags_normal_encodings() -> None:
    result = inspect_text("safe &amp; &lt; &quot; &#233; &#xE9; %20 %C3%A9 %2C100%25")
    assert result["safe"] is True
    assert result["findings"] == []
    assert result["flags"] == []


def test_inspect_text_flags_encoded_control_chars() -> None:
    result = inspect_text("null %00 byte")
    assert result["safe"] is False
    assert result["findings"][0]["flag"] == "control_char"
    # Literal tab/newline are legitimate and never flagged.
    assert inspect_text("tab\there\nnewline")["safe"] is True


def test_inspect_text_flags_literal_bidi_and_cleans_it() -> None:
    result = inspect_text(f"a{BIDI}b")
    assert result["safe"] is False
    assert result["text"] == "ab"
    assert result["flags"] == ["bidi_override"]


def test_sanitize_value_leaves_non_text_scalars_untouched() -> None:
    payload = {
        "name": f"Jean{BIDI}Dupont",
        "blob": b"\x00\xff" + BIDI.encode("utf-8"),
        "count": 3,
        "ratio": 2.5,
        "flag": True,
        "nothing": None,
        "nested": [{"place": f"Commune-Test{chr(0x2066)}"}, 1],
    }
    cleaned, stripped, flags = sanitize_value(payload)
    assert cleaned["name"] == "JeanDupont"
    assert cleaned["blob"] == payload["blob"]  # bytes are never touched
    assert cleaned["count"] == 3 and cleaned["ratio"] == 2.5
    assert cleaned["flag"] is True and cleaned["nothing"] is None
    assert cleaned["nested"][0]["place"] == "Commune-Test"
    assert cleaned["nested"][1] == 1
    assert stripped == 2
    assert flags == ["bidi_override"]
    # Original payload is not mutated.
    assert payload["name"] == f"Jean{BIDI}Dupont"


def test_sanitize_value_preserves_tuples() -> None:
    cleaned, _, _ = sanitize_value((f"a{BIDI}", 1))
    assert cleaned == ("a", 1)
    assert isinstance(cleaned, tuple)


# ---------------------------------------------------------------------------
# archive_policy.py
# ---------------------------------------------------------------------------


def test_policy_statuses_constant() -> None:
    assert POLICY_STATUSES == ("allow", "human_only", "locked", "unknown")


def test_longest_host_match_api_beats_parent() -> None:
    api = classify_host("https://api.openarchieven.nl/1.1/persons/search")
    assert api["policy_status"] == "allow" and api["known"] is True
    site = classify_host("https://www.openarchieven.nl/search")
    assert site["policy_status"] == "human_only"
    bare = classify_host("openarch.nl")
    assert bare["policy_status"] == "human_only"
    api_bare = classify_host("api.openarch.nl")
    assert api_bare["policy_status"] == "allow"


def test_longest_host_match_wikitree() -> None:
    assert classify_host("https://api.wikitree.com/x")["policy_status"] == "allow"
    assert classify_host("https://www.wikitree.com/x")["policy_status"] == "human_only"


def test_locked_and_allow_hosts() -> None:
    assert classify_host("https://www.familysearch.org/search")["policy_status"] == "locked"
    for url in (
        "https://agatha.arch.be/iiif",
        "https://archives.paris.fr/x",
        "https://deces.matchid.io/deces/api/v1/search",
        "https://recherche-archives.insee.fr/x",
        "https://www.wikidata.org/w/api.php",
        "https://api.europeana.eu/x",
    ):
        assert classify_host(url)["policy_status"] == "allow", url


def test_unknown_host_always_unknown() -> None:
    result = classify_host("https://example.test/x")
    assert result["known"] is False
    assert result["policy_status"] == "unknown"
    assert result["override"] is False
    assert result["recent_refusals"] == []


def test_host_normalization() -> None:
    assert classify_host("HTTPS://API.OpenArchieven.NL:443/x")["policy_status"] == "allow"
    assert classify_host("api.openarchieven.nl.")["policy_status"] == "allow"
    assert classify_host("api.openarchieven.nl:8080/path")["policy_status"] == "allow"
    assert classify_host("")["policy_status"] == "unknown"


def test_policy_overrides_string_and_dict_forms(config: StemmaConfig) -> None:
    config.connectors["policy_overrides"] = {
        "agatha.arch.be": "human_only",
        "example.test": {"policy_status": "locked", "why": "Synthetic test lock"},
    }
    agatha = classify_host("https://agatha.arch.be/iiif", config=config)
    assert agatha["policy_status"] == "human_only"
    assert agatha["override"] is True
    locked = classify_host("https://example.test/x", config=config)
    assert locked["policy_status"] == "locked"
    assert locked["known"] is True  # an override classifies an uncurated host
    assert locked["why"] == "Synthetic test lock"


def test_policy_overrides_beat_curated_and_portals(config: StemmaConfig) -> None:
    config.connectors["portals"] = {
        "openarchieven": {"hosts": ["openarchieven.nl"], "policy_status": "allow"},
    }
    config.connectors["policy_overrides"] = {"openarchieven.nl": "locked"}
    # policy_overrides (priority 2) beats portals-derived overrides (priority 1).
    assert classify_host("https://openarchieven.nl/x", config=config)["policy_status"] == "locked"


def test_portals_override_with_hosts_list(config: StemmaConfig) -> None:
    config.connectors["portals"] = {
        "openarchieven": {"hosts": ["openarchieven.nl"], "policy_status": "allow"},
    }
    result = classify_host("https://www.openarchieven.nl/x", config=config)
    assert result["policy_status"] == "allow"
    assert result["override"] is True


def test_portals_override_with_hostname_key(config: StemmaConfig) -> None:
    config.connectors["portals"] = {
        "api.openarchieven.nl": {"policy": "human_only"},
    }
    result = classify_host("https://api.openarchieven.nl/x", config=config)
    assert result["policy_status"] == "human_only"
    assert result["override"] is True


def test_invalid_override_status_raises(config: StemmaConfig) -> None:
    config.connectors["policy_overrides"] = {"example.test": "sometimes"}
    with pytest.raises(ValueError):
        classify_host("https://example.test/x", config=config)


def test_recent_refusals_surface_without_mutating_policy(config: StemmaConfig) -> None:
    record_pause(
        "openarchieven",
        "record-1",
        "https://api.openarchieven.nl/search",
        "http_429",
        "Synthetic rate limit",
        config=config,
        refusal_kind="too-many",
    )
    record_pause(
        "openarchieven",
        "record-2",
        "https://api.openarchieven.nl/search",
        "http_503",
        "Synthetic outage",
        config=config,
        refusal_kind="error",
    )
    result = classify_host("https://api.openarchieven.nl/x", config=config)
    assert result["policy_status"] == "allow"  # NEVER mutated by recent refusals
    reasons = {item["reason"] for item in result["recent_refusals"]}
    assert reasons == {"http_429", "http_503"}
    assert all(item["status"] == "active" for item in result["recent_refusals"])
    kinds = {item["refusal_kind"] for item in result["recent_refusals"]}
    assert kinds == {"too-many", "error"}


def test_recent_refusals_skip_resolved_and_unrelated(config: StemmaConfig) -> None:
    from stemma.hitl import resolve_pause

    pause = record_pause(
        "openarchieven",
        None,
        "https://api.openarchieven.nl/search",
        "http_429",
        "Synthetic rate limit",
        config=config,
    )
    resolve_pause(pause["pause_id"], "Continue manually", "synthetic note", config=config)
    record_pause("other", None, "https://example.test/tab", "recaptcha", "Unrelated", config=config)
    result = classify_host("https://api.openarchieven.nl/x", config=config)
    # The resolved pause was created within the 24h window, so it still
    # surfaces as informative history; the unrelated example.test pause does not.
    assert [item["reason"] for item in result["recent_refusals"]] == ["http_429"]
    assert result["recent_refusals"][0]["status"] == "resolved"
    assert result["policy_status"] == "allow"


def test_recent_refusals_empty_without_state() -> None:
    result = classify_host("https://api.openarchieven.nl/x")
    assert result["recent_refusals"] == []


# ---------------------------------------------------------------------------
# _portal.py: assert_host_allowed and detect_hitl refusal_kind
# ---------------------------------------------------------------------------


def test_assert_host_allowed_raises_on_human_only(config: StemmaConfig) -> None:
    with pytest.raises(HitlPauseError) as excinfo:
        assert_host_allowed("https://www.geneanet.org/recherche/", portal="agatha", config=config)
    assert excinfo.value.pause["reason"] == "policy_human_only"
    assert "human_only" in excinfo.value.pause["message"]
    assert "agatha" in excinfo.value.pause["message"]
    assert "refusal_kind" not in excinfo.value.pause
    pauses = get_active_pauses("agatha", config=config)
    assert len(pauses) == 1


def test_assert_host_allowed_raises_on_locked(config: StemmaConfig) -> None:
    with pytest.raises(HitlPauseError) as excinfo:
        assert_host_allowed("https://www.familysearch.org/search/", portal="ad02", config=config)
    assert excinfo.value.pause["reason"] == "policy_human_only"
    assert "locked" in excinfo.value.pause["message"]


def test_assert_host_allowed_reuses_existing_pause(config: StemmaConfig) -> None:
    with pytest.raises(HitlPauseError) as first:
        assert_host_allowed("https://www.geneanet.org/x", portal="agatha", config=config)
    with pytest.raises(HitlPauseError) as second:
        assert_host_allowed("https://www.geneanet.org/y", portal="agatha", config=config)
    assert first.value.pause_id == second.value.pause_id
    assert len(get_active_pauses("agatha", config=config)) == 1


def test_assert_host_allowed_unknown_warns_but_allows(config: StemmaConfig) -> None:
    result = assert_host_allowed("https://example.test/x", portal="agatha", config=config)
    assert result["warning"] == "policy_unknown"
    assert result["policy_status"] == "unknown"
    assert get_active_pauses("agatha", config=config) == []


def test_assert_host_allowed_allow_is_clean(config: StemmaConfig) -> None:
    result = assert_host_allowed("https://agatha.arch.be/iiif/x", portal="agatha", config=config)
    assert result["policy_status"] == "allow"
    assert "warning" not in result


def test_download_source_blocks_human_only_host_before_fetch(config: StemmaConfig) -> None:
    calls: list[str] = []

    def fetcher(url: str) -> bytes:
        calls.append(url)
        return b"synthetic"

    with pytest.raises(HitlPauseError):
        download_source(
            "https://www.geneanet.org/image.png",
            "blocked.png",
            portal="agatha",
            config=config,
            fetcher=fetcher,
        )
    assert calls == []  # no network call was attempted
    assert list(config.staging_path.iterdir()) == []


def test_download_source_allows_unknown_host_with_warning(config: StemmaConfig) -> None:
    result = download_source(
        "https://example.test/image.png",
        "allowed.png",
        portal="agatha",
        config=config,
        fetcher=lambda url: b"%PDF-1.4\nsynthetic",
    )
    assert result["duplicate"] is False


def test_detect_hitl_attaches_refusal_kind(config: StemmaConfig) -> None:
    with pytest.raises(HitlPauseError) as excinfo:
        detect_hitl(
            {"html": "<html><head><title>Just a moment...</title></head></html>"},
            portal="agatha",
            config=config,
            headers=HTML_HEADERS,
            status=403,
        )
    pause = excinfo.value.pause
    assert pause["reason"] == "cloudflare"  # existing reason values preserved
    assert pause["refusal_kind"] == "captcha"


def test_detect_hitl_keeps_returning_false_out_of_scope(config: StemmaConfig) -> None:
    # JSON/binary Content-Types on interactive statuses never pause (existing contract).
    assert (
        detect_hitl(
            {"html": b'{"x": "altcha just a moment"}'},
            portal="agatha",
            config=config,
            headers=JSON_HEADERS,
            status=403,
        )
        is False
    )
    assert get_active_pauses("agatha", config=config) == []


def test_download_source_interactive_status_records_refusal_kind(config: StemmaConfig) -> None:
    with pytest.raises(HitlPauseError) as excinfo:
        download_source(
            "https://example.test/x.png",
            "x.png",
            portal="agatha",
            config=config,
            fetcher=lambda url: HTTPResult(429, {}, b"denied", url),
        )
    assert excinfo.value.pause["reason"] == "http_429"
    assert excinfo.value.pause["refusal_kind"] == "too-many"


def test_record_pause_persists_optional_fields_only_when_provided(config: StemmaConfig) -> None:
    links = build_search_links("Dupont", given="Jean", sites=["geneanet"])
    pause = record_pause(
        "agatha",
        "record-1",
        "https://example.test/tab",
        "recaptcha",
        "Human needed",
        config=config,
        refusal_kind="captcha",
        suggested_links=links,
    )
    assert pause["refusal_kind"] == "captcha"
    assert pause["suggested_links"] == links
    history = read_jsonl(config.state_path / "hitl_pauses.jsonl")
    assert history[0]["refusal_kind"] == "captcha"
    assert history[0]["suggested_links"][0]["site"] == "geneanet"
    # Backwards compatibility: without the kwargs the record shape is unchanged.
    plain = record_pause("agatha", "record-2", None, "anubis", "Human needed", config=config)
    assert "refusal_kind" not in plain
    assert "suggested_links" not in plain


def test_build_search_result_sanitizes_item_text() -> None:
    from stemma.connectors._portal import build_search_result

    result = build_search_result(
        [{"id": "x", "name": f"Jean{BIDI}Dupont", "blob": b"\x00\xff"}],
        portal="agatha",
        query="Jean Dupont",
        search_capability="indexed",
    )
    assert result["count"] == 1
    assert result["results"][0]["name"] == "JeanDupont"
    assert result["results"][0]["blob"] == b"\x00\xff"  # bytes never touched
    assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# registry.py: refusals and positive control
# ---------------------------------------------------------------------------


def test_status_constants() -> None:
    assert POSITIVE_STATUSES == {"found", "positive", "ok", "positive_control"}
    assert REFUSAL_STATUSES >= set(REFUSAL_KINDS)
    assert {"unavailable", "indisponible", "refused"} <= REFUSAL_STATUSES


def test_legacy_behavior_without_positive_control(config: StemmaConfig) -> None:
    # require_positive_control defaults to False: legacy claims still pass.
    accepted = add_registry_entry(
        {"id": "R-legacy", "verified_empty": True, "search_capability": "indexed", "screened_by": "full index review"},
        config=config,
    )
    assert accepted["id"] == "R-legacy"


def test_verified_empty_with_refusal_kind_is_refused(config: StemmaConfig) -> None:
    with pytest.raises(RegistryError):
        add_registry_entry(
            {"id": "R-refused", "verified_empty": True, "refusal_kind": "captcha"},
            config=config,
        )


@pytest.mark.parametrize("status", ["unavailable", "refused", "captcha", "too-many"])
def test_verified_empty_with_refusal_status_is_refused(config: StemmaConfig, status: str) -> None:
    with pytest.raises(RegistryError):
        add_registry_entry({"id": f"R-{status}", "verified_empty": True, "status": status}, config=config)


def test_verified_empty_with_refusal_result_is_refused(config: StemmaConfig) -> None:
    with pytest.raises(RegistryError):
        add_registry_entry({"id": "R-result", "verified_empty": True, "result": "indisponible"}, config=config)


def test_honest_unavailable_entry_without_verified_empty_is_allowed(config: StemmaConfig) -> None:
    accepted = add_registry_entry({"id": "R-unavailable", "status": "unavailable", "portal": "agatha"}, config=config)
    assert accepted["status"] == "unavailable"


def test_require_positive_control_rejects_missing_control(config: StemmaConfig) -> None:
    with pytest.raises(RegistryError, match="positive_control"):
        validate_registry_entry(
            {"id": "R-1", "verified_empty": True, "portal": "agatha"},
            require_positive_control=True,
        )


@pytest.mark.parametrize("missing", ["query", "matched", "evidence_ref"])
def test_require_positive_control_rejects_empty_fields(config: StemmaConfig, missing: str) -> None:
    control = {"query": "Jean Dupont", "matched": "act 1900", "evidence_ref": "PC-1"}
    control[missing] = ""
    with pytest.raises(RegistryError):
        validate_registry_entry(
            {"id": "R-1", "verified_empty": True, "portal": "agatha", "positive_control": control},
            require_positive_control=True,
        )


def test_require_positive_control_rejects_fake_evidence_ref(config: StemmaConfig) -> None:
    with pytest.raises(RegistryError, match="not verifiable"):
        validate_registry_entry(
            {
                "id": "R-1",
                "verified_empty": True,
                "portal": "agatha",
                "positive_control": {"query": "q", "matched": "m", "evidence_ref": "PC-does-not-exist"},
            },
            require_positive_control=True,
            existing_entries=[],
        )


def test_bootstrap_positive_control_entry_is_allowed(config: StemmaConfig) -> None:
    config.registry["require_positive_control"] = True
    bootstrap = add_registry_entry(
        {
            "id": "PC-1",
            "portal": "agatha",
            "collection": "registers",
            "status": "positive_control",
            "reference": "Synthetic act reference",
            "query": "Jean Dupont 1900",
            "matched": "birth act 1900 Commune-Test",
        },
        config=config,
    )
    assert bootstrap["status"] == "positive_control"


def test_positive_control_resolves_against_bootstrap_entry(config: StemmaConfig) -> None:
    config.registry["require_positive_control"] = True
    add_registry_entry(
        {
            "id": "PC-1",
            "portal": "agatha",
            "collection": "registers",
            "status": "positive_control",
            "reference": "Synthetic act reference",
            "query": "Jean Dupont 1900",
            "matched": "birth act 1900",
        },
        config=config,
    )
    accepted = add_registry_entry(
        {
            "id": "R-empty",
            "portal": "agatha",
            "collection": "registers",
            "verified_empty": True,
            "search_capability": "indexed",
            "positive_control": {"query": "Jean Dupont 1900", "matched": "birth act 1900", "evidence_ref": "PC-1"},
        },
        config=config,
    )
    assert accepted["id"] == "R-empty"


def test_positive_control_rejects_wrong_portal_or_collection(config: StemmaConfig) -> None:
    config.registry["require_positive_control"] = True
    add_registry_entry(
        {
            "id": "PC-1",
            "portal": "agatha",
            "collection": "registers",
            "status": "positive_control",
            "query": "q",
            "matched": "m",
        },
        config=config,
    )
    base = {
        "verified_empty": True,
        "search_capability": "indexed",
        "positive_control": {"query": "q", "matched": "m", "evidence_ref": "PC-1"},
    }
    with pytest.raises(RegistryError):
        add_registry_entry({**base, "id": "R-other-portal", "portal": "ad02", "collection": "registers"}, config=config)
    with pytest.raises(RegistryError):
        add_registry_entry(
            {**base, "id": "R-other-collection", "portal": "agatha", "collection": "other"}, config=config
        )


def test_positive_control_rejects_non_positive_status_reference(config: StemmaConfig) -> None:
    add_registry_entry({"id": "PC-neg", "portal": "agatha", "status": "purged"}, config=config)
    with pytest.raises(RegistryError):
        validate_registry_entry(
            {
                "id": "R-1",
                "verified_empty": True,
                "portal": "agatha",
                "positive_control": {"query": "q", "matched": "m", "evidence_ref": "PC-neg"},
            },
            require_positive_control=True,
            existing_entries=[{"id": "PC-neg", "portal": "agatha", "status": "purged"}],
        )


def test_positive_control_accepts_ledger_sha256_same_portal(config: StemmaConfig) -> None:
    digest = hashlib.sha256(b"synthetic image bytes").hexdigest()
    append_jsonl(
        config.state_path / "download_ledger.jsonl",
        {
            "event": "download",
            "portal": "agatha",
            "url": "https://example.test/img.png",
            "sha256": digest,
            "locator": {"portal": "agatha", "record": "record-1", "collection": "registers"},
        },
    )
    config.registry["require_positive_control"] = True
    accepted = add_registry_entry(
        {
            "id": "R-sha",
            "portal": "agatha",
            "collection": "registers",
            "verified_empty": True,
            "search_capability": "indexed",
            "positive_control": {"query": "q", "matched": "m", "evidence_ref": digest},
        },
        config=config,
    )
    assert accepted["id"] == "R-sha"


def test_positive_control_rejects_recycled_sha256_from_other_portal(config: StemmaConfig) -> None:
    digest = hashlib.sha256(b"synthetic image bytes").hexdigest()
    append_jsonl(
        config.state_path / "download_ledger.jsonl",
        {"event": "download", "portal": "ad02", "url": "https://example.test/img.png", "sha256": digest},
    )
    with pytest.raises(RegistryError):
        validate_registry_entry(
            {
                "id": "R-sha",
                "portal": "agatha",
                "verified_empty": True,
                "positive_control": {"query": "q", "matched": "m", "evidence_ref": digest},
            },
            require_positive_control=True,
            state_dir=config.state_path,
        )


def test_positive_control_rejects_recycled_sha256_from_other_collection(config: StemmaConfig) -> None:
    digest = hashlib.sha256(b"synthetic image bytes").hexdigest()
    append_jsonl(
        config.state_path / "download_ledger.jsonl",
        {
            "event": "download",
            "portal": "agatha",
            "sha256": digest,
            "locator": {"portal": "agatha", "collection": "other-collection"},
        },
    )
    with pytest.raises(RegistryError):
        validate_registry_entry(
            {
                "id": "R-sha",
                "portal": "agatha",
                "collection": "registers",
                "verified_empty": True,
                "positive_control": {"query": "q", "matched": "m", "evidence_ref": digest},
            },
            require_positive_control=True,
            state_dir=config.state_path,
        )


def test_positive_control_accepts_index_yaml_sha256(config: StemmaConfig) -> None:
    digest = hashlib.sha256(b"synthetic source").hexdigest()
    config.index_path.write_text(
        yaml.safe_dump([{"id": "SRC-1", "path": "source.png", "sha256": digest, "portal": "agatha"}]),
        encoding="utf-8",
    )
    validate_registry_entry(
        {
            "id": "R-index",
            "portal": "agatha",
            "verified_empty": True,
            "positive_control": {"query": "q", "matched": "m", "evidence_ref": digest},
        },
        require_positive_control=True,
        state_dir=config.state_path,
        index_path=config.index_path,
    )


def test_positive_control_rejects_uppercase_or_short_hex(config: StemmaConfig) -> None:
    digest = hashlib.sha256(b"synthetic").hexdigest()
    for bad_ref in (digest.upper(), digest[:32], "not-a-ref"):
        with pytest.raises(RegistryError):
            validate_registry_entry(
                {
                    "id": "R-bad",
                    "portal": "agatha",
                    "verified_empty": True,
                    "positive_control": {"query": "q", "matched": "m", "evidence_ref": bad_ref},
                },
                require_positive_control=True,
                existing_entries=[],
            )


def test_add_registry_entry_kwarg_overrides_config(config: StemmaConfig) -> None:
    config.registry["require_positive_control"] = True
    # Explicit kwarg False bypasses the config for this call.
    accepted = add_registry_entry(
        {"id": "R-override", "verified_empty": True, "search_capability": "indexed"},
        config=config,
        require_positive_control=False,
    )
    assert accepted["id"] == "R-override"
    # And the config value applies when the kwarg is omitted.
    with pytest.raises(RegistryError):
        add_registry_entry({"id": "R-config", "verified_empty": True, "search_capability": "indexed"}, config=config)


def test_config_loads_registry_section(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "stemma.yaml").write_text(
        yaml.safe_dump(
            {
                "registry": {"require_positive_control": True},
                "connectors": {"policy_overrides": {"example.test": "allow"}},
            }
        ),
        encoding="utf-8",
    )
    config = StemmaConfig.load(root)
    assert config.registry == {"require_positive_control": True}
    assert config.connectors["policy_overrides"] == {"example.test": "allow"}
    # Defaults when the section is absent.
    default_config = StemmaConfig(root=tmp_path / "other")
    assert default_config.registry == {"require_positive_control": False}
    assert default_config.connectors["policy_overrides"] == {}


# ---------------------------------------------------------------------------
# search_links.py
# ---------------------------------------------------------------------------


def test_search_links_percent_encoding() -> None:
    links = build_search_links("Dupont æ", given="Jean Luc", place="Commune-Test")
    by_site = {link["site"]: link for link in links}
    url = by_site["familysearch"]["url"]
    assert " " not in url
    query = dict(parse_qsl(urlsplit(url).query))
    assert query["q.surname"] == "Dupont æ"
    assert query["q.givenName"] == "Jean Luc"
    assert query["q.birthLikePlace"] == "Commune-Test"
    assert "%C3%A6" in url.upper()


def test_search_links_in_link_lists_only_encoded_fields() -> None:
    links = build_search_links("Dupont", given="Jean", year_from=1900)
    by_site = {link["site"]: link for link in links}
    # familysearch encodes every provided field, and only those.
    assert set(by_site["familysearch"]["in_link"]) == {"surname", "given", "year_from"}
    query = dict(parse_qsl(urlsplit(by_site["familysearch"]["url"]).query))
    assert "q.birthLikeDate.to" not in query
    assert "q.birthLikePlace" not in query
    # geneanet only encodes nom/prenom.
    assert set(by_site["geneanet"]["in_link"]) == {"surname", "given"}
    geneanet_query = dict(parse_qsl(urlsplit(by_site["geneanet"]["url"]).query))
    assert set(geneanet_query) == {"nom", "prenom"}
    # manual sites encode nothing.
    assert by_site["filae"]["in_link"] == []
    assert "?" not in by_site["filae"]["url"]
    # No in_link entry may be empty, and text-param sites encode the query text.
    for link in links:
        assert all(field for field in link["in_link"]), link
        if link["site"] == "delpher":
            encoded = dict(parse_qsl(urlsplit(link["url"]).query))
            assert set(link["in_link"]) == {"surname", "given", "year_from"}
            assert "Dupont" in encoded["query"]


def test_search_links_site_filtering() -> None:
    links = build_search_links("Dupont", sites=["geneanet", "delpher"])
    assert [link["site"] for link in links] == ["geneanet", "delpher"]
    remaining = build_search_links("Dupont", disabled_sites=["familysearch", "filae"])
    assert len(remaining) == 9
    assert all(link["site"] not in {"familysearch", "filae"} for link in remaining)
    with pytest.raises(ValueError):
        build_search_links("Dupont", sites=["unknown-site"])
    with pytest.raises(ValueError):
        build_search_links("Dupont", disabled_sites=["unknown-site"])


def test_search_links_require_surname() -> None:
    with pytest.raises(ValueError):
        build_search_links("   ")


def test_search_links_item_shape_and_policy() -> None:
    links = build_search_links("Dupont", given="Jean")
    assert len(links) == 11
    for link in links:
        assert set(link) == {
            "site",
            "name",
            "url",
            "query_text",
            "in_link",
            "manual_steps",
            "policy_status",
            "link_status",
        }
        assert link["url"].startswith("https://")
        assert link["link_status"] == "manual"
        assert link["policy_status"] in POLICY_STATUSES
        assert "Dupont" in link["query_text"]
    by_site = {link["site"]: link for link in links}
    assert by_site["familysearch"]["policy_status"] == "locked"
    assert by_site["geneanet"]["policy_status"] == "human_only"


# ---------------------------------------------------------------------------
# iiif.py / matchid.py: text metadata sanitization
# ---------------------------------------------------------------------------


def test_iiif_label_sanitizes_external_text() -> None:
    assert _label(f"Registre{BIDI} 1900") == "Registre 1900"
    assert _label({"en": [f"Actes{SOFT_HYPHEN} 1800"], "fr": ["Naissances"]}) == "Actes 1800 Naissances"
    # ZWJ/ZWNJ are legitimate and preserved.
    assert _label(f"a{ZWJ}b{ZWNJ}c") == f"a{ZWJ}b{ZWNJ}c"


def test_iiif_resolve_manifest_with_sanitized_labels() -> None:
    manifest = {
        "items": [
            {"id": "https://example.test/canvas/1", "label": {"en": [f"One{BIDI}"]}, "images": []},
            {"id": "https://example.test/canvas/2", "label": {"en": ["Two"]}, "images": []},
        ]
    }
    locator = resolve_manifest(manifest, "Two", portal="agatha", record="synthetic")
    assert locator.canvas_id.endswith("/2")
    # The sanitized label matches the plain selector exactly.
    locator_one = resolve_manifest(manifest, "One", portal="agatha", record="synthetic")
    assert locator_one.canvas_id.endswith("/1")


def test_matchid_search_sanitizes_text_fields(config: StemmaConfig) -> None:
    payload = [
        {
            "id": "synthetic-1",
            "nom": f"DUPONT{BIDI}",
            "prenom": "Jean",
            "lieu": f"Commune-Test{chr(0x2066)}",
        }
    ]

    def transport(url, headers=None, timeout=None):
        return HTTPResult(200, {}, json.dumps(payload).encode(), url)

    client = MatchidClient(config, base_url="https://example.test/search", transport=transport)
    result = client.search("Jean Dupont")
    assert result["count"] == 1
    person = result["results"][0]
    assert person["nom"] == "DUPONT"
    assert person["lieu"] == "Commune-Test"
    assert person["prenom"] == "Jean"
    # Schema keys are intact.
    assert set(result) == {
        "query",
        "page",
        "size",
        "max_pages",
        "pages_fetched",
        "pages",
        "results",
        "count",
        "living_persons_note",
    }
    assert result["pages"][0][0]["nom"] == "DUPONT"
