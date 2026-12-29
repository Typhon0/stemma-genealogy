"""Hardening regression tests for the v4.1 finalization pass.

All fixtures are 100% synthetic (Jean Dupont, Marie Martin, Commune-Test,
example.test portals). Covers the nine required groups: vision escalation and
navigation-only screens, zones_floues escalation, non-monotonic quotas, crop
padding/overview/sidecar, independence and dedup, manifest_query, dates and
GEDCOM audits, staged-content scanning, and tombstones plus lazy imports.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

from stemma.imaging import ImagingError, enhance_crop
from stemma.vision import VisionResponseError, validate_reading, vision_screen, vision_transcribe
from stemma.vision_budget import VisionBudget, compute_quota_delta, init_budget, record_quota_snapshot

# ---------------------------------------------------------------------------
# Group 1: vision escalation, navigation-only screens, phase2 promotion gate
# ---------------------------------------------------------------------------


def test_vision_screen_forbids_promotable_keys_and_marks_not_promotable(config, image_file: Path) -> None:
    for key in ("parents", "events", "dates"):
        with pytest.raises(VisionResponseError) as excinfo:
            validate_reading({"doc_type": "act", "zones_floues": [], "needs_escalation": False, key: []}, "screen")
        assert excinfo.value.code == "screen_navigation_only"
    # Transcribe readings are not affected by the screen-only rule.
    reading = validate_reading(
        {"text": "literal", "zones_floues": [], "needs_escalation": False, "dates": ["1900"]},
        "transcribe",
    )
    assert reading["text"] == "literal"
    # The entry point rejects promotable screen payloads and preserves the attempt.
    with pytest.raises(VisionResponseError) as excinfo:
        vision_screen(
            image_file,
            config=config,
            backend=lambda request: {
                "doc_type": "act",
                "zones_floues": [],
                "needs_escalation": False,
                "parents": [{"name": "Jean Dupont"}],
            },
        )
    assert excinfo.value.result["promotable"] is False
    result = vision_screen(
        image_file,
        config=config,
        backend=lambda request: {"doc_type": "act", "zones_floues": [], "needs_escalation": False},
    )
    assert result["promotable"] is False
    assert len(result["attempts"]) == 1


def test_transcribe_escalation_preserves_first_attempt(config, image_file: Path, tmp_path: Path, monkeypatch) -> None:
    crop = enhance_crop(image_file, (0, 0, 100, 100), tmp_path / "verified.png", config=config)
    init_budget(config, ceilings={"screen": 0, "transcribe": 1, "carbon": 1}, force=True)
    monkeypatch.setenv("STEMMA_VISION_ESCALATION_MODEL", "synthetic-escalation")
    calls = []

    def backend(request):
        calls.append(request)
        if request.get("escalation"):
            return {"text": "second reading", "zones_floues": [], "needs_escalation": False}
        return {"text": "first reading", "zones_floues": ["signature"], "needs_escalation": False}

    result = vision_transcribe(crop["output_path"], config=config, budget=VisionBudget(config), backend=backend)
    assert len(calls) == 2
    assert len(result["attempts"]) == 2
    assert result["attempts"][0]["reading"]["text"] == "first reading"
    assert result["attempts"][0]["reading"]["needs_escalation"] is True
    assert result["attempts"][1]["reading"]["text"] == "second reading"
    assert result["reading"]["text"] == "first reading"
    assert result["readings_diverged"] is True


def test_phase2_rejects_non_promotable_and_vision_screen_items(config) -> None:
    from stemma.phase2 import Phase2Error, apply_phase2

    non_promotable = {
        "version": 1,
        "files": [{"destination": "data/exports/out.json", "allowed": True, "promotable": False}],
    }
    with pytest.raises(Phase2Error):
        apply_phase2(config, non_promotable)
    screen_sourced = {
        "version": 1,
        "files": [{"destination": "data/exports/out.json", "allowed": True, "origin": "vision_screen"}],
    }
    with pytest.raises(Phase2Error):
        apply_phase2(config, screen_sourced)


# ---------------------------------------------------------------------------
# Group 2: zones_floues without [?] still forces escalation
# ---------------------------------------------------------------------------


def test_zones_floues_without_question_mark_forces_escalation() -> None:
    reading = validate_reading(
        {"text": "literal", "zones_floues": ["signature zone"], "needs_escalation": False},
        "transcribe",
    )
    assert reading["needs_escalation"] is True
    screen = validate_reading(
        {"doc_type": "act", "zones_floues": ["blurry margin"], "needs_escalation": False},
        "screen",
    )
    assert screen["needs_escalation"] is True
    clean = validate_reading({"text": "literal", "zones_floues": [], "needs_escalation": False}, "transcribe")
    assert clean["needs_escalation"] is False


# ---------------------------------------------------------------------------
# Group 3: non-monotonic quota snapshots never assert
# ---------------------------------------------------------------------------


def test_non_monotonic_quota_delta_and_snapshot_are_accepted(config) -> None:
    delta = compute_quota_delta(0.9, 1.2)
    assert delta["delta"] == pytest.approx(0.3)
    assert delta["non_monotonic"] is True
    decreasing = compute_quota_delta(1.0, 0.4)
    assert decreasing["delta"] == pytest.approx(-0.6)
    assert decreasing["non_monotonic"] is False
    # value > 1.0 and positive deltas never raise.
    snapshot = record_quota_snapshot(config, source="portal-example", value=1.2, estimated_local=True)
    assert snapshot["value"] == 1.2
    assert snapshot["estimated_local"] is True
    record_quota_snapshot(config, source="portal-example", value=2.5)
    ledger = config.state_path / "quota_snapshots.jsonl"
    assert ledger.is_file()
    recorded = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert recorded[0]["value"] == 1.2 and recorded[0]["estimated_local"] is True
    assert recorded[1]["value"] == 2.5 and recorded[1]["estimated_local"] is False


# ---------------------------------------------------------------------------
# Group 4: crop padding, overview_marked, and enriched sidecar
# ---------------------------------------------------------------------------


def test_enhance_crop_padding_overview_and_sidecar(config, image_file: Path, tmp_path: Path) -> None:
    output = tmp_path / "crop.png"
    result = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        output,
        config=config,
        pad_right=60,
        pad_bottom=60,
        overview_marked=True,
        source_locator={"portal": "example", "record": "rec-1"},
        truncated_by_crop=True,
        truncated_by_binding=True,
    )
    # The requested box is preserved; the effective rect includes padding.
    assert result["box"] == [10, 10, 100, 100]
    assert result["crop_rect"] == {"x": 10, "y": 10, "w": 150, "h": 150}
    assert result["source_size"] == {"width": 240, "height": 160}
    assert result["source_sha256"] == hashlib.sha256(image_file.read_bytes()).hexdigest()
    assert result["source_locator"] == {"portal": "example", "record": "rec-1"}
    assert result["truncated_by_crop"] is True
    assert result["truncated_by_binding"] is True
    assert result["living_neighbors_checked"] is False
    overview = Path(result["overview_marked"])
    assert overview.is_file()
    assert overview.name == "crop_overview.png"
    sidecar = json.loads(Path(result["sidecar_path"]).read_text(encoding="utf-8"))
    for key in (
        "crop_rect",
        "source_size",
        "source_sha256",
        "source_locator",
        "overview_marked",
        "truncated_by_crop",
        "truncated_by_binding",
        "living_neighbors_checked",
    ):
        assert key in sidecar, key
    assert sidecar["living_neighbors_checked"] is False
    assert sidecar["crop_rect"] == {"x": 10, "y": 10, "w": 150, "h": 150}


def test_enhance_crop_percentage_padding_and_clamping(config, image_file: Path, tmp_path: Path) -> None:
    fractional = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        tmp_path / "fractional.png",
        config=config,
        pad_right=0.5,
        pad_bottom=0.5,
        overview_marked=False,
    )
    # 0.5 * 240 = 120 -> right = min(100 + 120, 240) = 220; 0.5 * 160 = 80 -> bottom = 160.
    assert fractional["crop_rect"] == {"x": 10, "y": 10, "w": 210, "h": 150}
    assert fractional["overview_marked"] is None
    clamped = enhance_crop(
        image_file,
        (10, 10, 100, 100),
        tmp_path / "clamped.png",
        config=config,
        pad_right=10000,
        pad_bottom=10000,
        overview_marked=False,
    )
    assert clamped["crop_rect"] == {"x": 10, "y": 10, "w": 230, "h": 150}
    with pytest.raises(ImagingError):
        enhance_crop(image_file, (10, 10, 100, 100), tmp_path / "bad.png", config=config, pad_right=1.5)


def test_overview_marked_default_location_under_crops_root(config, image_file: Path) -> None:
    result = enhance_crop(image_file, (10, 10, 50, 50), slug="act-synthetic", config=config)
    overview = Path(result["overview_marked"])
    assert overview.is_file()
    assert overview.parent == Path(config.crops_path) / "act-synthetic"
    assert overview.name == "act-synthetic_overview.png"


# ---------------------------------------------------------------------------
# Group 5: independence groups, logical dedup, native ratio, search capability
# ---------------------------------------------------------------------------


def test_source_locator_independence_group_roundtrip() -> None:
    from stemma.source_integrity import SourceLocator

    locator = SourceLocator(portal="agatha", record="rec-1", independence_group="grp-a")
    assert locator.to_dict()["independence_group"] == "grp-a"
    restored = SourceLocator.from_dict(locator.to_dict())
    assert restored.independence_group == "grp-a"


def test_audit_independence_groups_counts_and_warns() -> None:
    from stemma.source_integrity import audit_independence_groups

    distinct = audit_independence_groups(
        [
            {"id": "a", "independence_group": "g1", "sha256": "aaa"},
            {"id": "b", "independence_group": "g2", "sha256": "bbb"},
            {"id": "c", "independence_group": "", "sha256": "ccc"},
        ]
    )
    assert distinct["distinct_independence_groups"] == 2
    assert distinct["independent"] is True
    assert distinct["warnings"] == []
    shared_group = audit_independence_groups(
        [
            {"id": "a", "independence_group": "g1", "sha256": "aaa"},
            {"id": "b", "independence_group": "g1", "sha256": "bbb"},
        ]
    )
    assert shared_group["independent"] is False
    assert any(warning["code"] == "shared_independence_group" for warning in shared_group["warnings"])
    shared_sha = audit_independence_groups([{"id": "a", "sha256": "same"}, {"id": "b", "sha256": "same"}])
    assert any(warning["code"] == "shared_sha256" for warning in shared_sha["warnings"])


def test_arbitration_accepts_independence_group_and_note(config) -> None:
    from stemma.arbitration import add_entry
    from stemma.state_io import read_jsonl

    opened = add_entry(
        "V01-C01",
        "birth_date",
        "Which birth date is literal?",
        [{"text": "1900"}],
        config=config,
        independence_group="grp-a",
        independence_note="mixed act",
    )
    assert opened["independence_group"] == "grp-a"
    assert opened["independence_note"] == "mixed act"
    history = read_jsonl(config.state_path / "arbitration.jsonl")
    assert history[0]["independence_group"] == "grp-a"


def test_logical_dedup_on_portal_record_canvas(config, image_file: Path) -> None:
    from stemma.connectors._portal import download_source
    from stemma.source_integrity import SourceLocator

    data = image_file.read_bytes()
    locator = SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-1")
    first = download_source(
        "https://example.test/a.png",
        "a.png",
        portal="agatha",
        config=config,
        locator=locator,
        fetcher=lambda url: data,
    )
    assert first["duplicate"] is False
    # Same logical key with different bytes is still a duplicate.
    second = download_source(
        "https://example.test/b.png",
        "b.png",
        portal="agatha",
        config=config,
        locator=locator,
        fetcher=lambda url: data + b"different",
    )
    assert second["duplicate"] is True
    assert second["duplicate_kind"] == "logical"
    assert not (config.staging_path / "b.png").exists()
    # A different canvas under the same record is not a duplicate.
    other_locator = SourceLocator(portal="agatha", record="rec-1", canvas_id="canvas-2")
    third = download_source(
        "https://example.test/c.png",
        "c.png",
        portal="agatha",
        config=config,
        locator=other_locator,
        fetcher=lambda url: data + b"other",
    )
    assert third["duplicate"] is False


def test_min_native_ratio_flags_silent_downgrade(config, image_file: Path) -> None:
    from stemma.connectors._portal import download_source
    from stemma.connectors.iiif import check_min_native_ratio

    ok = check_min_native_ratio((240, 160), (240, 160))
    assert ok["ok"] is True and ok["downgraded"] is False and ok["checked"] is True
    low = check_min_native_ratio((100, 60), (240, 160))
    assert low["ok"] is False and low["downgraded"] is True
    assert any(warning["code"] == "resolution_downgrade" for warning in low["warnings"])
    unknown = check_min_native_ratio((240, 160), None)
    assert unknown["checked"] is False and unknown["ok"] is True
    data = image_file.read_bytes()
    result = download_source(
        "https://example.test/d.png",
        "d.png",
        portal="agatha",
        config=config,
        fetcher=lambda url: data,
        native_size={"ol": 2400, "oh": 1600},
    )
    assert result["native_ratio_check"]["downgraded"] is True
    assert any(warning["code"] == "resolution_downgrade" for warning in result["warnings"])
    fine = download_source(
        "https://example.test/e.png",
        "e.png",
        portal="agatha",
        config=config,
        fetcher=lambda url: data + b"v2",
        native_size=(240, 160),
    )
    assert fine["native_ratio_check"]["downgraded"] is False


def test_search_capability_blocks_verified_empty(config) -> None:
    from stemma.connectors._portal import ConnectorError, build_search_result
    from stemma.registry import RegistryError, add_registry_entry

    result = build_search_result([{"id": "x"}], portal="agatha", search_capability="indexed")
    assert result["search_capability"] == "indexed"
    assert result["count"] == 1
    with pytest.raises(ConnectorError):
        build_search_result([], portal="agatha", search_capability="full")
    for capability in ("none", "ocr_partial"):
        with pytest.raises(RegistryError):
            add_registry_entry(
                {"id": f"R-{capability}", "verified_empty": True, "search_capability": capability},
                config=config,
            )
    accepted = add_registry_entry(
        {"id": "R-indexed", "verified_empty": True, "search_capability": "indexed", "screened_by": "full index review"},
        config=config,
    )
    assert accepted["id"] == "R-indexed"


def test_cdp_probe_timeout_defaults_under_one_second() -> None:
    from stemma.connectors import cdp

    assert inspect.signature(cdp._get_json).parameters["timeout"].default == 0.8
    assert inspect.signature(cdp.discover_cdp_url).parameters["timeout"].default == 0.8


# ---------------------------------------------------------------------------
# Group 6: manifest_query returns only a compact ranges table
# ---------------------------------------------------------------------------


def test_manifest_query_compact_ranges_table() -> None:
    from stemma.connectors.iiif import manifest_query

    manifest = {
        "items": [
            {"id": "https://example.test/canvas/1", "label": "One"},
            {"id": "https://example.test/canvas/2", "label": "Two"},
            {"id": "https://example.test/canvas/3", "label": "Three"},
        ],
        "structures": [
            {
                "id": "https://example.test/range/1",
                "type": "Range",
                "label": {"en": ["Registres 1750-1760"]},
                "items": [
                    {"id": "https://example.test/canvas/1", "type": "Canvas"},
                    {"id": "https://example.test/canvas/2", "type": "Canvas"},
                ],
            },
            {
                "id": "https://example.test/range/2",
                "type": "Range",
                "label": "Actes 1800",
                "items": [{"id": "https://example.test/canvas/3", "type": "Canvas"}],
            },
        ],
    }
    rows = manifest_query(manifest)
    assert len(rows) == 2
    expected_keys = {
        "bookpart_id",
        "type",
        "date_min",
        "date_max",
        "n_views",
        "idx_start",
        "idx_end",
        "canvas_first",
        "canvas_last",
    }
    first = rows[0]
    assert set(first) == expected_keys
    assert first["bookpart_id"] == "https://example.test/range/1"
    assert first["date_min"] == 1750 and first["date_max"] == 1760
    assert first["n_views"] == 2
    assert first["idx_start"] == 0 and first["idx_end"] == 1
    assert first["canvas_first"].endswith("/1") and first["canvas_last"].endswith("/2")
    assert rows[1]["date_min"] == 1800 and rows[1]["date_max"] == 1800
    assert rows[1]["n_views"] == 1
    # Never raw manifest JSON: no labels, no canvas objects, no nested items.
    assert "label" not in first and "items" not in first
    assert manifest_query({"items": [{"id": "https://example.test/canvas/1"}]}) == []


# ---------------------------------------------------------------------------
# Group 7: dates.py and gedcom_model.py audits
# ---------------------------------------------------------------------------


def test_detect_republican_date_never_matches_bare_an() -> None:
    from stemma.dates import detect_republican_date

    assert detect_republican_date("en 1793") is None
    assert detect_republican_date("l'an II") is None
    assert detect_republican_date("14 juillet 1789") is None
    assert detect_republican_date("") is None
    assert detect_republican_date("an 12 sans mois") is None
    # A month name without a convertible date yields a raw-match warning.
    incomplete = detect_republican_date("vendemiaire")
    assert incomplete is not None
    assert incomplete["convertible"] is False
    assert incomplete["warning"]["code"] == "republican_date_incomplete"


def test_detect_republican_date_converts_real_months() -> None:
    pytest.importorskip("convertdate")
    from stemma.dates import detect_republican_date

    hit = detect_republican_date("1 Vendémiaire an 1")
    assert hit is not None and hit["convertible"] is True
    assert hit["iso"] == "1792-09-22"
    assert hit["gedcom"] == "22 SEP 1792"
    assert hit["warning"]["code"] == "republican_date_detected"
    accent_free = detect_republican_date("10 messidor an 2")
    assert accent_free is not None and accent_free["month"] == "messidor"
    complementary = detect_republican_date("jour complémentaire 1 an 1")
    assert complementary is not None and complementary["convertible"] is True


def test_check_act_date_order_respects_bounds() -> None:
    from stemma.dates import check_act_date_order

    warning = check_act_date_order("1 JAN 1900", "15 DEC 1899")
    assert warning is not None and warning["code"] == "act_date_before_event"
    assert check_act_date_order("1 JAN 1900", "1 JAN 1900") is None
    assert check_act_date_order("1 JAN 1900", "2 JAN 1900") is None
    # An act range overlapping the event is not clearly before it.
    assert check_act_date_order("1 JAN 1905", "BET 1 JAN 1900 AND 31 DEC 1910") is None
    assert check_act_date_order("1 JAN 1905", "BET 1 JAN 1900 AND 31 DEC 1902") is not None
    assert check_act_date_order("not a date", "1 JAN 1900") is None


def test_conc_split_utf8_detected_from_raw_bytes_without_crashing(tmp_path: Path) -> None:
    from stemma.gedcom_model import parse_gedcom

    # "é" (b"\xc3\xa9") split across a CONC boundary: the NOTE line ends with
    # b"\xc3" and the CONC value starts with the continuation byte b"\xa9".
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        b"0 @I1@ INDI\n1 NAME Jean /Dupont/\n"
        b"1 NOTE caf\xc3\n2 CONC \xa9 synthetic\n"
        b"0 TRLR\n"
    )
    path = tmp_path / "split.ged"
    path.write_bytes(data)
    document = parse_gedcom(path)
    assert "conc_splits_utf8" in {issue.code for issue in document.issues}
    from_bytes = parse_gedcom(data)
    assert "conc_splits_utf8" in {issue.code for issue in from_bytes.issues}
    clean = parse_gedcom(b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 TRLR\n")
    assert "conc_splits_utf8" not in {issue.code for issue in clean.issues}


def test_secret_in_url_detection() -> None:
    from stemma.gedcom_model import parse_gedcom

    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 OBJE
2 FILE https://example.test/act.jpg?token=abc123
0 @S1@ SOUR
1 TITL Synthetic source
1 URL https://user:pass@example.test/secure
1 URL https://example.test/plain
0 TRLR
"""
    document = parse_gedcom(text)
    secret_issues = [issue for issue in document.issues if issue.code == "secret_in_url"]
    assert len(secret_issues) == 2
    assert all(issue.severity == "warning" for issue in secret_issues)


