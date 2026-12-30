"""Tests for stemma.living and the phase2 living-person audit (C4b).

Synthetic fixtures only: Jean Dupont, Marie Martin, Lucas Dupont,
Commune-Test, example.test.  The regression canary lives here in pytest —
no ``state/living_canary.json`` file is ever created at runtime.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
from datetime import date
from pathlib import Path

import pytest

from stemma import living
from stemma.phase2 import audit_staged

ENTRIES = [
    {"given": "Jean", "surname": "Dupont", "full_name": "Jean Dupont", "masked": "J... D..."},
    {"given": "Marie", "surname": "Martin", "full_name": "Marie Martin", "masked": "M... M..."},
    {"given": "Lucas", "surname": "Dupont", "full_name": "Lucas Dupont", "masked": "L... D..."},
]

GRANDPARENT_GEDCOM = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 FAMS @F1@
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 FAMS @F1@
0 @I3@ INDI
1 NAME Paul /Dupont/
1 SEX M
1 FAMC @F1@
1 FAMS @F2@
0 @I4@ INDI
1 NAME Léa /Martin/
1 SEX F
1 FAMS @F2@
0 @I5@ INDI
1 NAME Lucas /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1935
1 FAMC @F2@
0 @F1@ FAM
1 HUSB @I1@
1 WIFE @I2@
1 CHIL @I3@
0 @F2@ FAM
1 HUSB @I3@
1 WIFE @I4@
1 CHIL @I5@
0 TRLR
"""

PARAGRAPH = (
    "Jean Dupont was born in Commune-Test and later moved to example.test "
    "with his family and many friends in the village."
)


def _git(root: Path, *args: str) -> None:
    completed = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr


# ---------------------------------------------------------------------------
# Regression canary: plaintext, wrapped, accented, and encoded names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Jean Dupont",  # plaintext
        "Jean\nDupont",  # newline-wrapped
        "Jean\n    Dupont",  # 80-col Markdown wrap with indentation
        "Jéan Dupont",  # accented given name
        "Jean Dúpont",  # accented surname
        "JEAN DUPONT",  # case-insensitive
        "Dupont Jean",  # either order
        "Jean de Dupont",  # particle-insensitive
        "Jean%20Dupont",  # %XX-encoded space
        "J%C3%A9an%20Dupont",  # %XX-encoded accent + space (UTF-8 bytes)
        "Jean\\u0020Dupont",  # \uXXXX-encoded space (literal backslash)
        "J\\u00e9an Dupont",  # \uXXXX-encoded accent
        "Mr. Jean Dupont, born in Commune-Test.",  # surrounding punctuation
    ],
)
def test_canary_scan_text_for_living_catches_every_encoding(text: str) -> None:
    matches = living.scan_text_for_living(text, ENTRIES)
    assert matches, f"canary failed to detect a living name in {text!r}"
    assert any(match["masked_match"] == "J... D..." for match in matches)
    for match in matches:
        # never expose plaintext by default
        assert "name" not in match
        assert "Jean" not in json.dumps(match)
        assert "Dupont" not in json.dumps(match)


