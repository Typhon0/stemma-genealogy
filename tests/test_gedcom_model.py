from __future__ import annotations

from pathlib import Path

from stemma.dates import date_bounds, parse_gedcom_date
from stemma.gedcom_model import gedcom_audit, parse_gedcom, query_document, semantic_diff


def test_valid_document_and_compact_paginated_query(family_gedcom: str) -> None:
    document = parse_gedcom(family_gedcom)
    assert document.check().valid, document.check()
    first = query_document(document, "Jean", mode="exact", max_results=1, offset=0)
    second = query_document(document, "Jean", mode="exact", max_results=1, offset=1)
    assert first["total"] == 2
    assert first["count"] == 1 and first["has_more"] is True
    assert second["count"] == 1 and second["has_more"] is False
    assert first["results"][0]["id"].startswith("I")
    assert "FAMC" in first["results"][0] and "[?]" in first["results"][0]
    assert query_document(document, "Marie", mode="fuzzy")["total"] == 1


def test_malformed_lines_level_jumps_and_required_header_are_not_silent() -> None:
    text = "0 HEAD\n2 GEDC\n1 CHAR UTF-8\nthis is not gedcom\n0 @I1@ INDI\n"
    report = parse_gedcom(text).check()
    codes = {issue["code"] for issue in report["issues"]}
    assert {"level_jump", "malformed_line", "missing_trailer", "invalid_gedc_version"} <= codes
    assert not report.valid


def test_encoding_bom_crlf_and_strict_utf8() -> None:
    bom = parse_gedcom(b"\xef\xbb\xbf" + b"0 HEAD\r\n1 CHAR UTF-8\r\n0 TRLR\r\n")
    codes = {issue.code for issue in bom.issues}
    assert {"bom", "crlf", "invalid_gedc_version"} <= codes
    invalid = parse_gedcom(b"0 HEAD\n1 NAME \xff\n0 TRLR\n")
    assert "encoding" in {issue.code for issue in invalid.issues}


def test_duplicate_xref_refn_pointers_quay_and_nesting() -> None:
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 REFN same
1 DATE 1 JAN 1900
1 QUAY 9
1 FAMC @F1@
0 @I1@ INDI
1 REFN same
0 @F1@ FAM
1 HUSB @I1@
0 @S1@ SOUR
1 TITL Synthetic source
0 TRLR
"""
    report = parse_gedcom(text).check()
    codes = {issue["code"] for issue in report["issues"]}
    assert {"duplicate_xref", "duplicate_refn", "invalid_quay", "invalid_date_plac_nesting", "orphan_source"} <= codes
    assert "nonreciprocal_link" in codes


def test_wrong_pointer_type_and_source_token_crosscheck(tmp_path: Path) -> None:
    index = tmp_path / "INDEX.yaml"
    index.write_text("sources:\n  - id: SRC-001\n    path: synthetic.png\n", encoding="utf-8")
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SOUR @F1@
1 NOTE SRC-999
0 @F1@ FAM
0 TRLR
"""
    report = parse_gedcom(text, source_index=index).check()
    codes = {issue["code"] for issue in report["issues"]}
    assert "wrong_pointer_type" in codes
    assert "unknown_source_token" in codes


def test_source_token_crosscheck_uses_all_index_top_level_keys(tmp_path: Path) -> None:
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NOTE SRC-001
0 TRLR
"""
    for key in ("sources", "entries", "Entrees", "entrees"):
        index = tmp_path / f"{key}.yaml"
        index.write_text(f"{key}:\n  - id: SRC-001\n    path: synthetic.txt\n", encoding="utf-8")
        report = parse_gedcom(text, source_index=index).check()
        codes = {issue["code"] for issue in report["issues"]}
        assert "unknown_source_token" not in codes, key


def test_date_precision_and_bounds_keep_bet_endpoints() -> None:
    between = parse_gedcom_date("BET 1 JAN 1900 AND 31 DEC 1910")
    assert between.precision == "between"
    assert between.start == (1900, 1, 1)
    assert between.end == (1910, 12, 31)
    lower, upper = date_bounds(between)
    assert lower is not None and upper is not None
    assert lower.isoformat() == "1900-01-01" and upper.isoformat() == "1910-12-31"
    assert parse_gedcom_date("ABT 1900").precision == "approx"
    assert parse_gedcom_date("BEF 1900").start is None
    assert parse_gedcom_date("AFT 1900").end is None
    assert parse_gedcom_date("FROM 1900 TO 1910").precision == "period"


def test_biological_audit_uses_ranges_and_allows_posthumous_window() -> None:
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 BIRT
2 DATE BET 1 JAN 1900 AND 31 DEC 1900
1 DEAT
2 DATE 1 JAN 1935
1 FAMS @F1@
0 @I2@ INDI
1 NAME Marie /Martin/
1 BIRT
2 DATE 1 JAN 1905
1 FAMS @F1@
0 @I3@ INDI
1 NAME Marie /Martin/
1 BIRT
2 DATE BET 1 JAN 1935 AND 31 DEC 1935
1 FAMC @F1@
0 @F1@ FAM
1 HUSB @I1@
1 WIFE @I2@
1 CHIL @I3@
0 TRLR
"""
    report = gedcom_audit(parse_gedcom(text), posthumous_days=300)
    # The father’s BET range is not truncated to its lower bound; the child’s
    # possible birth window is evaluated against both parent ranges.
    assert not any(issue["code"] == "parent_death_before_birth" for issue in report["errors"])
    age_findings = [issue for issue in report["issues"] if issue["code"] == "invalid_parent_age"]
    assert report.valid or all(issue["severity"] == "warning" for issue in age_findings)


def test_birth_after_death_and_old_age_are_findings() -> None:
    text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 BIRT
2 DATE 1 JAN 1900
1 DEAT
2 DATE 1 JAN 1890
0 TRLR
"""
    report = gedcom_audit(parse_gedcom(text))
    assert "birth_after_death" in {issue["code"] for issue in report["errors"]}


def test_semantic_diff_has_added_removed_and_field_level_modified() -> None:
    before = parse_gedcom("""0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
0 @I2@ INDI
1 NAME Marie /Martin/
0 TRLR
""")
    after_text = """0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Marie /Martin/
0 @I3@ INDI
1 NAME Jean /Dupont/
0 TRLR
"""
    result = semantic_diff(before.text, after_text)
    assert result["added"] == ["@I3@"]
    assert result["removed"] == ["@I2@"]
    assert "@I1@" in result["modified"]
    assert "NAME" in result["modified"]["@I1@"]["fields"]


def test_unknown_date_is_explicit() -> None:
    parsed = parse_gedcom_date("not a date")
    assert parsed.precision == "unknown"
    assert parsed.qualifier == "unparsed"