def test_possibly_living_uses_configurable_cutoff_default_110(config) -> None:
    from stemma.gedcom_model import parse_gedcom, possibly_living

    assert config.gedcom["living_cutoff_years"] == 110
    assert inspect.signature(possibly_living).parameters["living_cutoff_years"].default == 110
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 BIRT
2 DATE 1 JAN 1960
0 @I3@ INDI
1 NAME Paul /Durand/
1 SEX M
1 BIRT
2 DATE 1 JAN 1950
1 DEAT
2 DATE 1 JAN 2020
0 TRLR
"""
    document = parse_gedcom(text)
    issues = possibly_living(document, today=date(2025, 1, 1))
    flagged = {issue.xref for issue in issues}
    # Cutoff 1915: I1 (1900) is older, I2 (1960, no death) is flagged, I3 has a death date.
    assert flagged == {"@I2@"}
    assert all(issue.severity == "warning" for issue in issues)
    stricter = possibly_living(document, living_cutoff_years=50, today=date(2025, 1, 1))
    assert {issue.xref for issue in stricter} == set()


def test_chronology_warnings_respect_bounds() -> None:
    from stemma.gedcom_model import chronology_warnings, parse_gedcom

    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
1 BAPM
2 DATE 1 JAN 1890
1 DEAT
2 DATE 1 JAN 1980
1 BURI
2 DATE 1 JAN 1970
1 MARR
2 DATE 1 JAN 2001
0 TRLR
"""
    codes = {issue.code for issue in chronology_warnings(parse_gedcom(text))}
    assert "baptism_before_birth" in codes
    assert "burial_before_death" in codes
    assert "post_death_event" in codes
    # Approximate dates that cannot be ordered clearly are skipped.
    soft = parse_gedcom(
        """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE BET 1 JAN 1900 AND 31 DEC 1910
1 BAPM
2 DATE ABT 1905
0 TRLR
"""
    )
    assert chronology_warnings(soft) == []


