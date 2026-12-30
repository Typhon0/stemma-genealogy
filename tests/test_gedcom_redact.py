"""Tests for stemma.gedcom_redact (C4a): living-person redaction before export."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

from stemma.gedcom_model import parse_gedcom
from stemma.gedcom_model import redact_gedcom as redact_from_model
from stemma.gedcom_redact import classify_living_status, redact_gedcom

TODAY = date(2026, 1, 15)
HEAD = "0 HEAD\n1 SOUR stemma\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
TRLR = "0 TRLR\n"


def gedcom(body: str) -> str:
    return HEAD + body + TRLR


def test_deat_bef_year_confirms_death_on_upper_bound() -> None:
    # BEF 2026 means before 1 JAN 2026, so the upper bound is 2025-12-31,
    # which is <= 2026-01-15: the person is confirmed deceased and visible.
    text = gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 DEAT\n2 DATE BEF 2026\n")
    living, deceased = classify_living_status(text, today=TODAY)
    assert living == set()
    assert deceased == {"@I1@"}
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["deceased_count"] == 1
    assert report["living_redacted_count"] == 0
    assert "1 NAME Jean /Dupont/" in out
    assert "BEF 2026" in out


def test_deat_bef_future_year_stays_masked() -> None:
    # BEF 2027 has upper bound 2026-12-31 > 2026-01-15: not proven dead.
    text = gedcom("0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 DEAT\n2 DATE BEF 2027\n")
    living, deceased = classify_living_status(text, today=TODAY)
    assert living == {"@I1@"}
    assert deceased == set()


def test_deat_bet_with_future_upper_bound_stays_masked() -> None:
    # BET 2020 AND 2026 has upper bound 2026-12-31 > 2026-01-15: still masked.
    text = gedcom("0 @I1@ INDI\n1 NAME Marie /Martin/\n1 DEAT\n2 DATE BET 2020 AND 2026\n")
    living, deceased = classify_living_status(text, today=TODAY)
    assert living == {"@I1@"}
    assert deceased == set()
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["living_redacted_count"] == 1
    assert "1 NAME Living" in out
    assert "Marie" not in out
    assert "BET 2020" not in out


def test_bare_deat_y_and_aft_do_not_prove_death() -> None:
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 DEAT Y\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 DEAT\n2 DATE AFT 1990\n"
    )
    living, deceased = classify_living_status(text, today=TODAY)
    assert living == {"@I1@", "@I2@"}
    assert deceased == set()


def test_dag_fixed_point_grandparent_visible_parent_masked() -> None:
    # Grandchild born 1936 (90 years old in 2026).  Propagation gives
    # parent <= 2026 - 102 = 1924 (masked: 102 < 110) and grandparent
    # <= 2026 - 114 = 1912 (deceased: 114 >= 110), with no own birth dates.
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Lucas /Dupont/\n1 FAMS @F1@\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 FAMC @F1@\n1 FAMS @F2@\n"
        "0 @I3@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1936\n1 FAMC @F2@\n"
        "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
        "0 @F2@ FAM\n1 HUSB @I2@\n1 CHIL @I3@\n"
    )
    living, deceased = classify_living_status(text, today=TODAY)
    assert deceased == {"@I1@"}
    assert living == {"@I2@", "@I3@"}
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["living_redacted_count"] == 2
    assert report["deceased_count"] == 1
    assert "1 NAME Lucas /Dupont/" in out  # grandparent stays visible
    assert "Marie /Martin/" not in out  # parent masked
    assert "Jean /Dupont/" not in out  # grandchild masked
    assert out.count("1 NAME Living") == 2
    assert "1 JAN 1936" not in out


def test_cycle_in_family_graph_terminates_safely() -> None:
    # Corrupt cycle: I1 is parent of I2 and I2 is parent of I1.  The bounded
    # fixed-point loop must terminate regardless.
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1950\n1 FAMS @F1@\n1 FAMC @F2@\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1980\n1 FAMS @F2@\n1 FAMC @F1@\n"
        "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
        "0 @F2@ FAM\n1 HUSB @I2@\n1 CHIL @I1@\n"
    )
    living, deceased = classify_living_status(text, today=TODAY)
    assert living | deceased == {"@I1@", "@I2@"}
    assert living & deceased == set()
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert parse_gedcom(out).check().valid


def test_homonym_living_grandchild_does_not_block_deceased_great_grandfather() -> None:
    # Living grandchild Jean Dupont (1998) and deceased great-grandfather
    # Jean Dupont (1895-1972) share a full name; the deceased namesake must
    # stay visible and the self-audit must pass.
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1895\n1 DEAT\n2 DATE 1 JAN 1972\n1 FAMS @F1@\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 FAMC @F1@\n1 FAMS @F2@\n"
        "0 @I3@ INDI\n1 NAME Lucas /Dupont/\n1 FAMC @F2@\n1 FAMS @F3@\n"
        "0 @I4@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMC @F3@\n"
        "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n1 MARR\n2 DATE 1 JAN 1920\n"
        "0 @F2@ FAM\n1 HUSB @I2@\n1 CHIL @I3@\n"
        "0 @F3@ FAM\n1 HUSB @I3@\n1 CHIL @I4@\n"
    )
    living, deceased = classify_living_status(text, today=TODAY)
    assert deceased == {"@I1@"}
    assert living == {"@I2@", "@I3@", "@I4@"}
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["living_redacted_count"] == 3
    assert report["deceased_count"] == 1
    assert "1 NAME Jean /Dupont/" in out  # deceased great-grandfather visible
    assert "1 JAN 1895" in out and "1 JAN 1972" in out
    assert out.count("1 NAME Living") == 3
    assert "Marie /Martin/" not in out
    assert "Lucas /Dupont/" not in out
    assert "MARR" in out  # family with only deceased spouses keeps its events
    assert parse_gedcom(out).check().valid


def test_living_spouse_family_events_masked_and_asso_removed() -> None:
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMS @F1@\n1 ASSO @I3@\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1999\n1 FAMS @F1@\n"
        "0 @I3@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1950\n1 DEAT\n2 DATE 1 JAN 1980\n"
        "1 ASSO @I1@\n2 RELA godfather\n"
        "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 MARR\n2 DATE 1 JAN 2020\n2 PLAC Commune-Test\n"
    )
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["fam_events_removed_count"] >= 1
    assert report["asso_removed_count"] >= 1
    assert "MARR" not in out
    assert "ASSO" not in out
    assert "2020" not in out
    assert "Commune-Test" not in out
    assert "1 NAME Lucas /Dupont/" in out  # deceased person stays visible
    assert parse_gedcom(out).check().valid


def test_obje_file_mentioning_living_name_is_replaced_and_titl_cleared() -> None:
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n"
        "0 @I2@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1980\n"
        "1 OBJE\n2 FILE 2024_Lucas_Dupont_photo.jpg\n2 TITL Photo of Lucas Dupont\n"
        "1 OBJE\n2 FILE /home/dev/photos/family.jpg\n2 TITL Family album\n"
    )
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["media_redacted_count"] >= 1
    assert re.search(r"redacted_media_\d+\.jpg", out)
    assert "2024_Lucas_Dupont_photo.jpg" not in out
    assert "Photo of Lucas Dupont" not in out
    assert "family.jpg" in out  # non-living media keeps basename only
    assert "/home/dev/photos" not in out
    assert "Family album" in out
    assert parse_gedcom(out).check().valid


def test_notes_and_source_titles_mentioning_living_names_are_removed() -> None:
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMC @F1@\n"
        "0 @I2@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1920\n1 DEAT\n2 DATE 1 JAN 1990\n"
        "1 FAMS @F1@\n1 NOTE Jean was born in Commune-Test\n1 NOTE @N1@\n1 SOUR @S1@\n"
        "0 @N1@ NOTE About Jean\n1 CONT Dupont of Commune-Test\n"
        "0 @S1@ SOUR\n1 TITL Jean Dupont family papers\n1 AUTH Archivist\n"
        "0 @F1@ FAM\n1 HUSB @I2@\n1 CHIL @I1@\n"
    )
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    assert report["notes_removed_count"] >= 3
    assert report["orphans_purged_count"] >= 1  # dangling NOTE pointer purged
    assert "Jean was born" not in out  # inline NOTE (close-family given name)
    assert "About Jean" not in out  # top-level @N1@ NOTE (full name via CONT)
    assert "Jean Dupont family papers" not in out  # SOUR/TITL
    assert "Archivist" in out  # the SOUR record itself survives
    assert "Lucas /Dupont/" in out
    assert "Jean /Dupont/" not in out
    assert parse_gedcom(out).check().valid


SLICE_FAMILY = gedcom(
    "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1890\n1 DEAT\n2 DATE 1 JAN 1960\n"
    "1 FAMS @F1@\n1 SOUR @S1@\n"
    "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1895\n1 DEAT\n2 DATE 1 JAN 1970\n1 FAMS @F1@\n"
    "0 @I3@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1920\n1 DEAT\n2 DATE 1 JAN 1990\n"
    "1 FAMC @F1@\n1 FAMS @F2@\n1 NOTE @N1@\n"
    "0 @I4@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMC @F2@\n"
    "0 @I5@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1925\n1 DEAT\n2 DATE 1 JAN 2000\n1 FAMS @F2@\n"
    "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 CHIL @I3@\n"
    "0 @F2@ FAM\n1 HUSB @I3@\n1 WIFE @I5@\n1 CHIL @I4@\n1 MARR\n2 DATE 1 JAN 1950\n"
    "0 @S1@ SOUR\n1 TITL Old papers\n"
    "0 @N1@ NOTE Family notes\n"
)


def test_subtree_slice_ancestors_purges_orphans_and_stays_valid() -> None:
    out, report = redact_gedcom(SLICE_FAMILY, today=TODAY, root_xref="@I4@", direction="ancestors", max_generations=1)
    assert report["valid"] is True
    assert report["orphans_purged_count"] >= 1
    assert "1 JAN 1890" not in out  # grandparents sliced away
    assert "Old papers" not in out  # unreferenced SOUR record purged
    assert "Lucas /Dupont/" in out  # parent kept
    assert "Marie /Martin/" in out  # parent's spouse kept
    assert out.count("1 NAME Living") == 1  # the root is masked
    assert "MARR" in out  # kept family has no living spouse
    assert parse_gedcom(out).check().valid


def test_subtree_slice_descendants_purges_orphans_and_stays_valid() -> None:
    out, report = redact_gedcom(SLICE_FAMILY, today=TODAY, root_xref="@I1@", direction="descendants")
    assert report["valid"] is True
    assert report["orphans_purged_count"] >= 1
    assert "Marie /Martin/" not in out  # spouses are not descendants
    assert "1 NAME Jean /Dupont/" in out  # deceased root visible (homonym-safe)
    assert "Lucas /Dupont/" in out
    assert out.count("1 NAME Living") == 1
    assert "MARR" in out
    assert parse_gedcom(out).check().valid


def test_subtree_slice_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError):
        redact_gedcom(SLICE_FAMILY, today=TODAY, root_xref="@I4@", direction="sideways")
    with pytest.raises(ValueError):
        redact_gedcom(SLICE_FAMILY, today=TODAY, root_xref="@I4@", max_generations=-1)
    with pytest.raises(ValueError):
        redact_gedcom(SLICE_FAMILY, today=TODAY, root_xref="@F1@")


def test_header_private_fields_stripped_and_xrefs_renumbered() -> None:
    text = (
        "0 HEAD\n1 SOUR stemma\n1 SUBM @U1@\n1 ADDR 12 Rue de Test\n1 EMAIL test@example.test\n"
        "1 PHON +33 1 23 45 67 89\n1 FILE /abs/path/to/tree.ged\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        "0 @U1@ SUBM\n1 NAME Test Submitter\n"
        "0 @I9@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMS @F7@\n"
        "0 @I42@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1980\n1 FAMS @F7@\n"
        "0 @F7@ FAM\n1 HUSB @I9@\n1 WIFE @I42@\n"
        "0 TRLR\n"
    )
    out, report = redact_gedcom(text, today=TODAY)
    assert report["valid"] is True
    for forbidden in ("SUBM", "ADDR", "EMAIL", "PHON", "/abs/path", "example.test", "Test Submitter"):
        assert forbidden not in out
    for stale in ("@I9@", "@I42@", "@F7@", "@U1@"):
        assert stale not in out
    for fresh in ("@I1@", "@I2@", "@F1@"):
        assert fresh in out
    assert out.startswith("0 HEAD\n")
    assert out.endswith("0 TRLR\n")
    assert "\r" not in out
    assert not out.startswith("\ufeff")
    assert "1 CHAR UTF-8" in out
    assert "2 VERS 5.5.1" in out
    assert parse_gedcom(out).check().valid


def test_input_types_reexport_and_report_keys(tmp_path: Path) -> None:
    text = gedcom(
        "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n"
        "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE 1 JAN 1980\n"
    )
    assert redact_from_model is redact_gedcom
    document = parse_gedcom(text)
    path = tmp_path / "tree.ged"
    path.write_text(text, encoding="utf-8", newline="\n")
    for source in (text, text.encode("utf-8"), document, path):
        out, report = redact_gedcom(source, today=TODAY)
        assert report["valid"] is True
        assert "1 NAME Living" in out
        assert "Marie /Martin/" in out
    _, report = redact_gedcom(text, today=TODAY)
    for key in (
        "living_redacted_count",
        "deceased_count",
        "notes_removed_count",
        "media_redacted_count",
        "fam_events_removed_count",
        "asso_removed_count",
        "orphans_purged_count",
    ):
        assert isinstance(report[key], int)
    assert report["valid"] is True