def test_canary_creates_no_runtime_canary_file(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    living.scan_text_for_living("Jean Dupont", living.load_living_list(config=config))
    assert not (config.state_path / "living_canary.json").exists()


def test_scan_text_for_living_requires_given_and_surname_together() -> None:
    assert living.scan_text_for_living("Dupont was here", ENTRIES) == []
    assert living.scan_text_for_living("Jean was here", ENTRIES) == []
    assert living.scan_text_for_living("Jean Martin", ENTRIES) == []  # wrong pairing


def test_scan_text_for_living_window_is_four_words() -> None:
    assert living.scan_text_for_living("Jean a b Dupont", ENTRIES)  # indices 0..3
    assert living.scan_text_for_living("Jean a b c Dupont", ENTRIES) == []  # 5 words apart


def test_scan_text_for_living_offsets_and_show_flag() -> None:
    text = "Bob met Jean Dupont yesterday."
    matches = living.scan_text_for_living(text, ENTRIES)
    assert len(matches) == 1
    assert text[matches[0]["start"] : matches[0]["end"]] == "Jean Dupont"
    shown = living.scan_text_for_living(text, ENTRIES, show=True)
    assert shown[0]["name"] == "Jean Dupont"


def test_scan_text_for_living_include_initials() -> None:
    assert living.scan_text_for_living("J. Dupont", ENTRIES) == []
    assert living.scan_text_for_living("J. Dupont", ENTRIES, include_initials=True)


# ---------------------------------------------------------------------------
# mask_name / snippet_hash
# ---------------------------------------------------------------------------


def test_mask_name_never_exposes_full_name() -> None:
    assert living.mask_name("Jean", "Dupont") == "J... D..."
    assert living.mask_name("Marie", "Martin") == "M... M..."
    assert "Jean" not in living.mask_name("Jean", "Dupont")


def test_snippet_hash_normalization() -> None:
    assert living.snippet_hash("  Jean   Dupont\n") == living.snippet_hash("jean dupont")
    assert living.snippet_hash("Jéan Dupont") == living.snippet_hash("Jean Dupont")
    assert living.snippet_hash("«Jean Dupont»") == living.snippet_hash("Jean Dupont")
    assert living.snippet_hash("Jean Dupont") != living.snippet_hash("Jean Duponts")


def test_match_snippet_hash_stable_across_rewrap_and_distant_edit() -> None:
    edited = PARAGRAPH.replace("example.test with", "example.test, with")  # comma edit, word ~10
    wrapped = textwrap.fill(edited, width=80, break_on_hyphens=False)
    assert "\n" in wrapped
    hashes = set()
    for text in (PARAGRAPH, edited, wrapped):
        matches = living.scan_text_for_living(text, ENTRIES)
        assert len(matches) == 1
        hashes.add(matches[0]["snippet_hash"])
    assert len(hashes) == 1
    # fail-closed: an edit INSIDE the snippet window changes the hash
    inside = PARAGRAPH.replace("born in", "born, in")
    close = living.scan_text_for_living(inside, ENTRIES)
    assert len(close) == 1
    assert close[0]["snippet_hash"] not in hashes


# ---------------------------------------------------------------------------
# Registry persistence
# ---------------------------------------------------------------------------


def test_living_list_roundtrip_and_dedup(tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert living.load_living_list(state_dir=state) == []
    entry = living.add_living_person("Jean Dupont", state_dir=state)
    assert entry["masked"] == "J... D..."
    assert living.add_living_person("Jean Dupont", state_dir=state) == entry  # deduplicated
    living.add_living_person("Marie Martin", state_dir=state)
    names = {item["full_name"] for item in living.load_living_list(state_dir=state)}
    assert names == {"Jean Dupont", "Marie Martin"}
    assert (state / living.LIVING_FILE).is_file()


# ---------------------------------------------------------------------------
# from_tree reuses gedcom_redact.classify_living_status
# ---------------------------------------------------------------------------


def test_from_tree_propagation_grandparent_not_living(tmp_path: Path) -> None:
    ged = tmp_path / "tree.ged"
    ged.write_text(GRANDPARENT_GEDCOM, encoding="utf-8", newline="\n")
    state = tmp_path / "state"
    result = living.from_tree(ged, write=True, state_dir=state, today=date(2025, 6, 1))
    full_names = {entry["full_name"] for entry in living.load_living_list(state_dir=state)}
    # The grandparent has no dates of his own; fixed-point propagation through
    # the grandchild born in 1935 bounds him to 1935-12-12 = 1911 <= 2025-110.
    assert "Jean Dupont" not in full_names
    assert "Marie Martin" not in full_names
    # The 90-year-old grandchild and his parents are still living.
    assert {"Paul Dupont", "Léa Martin", "Lucas Dupont"} <= full_names
    assert result["count"] == 3
    assert result["written"] is True
    assert result["path"] == str(state / living.LIVING_FILE)
    # the returned list is masked only
    assert all(set(person) == {"xref", "masked"} for person in result["people"])
    assert "Jean" not in json.dumps(result["people"])
    assert "Dupont" not in json.dumps(result["people"])


def test_from_tree_calls_gedcom_redact_classify_living_status(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[tuple, dict]] = []
    original = living.gedcom_redact.classify_living_status

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(living.gedcom_redact, "classify_living_status", spy)
    ged = tmp_path / "tree.ged"
    ged.write_text(GRANDPARENT_GEDCOM, encoding="utf-8", newline="\n")
    living.from_tree(ged, state_dir=tmp_path / "state", today=date(2025, 6, 1))
    assert calls, "from_tree must reuse gedcom_redact.classify_living_status directly"


def test_from_tree_without_write_persists_nothing(tmp_path: Path) -> None:
    ged = tmp_path / "tree.ged"
    ged.write_text(GRANDPARENT_GEDCOM, encoding="utf-8", newline="\n")
    state = tmp_path / "state"
    result = living.from_tree(ged, state_dir=state, today=date(2025, 6, 1))
    assert result["written"] is False
    assert "entries" not in result
    assert not (state / living.LIVING_FILE).exists()
    assert living.load_living_list(state_dir=state) == []


# ---------------------------------------------------------------------------
# Path-name and combined scanning
# ---------------------------------------------------------------------------


def test_scan_path_names_separators_and_allowlist() -> None:
    paths = [
        "sources/2025_Lucas_Dupont.jpg",
        "docs/marie-martin.pdf",
        "data/jean_dupont.ged",
        "sources/clean.jpg",
    ]
    matches = living.scan_path_names(paths, ENTRIES)
    assert {match["path"] for match in matches} == {
        "sources/2025_Lucas_Dupont.jpg",
        "docs/marie-martin.pdf",
        "data/jean_dupont.ged",
    }
    for match in matches:
        assert "name" not in match
    target = next(match for match in matches if match["path"] == "docs/marie-martin.pdf")
    allowlist = [{"path": target["path"], "normalized_snippet_hash": target["snippet_hash"]}]
    remaining = living.scan_path_names(paths, ENTRIES, allowlist=allowlist)
    assert {match["path"] for match in remaining} == {"sources/2025_Lucas_Dupont.jpg", "data/jean_dupont.ged"}


def test_scan_paths_combines_name_and_content_scans(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    living.add_living_person("Marie Martin", config=config)
    docs = config.root / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "notes.md").write_text("Jean Dupont was born in Commune-Test.\n", encoding="utf-8")
    (docs / "clean.md").write_text("nothing here\n", encoding="utf-8")
    binary = config.root / "sources" / "marie_martin.pdf"
    binary.write_bytes(b"%PDF\x00\x01binary")
    result = living.scan_paths(["docs/notes.md", "docs/clean.md", "sources/marie_martin.pdf"], config=config)
    assert result["living_count"] == 2
    assert result["files_scanned"] == 2  # the binary PDF is name-scanned only
    assert {match["path"] for match in result["content_matches"]} == {"docs/notes.md"}
    assert {match["path"] for match in result["path_matches"]} == {"sources/marie_martin.pdf"}
    assert result["valid"] is False


# ---------------------------------------------------------------------------
# audit_staged: hard blocks
# ---------------------------------------------------------------------------


def test_audit_staged_hard_blocks_living_state_files(config) -> None:
    report = audit_staged(
        config,
        ["data/living_people.json", "docs/Living_AllowList.JSON", "state/living_people.json"],
    )
    assert report["valid"] is False
    blocked = {item["path"]: item["reason"] for item in report["blocked"]}
    assert blocked["data/living_people.json"] == "living_state_file"
    assert blocked["docs/Living_AllowList.JSON"] == "living_state_file"  # case-insensitive
    assert blocked["state/living_people.json"] == "living_state_file"


# ---------------------------------------------------------------------------
# audit_staged: blob reading (blob_reader unit-test path)
# ---------------------------------------------------------------------------


def test_audit_staged_blob_reader_scans_blob_not_worktree(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    docs = config.root / "docs"
    docs.mkdir(exist_ok=True)
    notes = docs / "notes.md"
    notes.write_text("all clean now\n", encoding="utf-8")  # clean working tree
    dirty = audit_staged(config, ["docs/notes.md"], blob_reader=lambda raw: b"Jean Dupont in the blob\n")
    assert dirty["valid"] is False  # detected from the staged blob
    err = next(error for error in dirty["errors"] if error["code"] == "living_person_match")
    assert err["path"] == "docs/notes.md"
    assert err["masked_match"] == "J... D..."
    assert err["snippet_hash"]
    assert "stemma living allow" in err["remedy"]
    assert "Jean" not in json.dumps(err)
    assert "Dupont" not in json.dumps(err)
    notes.write_text("Jean Dupont in the working tree\n", encoding="utf-8")  # dirty working tree
    clean = audit_staged(config, ["docs/notes.md"], blob_reader=lambda raw: b"all clean\n")
    assert clean["valid"] is True, clean["errors"]  # working tree content ignored


# ---------------------------------------------------------------------------
# audit_staged: real temporary Git repo
# ---------------------------------------------------------------------------


def test_audit_staged_real_git_index_reads_staged_blobs(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    root = config.root
    _git(root, "init", "-q")
    docs = root / "docs"
    docs.mkdir(exist_ok=True)
    notes = docs / "notes.md"
    # Stage a blob mentioning a living person, then clean the working tree.
    notes.write_text("Jean Dupont was born in Commune-Test.\n", encoding="utf-8")
    _git(root, "add", "docs/notes.md")
    notes.write_text("all clean now\n", encoding="utf-8")
    report = audit_staged(config)  # staged_paths=None -> real Git index
    assert report["valid"] is False
    flagged = [error for error in report["errors"] if error["code"] == "living_person_match"]
    assert [error["path"] for error in flagged] == ["docs/notes.md"]
    # Stage a clean blob, then put the name back in the working tree only.
    notes.write_text("all clean now\n", encoding="utf-8")
    _git(root, "add", "docs/notes.md")
    notes.write_text("Jean Dupont in the working tree only\n", encoding="utf-8")
    clean = audit_staged(config)
    assert clean["valid"] is True, clean["errors"]


# ---------------------------------------------------------------------------
# audit_staged: living scan scope
# ---------------------------------------------------------------------------


def test_audit_staged_detects_living_name_in_binary_filename(config) -> None:
    living.add_living_person("Lucas Dupont", config=config)
    (config.root / "sources" / "2025_Lucas_Dupont.jpg").write_bytes(b"\xff\xd8\xff\x00binary")
    report = audit_staged(config, ["sources/2025_Lucas_Dupont.jpg"])
    assert report["valid"] is False
    err = next(error for error in report["errors"] if error["code"] == "living_person_match")
    assert err["path"] == "sources/2025_Lucas_Dupont.jpg"
    assert err["masked_match"] == "L... D..."
    # the path itself is the offending string; every other field stays masked
    assert "Lucas" not in json.dumps({key: value for key, value in err.items() if key != "path"})
    assert "Dupont" not in json.dumps({key: value for key, value in err.items() if key != "path"})


def test_audit_staged_scans_docs_but_skips_tests(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    (config.root / "docs").mkdir(exist_ok=True)
    (config.root / "tests").mkdir(exist_ok=True)
    (config.root / "docs" / "notes.md").write_text("Jean Dupont was here.\n", encoding="utf-8")
    (config.root / "tests" / "fixture.md").write_text("Jean Dupont was here.\n", encoding="utf-8")
    report = audit_staged(config, ["docs/notes.md", "tests/fixture.md"])
    flagged = {error["path"] for error in report["errors"] if error["code"] == "living_person_match"}
    assert flagged == {"docs/notes.md"}  # docs/ is scanned, tests/ is skipped


# ---------------------------------------------------------------------------
# add_allowlist_entry
# ---------------------------------------------------------------------------


def test_add_allowlist_entry_exempts_match_stable_across_edits(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    entries = living.load_living_list(config=config)
    docs = config.root / "docs"
    docs.mkdir(exist_ok=True)
    notes = docs / "notes.md"
    notes.write_text(PARAGRAPH + "\n", encoding="utf-8")
    matches = living.scan_content("docs/notes.md", PARAGRAPH, entries)
    assert len(matches) == 1
    match = matches[0]
    record = living.add_allowlist_entry(
        "docs/notes.md",
        match["snippet_hash"],
        match["masked_match"],
        "Synthetic documentation excerpt approved for testing.",
        config=config,
    )
    assert record["path"] == "docs/notes.md"
    assert set(record) == {"path", "normalized_snippet_hash", "masked_match", "reason", "approved_at"}
    # the persisted allowlist never stores plaintext living names
    raw = (config.state_path / living.ALLOWLIST_FILE).read_text(encoding="utf-8")
    assert "Jean" not in raw
    assert "Dupont" not in raw
    allowlist = living.load_allowlist(config=config)
    # re-wrapped at 80 columns + comma edit elsewhere in the paragraph
    edited = PARAGRAPH.replace("example.test with", "example.test, with")
    wrapped = textwrap.fill(edited, width=80, break_on_hyphens=False)
    assert "\n" in wrapped
    notes.write_text(wrapped + "\n", encoding="utf-8")
    remaining = living.scan_content("docs/notes.md", wrapped, entries, allowlist=allowlist)
    assert remaining == []
    report = audit_staged(config, ["docs/notes.md"])
    assert report["valid"] is True, report["errors"]
    # fail-closed: an edit inside the snippet window invalidates the exemption
    inside = PARAGRAPH.replace("born in", "born, in")
    close = living.scan_content("docs/notes.md", inside, entries, allowlist=allowlist)
    assert len(close) == 1


def test_add_allowlist_entry_rejects_reason_with_living_name(config) -> None:
    living.add_living_person("Jean Dupont", config=config)
    with pytest.raises(ValueError, match="Allowlist reason must not contain a living person's name"):
        living.add_allowlist_entry("docs/notes.md", "abc123", "J... D...", "Approved for Jean Dupont", config=config)
    # encoded forms are caught too (escapes are decoded before scanning)
    with pytest.raises(ValueError):
        living.add_allowlist_entry("docs/notes.md", "abc123", "J... D...", "Approved for Jean%20Dupont", config=config)
    with pytest.raises(ValueError):
        living.add_allowlist_entry(
            "docs/notes.md", "abc123", "J... D...", "Approved for Jean\\u0020Dupont", config=config
        )
    assert living.load_allowlist(config=config) == []  # nothing persisted