def test_legacy_compliance_warnings() -> None:
    from stemma.gedcom_model import parse_gedcom

    long_value = "x" * 300
    text = f"""0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 _SRC direct
1 BIRT
2 DATE ABT 1900
2 _STAT single
2 PLAC Commune-Test
2 PLAC Commune-Test, Departement-Test, France
2 SOUR @S1@
3 QUAY 3
1 NOTE {long_value}
1 TITL Unbalanced (title
0 @I2@ INDI
1 NAME Marie /Martin/
1 SOUR @S1@
1 SOUR @S1@
0 @S1@ SOUR
1 TITL Synthetic source
0 TRLR
"""
    codes = {issue.code for issue in parse_gedcom(text).issues}
    assert "line_too_long" in codes
    assert "plac_format_heterogeneity" in codes
    assert "src_directly_on_indi" in codes
    assert "stat_under_birt" in codes
    assert "indi_missing_sex" in codes
    assert "titl_unbalanced_parentheses" in codes
    assert "duplicate_sour" in codes
    assert "quay3_on_approximate_date" in codes


def test_lint_stale_finds_stale_uncertainty_notes() -> None:
    from stemma.gedcom_model import lint_stale, parse_gedcom

    text = """0 HEAD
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
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 BIRT
2 DATE ABT 1905
1 NOTE Probably born in Commune-Test
0 @S1@ SOUR
1 TITL Synthetic source
0 TRLR
"""
    document = parse_gedcom(text)
    issues = lint_stale(document)
    # I1 has an exact QUAY 3 event and a stale ABT note; I2 has no exact event.
    assert [issue.xref for issue in issues] == ["@I1@"]
    assert issues[0].code == "stale_uncertainty_note"
    # Read-only: the document itself is never mutated.
    assert not any(issue.code == "stale_uncertainty_note" for issue in document.issues)
    # A QUAY 3 on an exact date is not an approximate-date contradiction.
    assert "quay3_on_approximate_date" not in {issue.code for issue in document.issues}


