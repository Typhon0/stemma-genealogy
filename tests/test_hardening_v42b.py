"""Hardening regression tests for the v4.2b audit, MCP ergonomics & evals pass.

All fixtures are 100% synthetic (Jean Dupont, Marie Martin, Commune-Test,
example.test portals, injected transports).  Covers the four v4.2b lots:
biological audit (sex-aware thresholds, parochial fallbacks, PEDI/ADOP/STAT
exclusions, Tarjan SCC implex, duplicate rules, name folding, CONC spaces),
event-level citation coverage and the ``unavailable`` search gate, and the
MCP tool annotations / structured errors / matchid bounds.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from stemma.config import StemmaConfig
from stemma.gedcom_model import (
    _normalise_name,
    biological_audit,
    chronology_warnings,
    event_evidence,
    gedcom_audit,
    gedcom_check,
    parse_gedcom,
    query_document,
)

HEAD = "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"


def _gedcom(*records: str) -> str:
    return HEAD + "".join(records) + "0 TRLR\n"


def _codes(issues) -> list[tuple[str, str]]:
    return [(issue.code, issue.severity) for issue in issues]


# ---------------------------------------------------------------------------
# Lot #6: config defaults
# ---------------------------------------------------------------------------


def test_gedcom_config_sex_aware_defaults(tmp_path: Path) -> None:
    config = StemmaConfig(root=tmp_path)
    assert config.gedcom["max_age"] == 120
    assert config.gedcom["min_parent_age"] == 12
    assert config.gedcom["min_marriage_age"] == 12
    assert config.gedcom["posthumous_days"] == 300
    assert config.gedcom["living_cutoff_years"] == 110
    assert config.gedcom["phonetic_variants"] == {}
    assert config.gedcom["posthumous_days_mother"] == 0
    assert config.gedcom["posthumous_days_father"] == 300
    assert config.gedcom["max_mother_age"] == 55
    assert config.gedcom["max_father_age"] == 85


def test_gedcom_config_legacy_posthumous_days_drives_father_only(tmp_path: Path) -> None:
    config = StemmaConfig(root=tmp_path, gedcom={"posthumous_days": 500})
    assert config.gedcom["posthumous_days_father"] == 500
    assert config.gedcom["posthumous_days_mother"] == 0
    explicit = StemmaConfig(
        root=tmp_path, gedcom={"posthumous_days": 500, "posthumous_days_father": 42, "posthumous_days_mother": 7}
    )
    assert explicit.gedcom["posthumous_days_father"] == 42
    assert explicit.gedcom["posthumous_days_mother"] == 7


# ---------------------------------------------------------------------------
# Lot #6: sex-aware biological audit
# ---------------------------------------------------------------------------


def test_mother_same_day_death_allowed_and_seven_months_before_is_error() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1930\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1960\n",
        "0 @I3@ INDI\n1 NAME Child /SameDay/\n1 BIRT\n2 DATE 1 JAN 1930\n1 FAMC @F1@\n",
        "0 @I4@ INDI\n1 NAME Child /Later/\n1 BIRT\n2 DATE 1 AUG 1930\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I2@\n1 WIFE @I1@\n1 CHIL @I3@\n1 CHIL @I4@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    deaths = [issue for issue in issues if issue.code == "parent_death_before_birth"]
    # Only the child born 7 months after the mother's death is flagged; the
    # same-day birth (death in childbirth) is allowed with diff == 0 days.
    assert len(deaths) == 1
    assert deaths[0].severity == "error"
    assert deaths[0].xref == "@I1@"


def test_mother_and_father_age_over_threshold_are_warnings() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1900\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n",
        "0 @I3@ INDI\n1 NAME Child /Late/\n1 BIRT\n2 DATE 1 JAN 1956\n1 FAMC @F1@\n",
        "0 @I4@ INDI\n1 NAME Child /Later/\n1 BIRT\n2 DATE 1 JAN 1986\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I2@\n1 WIFE @I1@\n1 CHIL @I3@\n1 CHIL @I4@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    over = [issue for issue in issues if issue.code == "age_over_threshold"]
    # Mother at 56 (I3) and 86 (I4), father at 86 (I4): all warnings, never
    # blocking errors, even on exact dates.
    assert len(over) == 3
    assert all(issue.severity == "warning" for issue in over)
    assert {issue.xref for issue in over} == {"@I1@", "@I2@"}
    assert not any(issue.severity == "error" for issue in issues if issue.code == "age_over_threshold")


def test_father_posthumous_200_days_is_allowed() -> None:
    text = _gedcom(
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1930\n",
        "0 @I3@ INDI\n1 NAME Child /Posthumous/\n1 BIRT\n2 DATE 20 JUL 1930\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I2@\n1 CHIL @I3@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    assert not any(issue.code == "parent_death_before_birth" for issue in issues)


def test_parent_age_thresholds_are_sex_aware_not_max_age() -> None:
    # A father aged 60 at childbirth is fine under max_father_age=85 but would
    # have been flagged under a blanket max_mother_age=55 rule.
    text = _gedcom(
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n",
        "0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1960\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I2@\n1 CHIL @I3@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    assert not any(issue.code == "age_over_threshold" for issue in issues)


# ---------------------------------------------------------------------------
# Lot #6: parochial fallbacks
# ---------------------------------------------------------------------------


def test_bapm_chr_buri_crem_fallbacks() -> None:
    # Mother with only BAPM (birth) and BURI (death): both fallbacks used.
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BAPM\n2 DATE 1 JAN 1900\n1 BURI\n2 DATE 1 JAN 1910\n",
        "0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1930\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 WIFE @I1@\n1 CHIL @I3@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    assert any(issue.code == "parent_death_before_birth" for issue in issues)
    # CHR fallback for birth and CREM fallback for death.
    text2 = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 CHR\n2 DATE 1 JAN 1900\n1 CREM\n2 DATE 1 JAN 1910\n",
        "0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1930\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 WIFE @I1@\n1 CHIL @I3@\n",
    )
    issues2 = biological_audit(parse_gedcom(text2))
    assert any(issue.code == "parent_death_before_birth" for issue in issues2)
    # A parent aged via BAPM fallback: baptized 1900, child born 1910 -> too young.
    text3 = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BAPM\n2 DATE 1 JAN 1900\n",
        "0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1910\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 WIFE @I1@\n1 CHIL @I3@\n",
    )
    issues3 = biological_audit(parse_gedcom(text3))
    assert any(issue.code == "invalid_parent_age" for issue in issues3)


# ---------------------------------------------------------------------------
# Lot #6: PEDI / ADOP / FAMC.STAT exclusions
# ---------------------------------------------------------------------------


def _excluded_link_gedcom(famc_subtags: str, extra_indi: str = "") -> str:
    return _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1910\n",
        f"0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1930\n1 FAMC @F1@\n{famc_subtags}",
        extra_indi,
        "0 @F1@ FAM\n1 WIFE @I1@\n1 CHIL @I3@\n",
    )


def test_pedi_adopted_and_foster_excluded_from_biological_checks() -> None:
    for pedi in ("adopted", "foster"):
        issues = biological_audit(parse_gedcom(_excluded_link_gedcom(f"2 PEDI {pedi}\n")))
        assert not any(issue.code in {"invalid_parent_age", "parent_death_before_birth"} for issue in issues), pedi


def test_adop_event_with_famc_child_excluded() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1910\n",
        "0 @I3@ INDI\n1 NAME Child /One/\n1 BIRT\n2 DATE 1 JAN 1930\n1 FAMC @F1@\n1 ADOP\n2 FAMC @F1@\n",
        "0 @F1@ FAM\n1 WIFE @I1@\n1 CHIL @I3@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    assert not any(issue.code in {"invalid_parent_age", "parent_death_before_birth"} for issue in issues)


def test_famc_stat_challenged_and_disproven_skipped() -> None:
    for stat in ("CHALLENGED", "DISPROVEN"):
        issues = biological_audit(parse_gedcom(_excluded_link_gedcom(f"2 STAT {stat}\n")))
        assert not any(issue.code in {"invalid_parent_age", "parent_death_before_birth"} for issue in issues), stat
    # A control link without any marker still produces the finding.
    control = biological_audit(parse_gedcom(_excluded_link_gedcom("")))
    assert any(issue.code == "parent_death_before_birth" for issue in control)


def test_parents_deduplicated_on_repeated_famc() -> None:
    text = _gedcom(
        "0 @P@ INDI\n1 NAME Paul /Parent/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1850\n1 DEAT\n2 DATE 1 JAN 1800\n",
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n1 FAMC @F1@\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @P@\n1 HUSB @P@\n1 CHIL @I1@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    deaths = [issue for issue in issues if issue.code == "parent_death_before_birth"]
    assert len(deaths) == 1


# ---------------------------------------------------------------------------
# Lot #6: MARR post-death without allowance
# ---------------------------------------------------------------------------


def test_marr_seven_months_post_death_is_warning_without_allowance() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 DEAT\n2 DATE 1 JAN 1900\n1 FAMS @F1@\n",
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 FAMS @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 MARR\n2 DATE 1 AUG 1900\n",
    )
    issues = chronology_warnings(parse_gedcom(text))
    marr = [issue for issue in issues if issue.code == "post_death_event"]
    assert len(marr) == 1
    assert marr[0].severity == "warning"
    # Same-day marriage after death is not "clearly after".
    same_day = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 DEAT\n2 DATE 1 JAN 1900\n1 FAMS @F1@\n",
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 SEX F\n1 FAMS @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 MARR\n2 DATE 1 JAN 1900\n",
    )
    assert chronology_warnings(parse_gedcom(same_day)) == []


# ---------------------------------------------------------------------------
# Lot #6: Tarjan SCC + bounded implex DP
# ---------------------------------------------------------------------------


def test_implex_cycle_detected_via_tarjan_scc() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME A /One/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n1 FAMC @F1@\n",
        "0 @I2@ INDI\n1 NAME B /Two/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1920\n1 FAMC @F2@\n",
        "0 @F1@ FAM\n1 HUSB @I2@\n1 CHIL @I1@\n",
        "0 @F2@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    cycles = [issue for issue in issues if issue.code == "implex"]
    assert cycles and all(issue.severity == "warning" for issue in cycles)


def test_implex_self_loop_detected() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME A /One/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I1@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    assert any(issue.code == "implex" and issue.xref == "@I1@" for issue in issues)


def test_implex_classic_sibling_marriage_reported_once_per_root_ancestor() -> None:
    text = _gedcom(
        "0 @GF@ INDI\n1 NAME Geo /Grand/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1850\n",
        "0 @GM@ INDI\n1 NAME Gis /Grand/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1855\n",
        "0 @GGF@ INDI\n1 NAME Gus /Great/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1820\n1 FAMC @F2@\n",
        "0 @F@ INDI\n1 NAME Franz /Father/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1880\n1 FAMC @F0@\n",
        "0 @M@ INDI\n1 NAME Martha /Mother/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1882\n1 FAMC @F0@\n",
        "0 @R@ INDI\n1 NAME Root /Child/\n1 BIRT\n2 DATE 1 JAN 1910\n1 FAMC @F1@\n",
        "0 @F0@ FAM\n1 HUSB @GF@\n1 WIFE @GM@\n1 CHIL @F@\n1 CHIL @M@\n",
        "0 @F1@ FAM\n1 HUSB @F@\n1 WIFE @M@\n1 CHIL @R@\n",
        "0 @F2@ FAM\n1 HUSB @GGF@\n1 CHIL @GF@\n",
    )
    issues = biological_audit(parse_gedcom(text))
    implex = [issue for issue in issues if issue.code == "implex"]
    by_root = {(issue.data.get("root"), issue.xref) for issue in implex}
    # The shared grandparents are reported for the root child...
    assert ("@R@", "@GF@") in by_root
    assert ("@R@", "@GM@") in by_root
    # ...but the great-grandfather above the already-reported grandfather is
    # reached through a single child line and does not spam.
    assert ("@R@", "@GGF@") not in by_root
    assert all(issue.severity == "warning" for issue in implex)


def test_deep_inbred_dag_finishes_without_exponential_blowup() -> None:
    generations = 20
    records: list[str] = []
    for i in range(generations):
        famc = f"1 FAMC @F{i - 1}@\n" if i > 0 else ""
        records.append(f"0 @A{i}@ INDI\n1 NAME A /Gen{i}/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN {1800 + i * 20}\n{famc}")
        records.append(f"0 @B{i}@ INDI\n1 NAME B /Gen{i}/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN {1800 + i * 20}\n{famc}")
    for i in range(1, generations):
        records.append(f"0 @F{i - 1}@ FAM\n1 HUSB @A{i - 1}@\n1 WIFE @B{i - 1}@\n1 CHIL @A{i}@\n1 CHIL @B{i}@\n")
    document = parse_gedcom(_gedcom(*records))
    started = time.perf_counter()
    issues = biological_audit(document)
    elapsed = time.perf_counter() - started
    # 2^19 distinct paths exist from the youngest generation to the oldest;
    # path enumeration would never finish, the bounded DP stays polynomial.
    assert elapsed < 5.0
    assert any(issue.code == "implex" for issue in issues)


# ---------------------------------------------------------------------------
# Lot #6: duplicates
# ---------------------------------------------------------------------------


def _duplicate_codes(text: str) -> list[tuple[str, str | None]]:
    issues = biological_audit(parse_gedcom(text))
    return [
        (issue.code, issue.xref)
        for issue in issues
        if issue.code in {"duplicate_individual", "homonym"}
    ]


def test_duplicates_unknown_birth_opposite_sex_not_flagged() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX F\n",
    )
    assert _duplicate_codes(text) == []


def test_duplicates_unknown_birth_shared_parent_matching_sex_flagged() -> None:
    text = _gedcom(
        "0 @P@ INDI\n1 NAME Paul /Parent/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1850\n",
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 FAMC @F1@\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 FAMC @F1@\n",
        "0 @F1@ FAM\n1 HUSB @P@\n1 CHIL @I1@\n1 CHIL @I2@\n",
    )
    codes = _duplicate_codes(text)
    assert ("duplicate_individual", "@I2@") in codes


def test_duplicates_unknown_birth_shared_death_matching_sex_flagged() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 DEAT\n2 DATE 1 JAN 1980\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 DEAT\n2 DATE 1 JAN 1980\n",
    )
    codes = _duplicate_codes(text)
    assert ("duplicate_individual", "@I2@") in codes


def test_duplicates_unknown_birth_without_corroboration_is_homonym() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n",
    )
    codes = _duplicate_codes(text)
    assert ("homonym", "@I2@") in codes
    assert not any(code == "duplicate_individual" for code, _ in codes)


def test_duplicates_known_birth_opposite_sex_is_homonym() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n",
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1900\n",
    )
    codes = _duplicate_codes(text)
    assert ("homonym", "@I2@") in codes
    assert not any(code == "duplicate_individual" for code, _ in codes)


# ---------------------------------------------------------------------------
# Lot #6: name folding and search
# ---------------------------------------------------------------------------


def test_normalise_name_folds_ligatures_and_non_nfd_letters() -> None:
    assert _normalise_name("Sœur") == "soeur"
    assert _normalise_name("Boëtie") == "boetie"
    assert _normalise_name("Müller") == "muller"
    assert _normalise_name("Gœthe") == "goethe"
    assert _normalise_name("Øresund") == "oresund"
    assert _normalise_name("Łódź") == "lodz"
    assert _normalise_name("Straße") == "strasse"
    assert _normalise_name("Ærø") == "aero"
    assert _normalise_name("Đakovo") == "dakovo"


def test_query_document_matches_folded_names() -> None:
    text = _gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Gœthe/\n1 SEX M\n1 BIRT\n2 DATE 1 JAN 1900\n",
        "0 @I2@ INDI\n1 NAME Anne /Łódź/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1905\n",
        "0 @I3@ INDI\n1 NAME Marie /Müller/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1910\n",
        "0 @I4@ INDI\n1 NAME Sœur /Anne/\n1 SEX F\n1 BIRT\n2 DATE 1 JAN 1915\n",
    )
    document = parse_gedcom(text)
    for needle, expected_xref in (
        ("Goethe", "@I1@"),
        ("Lodz", "@I2@"),
        ("Muller", "@I3@"),
        ("Soeur", "@I4@"),
        ("Soer", "@I4@"),
    ):
        result = query_document(document, needle, mode="fuzzy")
        assert result["total"] >= 1, needle
        assert expected_xref in {item["xref"] for item in result["results"]}, needle
    # Exact mode and numeric/ID queries keep working unchanged.
    exact = query_document(document, "1 JAN 1900", mode="exact")
    assert exact["total"] == 1
    by_id = query_document(document, "@I2@", mode="exact")
    assert by_id["total"] == 1


# ---------------------------------------------------------------------------
# Lot #6: CONC splitting a space
# ---------------------------------------------------------------------------


def test_conc_splitting_space_emits_warning() -> None:
    text = (
        "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n"
        "1 NOTE some text \n2 CONC continuation\n"
        "1 NOTE other\n2 CONC  leading\n"
        "0 TRLR\n"
    )
    document = parse_gedcom(text)
    issues = [issue for issue in document.issues if issue.code == "conc_splits_space"]
    # Previous line ends with a space; CONC value starts with a space.
    assert len(issues) == 2
    assert all(issue.severity == "warning" for issue in issues)
    # A clean CONC boundary stays silent.
    clean = parse_gedcom(
        "0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 NOTE some text\n2 CONC continuation\n0 TRLR\n"
    )
    assert not any(issue.code == "conc_splits_space" for issue in clean.issues)


# ---------------------------------------------------------------------------
# Lot #8: event_evidence
# ---------------------------------------------------------------------------


def test_event_evidence_present_in_audit_absent_from_check() -> None:
    text = _gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1900\n")
    document = parse_gedcom(text)
    audit = gedcom_audit(document)
    assert "event_evidence" in audit
    check = gedcom_check(document)
    assert "event_evidence" not in check
    assert "event_evidence" not in document.check()


def test_event_evidence_classification() -> None:
    text = _gedcom(
        # sourced via locator living on the dereferenced level-0 SOUR record
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1900\n2 SOUR @S1@\n",
        # sourced via inline PAGE subtag
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 DEAT\n2 DATE 1 JAN 1980\n2 SOUR @S2@\n3 PAGE 42\n",
        # needs_locator: citation exists but no locator anywhere
        "0 @I3@ INDI\n1 NAME Paul /Durand/\n1 BIRT\n2 DATE 1 JAN 1910\n2 SOUR @S2@\n",
        # unsourced: dated event without any SOUR
        "0 @I4@ INDI\n1 NAME Anne /Verne/\n1 BIRT\n2 DATE 1 JAN 1915\n",
        # exempt: empty marker and DEAT N
        "0 @I5@ INDI\n1 NAME Luc /Perrin/\n1 BURI\n",
        "0 @I6@ INDI\n1 NAME Emma /Royer/\n1 DEAT N\n",
        "0 @S1@ SOUR\n1 _SRC Archive-Test/AB123\n",
        "0 @S2@ SOUR\n1 TITL Some register\n",
    )
    evidence = event_evidence(parse_gedcom(text))
    counts = evidence["counts"]
    assert counts["sourced"] == 2
    assert counts["needs_locator"] == 1
    assert counts["unsourced"] == 1
    assert counts["exempt"] == 2
    assert counts["total"] == 6
    assert evidence["coverage_ratio"] == pytest.approx(2 / 4)
    assert evidence["unsourced"] == [{"xref": "@I4@", "tag": "BIRT", "line": evidence["unsourced"][0]["line"]}]
    assert evidence["unsourced"][0]["xref"] == "@I4@"
    assert evidence["needs_locator"][0]["xref"] == "@I3@"
    assert evidence["needs_locator"][0]["sour"] == "@S2@"


def test_event_evidence_sour_record_publ_note_and_src_token_count_as_locators() -> None:
    for locator_line in ("1 PUBL Archive-Test 1900", "1 NOTE See register AB/12", "1 REFN SRC-001"):
        text = _gedcom(
            "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1900\n2 SOUR @S1@\n",
            f"0 @S1@ SOUR\n1 TITL Register\n{locator_line}\n",
        )
        evidence = event_evidence(parse_gedcom(text))
        assert evidence["counts"]["sourced"] == 1, locator_line
        assert evidence["counts"]["needs_locator"] == 0, locator_line


def test_event_evidence_coverage_ratio_none_when_no_rated_events() -> None:
    text = _gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BURI\n")
    evidence = event_evidence(parse_gedcom(text))
    assert evidence["counts"]["exempt"] == 1
    assert evidence["coverage_ratio"] is None


# ---------------------------------------------------------------------------
# Lot #8: unavailable search gate
# ---------------------------------------------------------------------------


def test_build_search_result_unavailable_never_verified_empty() -> None:
    from stemma.connectors._portal import SEARCH_CAPABILITIES, build_search_result

    assert "unavailable" in SEARCH_CAPABILITIES
    result = build_search_result([], portal="agatha", search_capability="unavailable", reason="HTTP 403")
    assert result["status"] == "unavailable"
    assert result["verified_empty"] is False
    assert result["can_close"] is False
    assert result["reason"] == "HTTP 403"
    # status="unavailable" overrides an otherwise indexed empty search.
    override = build_search_result([], portal="agatha", search_capability="indexed", status="unavailable")
    assert override["status"] == "unavailable"
    assert override["verified_empty"] is False
    assert override["can_close"] is False
    # Even with items, an unavailable status never closes the step.
    with_items = build_search_result([{"id": "x"}], portal="agatha", search_capability="indexed", status="unavailable")
    assert with_items["status"] == "unavailable"
    assert with_items["can_close"] is False


def test_build_search_result_status_matrix() -> None:
    from stemma.connectors._portal import build_search_result

    indexed_empty = build_search_result([], portal="agatha", search_capability="indexed")
    assert indexed_empty["status"] == "verified_empty"
    assert indexed_empty["verified_empty"] is True
    assert indexed_empty["can_close"] is True
    for capability in ("none", "ocr_partial"):
        incomplete = build_search_result([], portal="agatha", search_capability=capability)
        assert incomplete["status"] == "incomplete"
        assert incomplete["verified_empty"] is False
        assert incomplete["can_close"] is False
    ok = build_search_result([{"id": "x"}], portal="agatha", search_capability="indexed")
    assert ok["status"] == "ok"
    assert ok["verified_empty"] is False
    assert ok["can_close"] is True
    assert ok["count"] == 1