def test_stats_components_gaps_and_completeness(family_gedcom: str) -> None:
    from stemma.gedcom_model import parse_gedcom, stats

    report = stats(parse_gedcom(family_gedcom))
    assert report["individuals"] == 3
    assert report["families"] == 1
    assert report["connected_components"] == 1
    assert report["largest_component"] == 3
    assert report["id_gaps"]["I"] == {"count": 3, "min": 1, "max": 3, "gaps": []}
    assert report["id_gaps"]["F"]["count"] == 1
    # I1 and I2 are complete (NAME + SEX + dated BIRT); I3 lacks SEX.
    assert sum(bucket["complete"] for bucket in report["by_generation"].values()) == 2
    assert report["by_generation"]["0"]["count"] == 2
    assert report["by_generation"]["1"]["count"] == 1
    gapped = parse_gedcom(
        """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME A /One/
0 @I3@ INDI
1 NAME B /Two/
0 @I5@ INDI
1 NAME C /Three/
0 TRLR
"""
    )
    gapped_report = stats(gapped)
    assert gapped_report["id_gaps"]["I"]["gaps"] == [2, 4]
    assert gapped_report["connected_components"] == 3


def test_cli_lint_stale_and_stats_subcommands(config, capsys) -> None:
    from stemma.cli import main

    assert main(["--root", str(config.root), "lint-stale"]) == 0
    lint_output = json.loads(capsys.readouterr().out)
    assert lint_output["stale_count"] == 0
    assert main(["--root", str(config.root), "stats"]) == 0
    stats_output = json.loads(capsys.readouterr().out)
    assert stats_output["individuals"] == 1
    assert "connected_components" in stats_output


# ---------------------------------------------------------------------------
# Group 8: audit_staged content scanning
# ---------------------------------------------------------------------------


def test_audit_staged_detects_jwt_and_home_paths_only_in_data_files(config) -> None:
    from stemma.phase2 import audit_staged

    jwt = "eyJ" + "A" * 20 + "." + "B" * 20 + "." + "C" * 10
    (config.root / "data" / "exports").mkdir(parents=True, exist_ok=True)
    (config.root / "data" / "exports" / "leak.json").write_text(
        json.dumps({"token": jwt, "path": "/home/synthetic-user/secret"}), encoding="utf-8"
    )
    (config.root / "data" / "manifest.json").write_text(json.dumps({"jwt_token": "abc"}), encoding="utf-8")
    (config.root / "data" / "clean.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (config.root / "notes.md").write_text(
        f"Docs may mention /home/synthetic-user and {jwt} freely\n", encoding="utf-8"
    )
    (config.root / "tests").mkdir(exist_ok=True)
    (config.root / "tests" / "fixture.json").write_text(
        json.dumps({"path": "/home/synthetic-user/test"}), encoding="utf-8"
    )
    report = audit_staged(
        config,
        ["data/exports/leak.json", "data/manifest.json", "data/clean.json", "notes.md", "tests/fixture.json"],
    )
    codes_by_path: dict[str, set[str]] = {}
    for error in report["errors"]:
        codes_by_path.setdefault(error["path"], set()).add(error["code"])
    assert codes_by_path["data/exports/leak.json"] == {"jwt_pattern", "absolute_home_path"}
    assert codes_by_path["data/manifest.json"] == {"jwt_marker"}
    assert "data/clean.json" not in codes_by_path
    assert "notes.md" not in codes_by_path
    assert "tests/fixture.json" not in codes_by_path
    assert report["valid"] is False
    clean_report = audit_staged(config, ["data/clean.json"])
    assert clean_report["valid"] is True


def test_audit_staged_scans_logs_html_csv_and_sha256sums(config) -> None:
    from stemma.phase2 import audit_staged

    (config.root / "data" / "run.log").write_text("downloaded from /home/synthetic-user/scan\n", encoding="utf-8")
    (config.root / "data" / "page.html").write_text("<p>/home/synthetic-user/page</p>", encoding="utf-8")
    (config.root / "data" / "list.csv").write_text("path\n/home/synthetic-user/list\n", encoding="utf-8")
    (config.root / "SHA256SUMS.txt").write_text("abc  /home/synthetic-user/file.png\n", encoding="utf-8")
    report = audit_staged(config, ["data/run.log", "data/page.html", "data/list.csv", "SHA256SUMS.txt"])
    flagged = {error["path"] for error in report["errors"] if error["code"] == "absolute_home_path"}
    assert flagged == {"data/run.log", "data/page.html", "data/list.csv", "SHA256SUMS.txt"}


# ---------------------------------------------------------------------------
# Group 9: tombstones and lazy optional imports
# ---------------------------------------------------------------------------


def test_tombstone_events_and_ts_alias(tmp_path: Path) -> None:
    from stemma.index_check import _tombstone_records, check_index

    source = tmp_path / "sources" / "synthetic.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic source\n")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    index = tmp_path / "sources" / "INDEX.yaml"
    index.write_text(
        yaml.safe_dump([{"id": "SRC-001", "path": "synthetic.txt", "sha256": digest}]),
        encoding="utf-8",
    )
    tombstones = tmp_path / "state" / "src_tombstones.jsonl"
    tombstones.parent.mkdir(parents=True)
    records = [
        {"event": "baseline", "id": "SRC-001", "path": "synthetic.txt", "sha256": digest, "ts": "2025-01-01T00:00:00Z"},
        {
            "event": "retired",
            "id": "SRC-001",
            "path": "synthetic.txt",
            "sha256": digest,
            "created_at": "2025-01-02T00:00:00Z",
        },
        {
            "event": "deleted",
            "id": "SRC-001",
            "path": "synthetic.txt",
            "sha256": digest,
            "created_at": "2025-01-03T00:00:00Z",
        },
    ]
    tombstones.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    report = check_index(index, tombstones_path=tombstones)
    assert "unknown_tombstone_event" not in report["error_codes"]
    loaded = _tombstone_records(tombstones)
    assert loaded[0]["created_at"] == "2025-01-01T00:00:00Z"
    tombstones.write_text(
        json.dumps({"event": "purged", "id": "SRC-001", "path": "synthetic.txt", "sha256": digest}) + "\n",
        encoding="utf-8",
    )
    bad = check_index(index, tombstones_path=tombstones)
    assert "unknown_tombstone_event" in bad["error_codes"]


def test_core_modules_import_without_optional_dependencies() -> None:
    code = (
        "import sys;"
        "import stemma.cli, stemma.gedcom_model, stemma.vision, stemma.vision_budget,"
        "stemma.imaging, stemma.phase2, stemma.index_check, stemma.registry,"
        "stemma.arbitration, stemma.source_integrity, stemma.dates, stemma.config,"
        "stemma.connectors.iiif, stemma.connectors.cdp, stemma.connectors._portal;"
        "leaked = [m for m in ('PIL', 'cv2', 'httpx', 'fastmcp', 'mcp', 'rapidfuzz', 'convertdate')"
        " if m in sys.modules];"
        "print(leaked)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parent.parent,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


def test_gitignore_template_includes_state_locks() -> None:
    template = Path(__file__).resolve().parent.parent / "template" / ".gitignore.tmpl"
    content = template.read_text(encoding="utf-8")
    assert "state/*.lock" in content.splitlines()
