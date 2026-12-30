"""End-to-end rules-bite tests for the 0.2.0 CLI surface (C5).

Every test invokes the REAL CLI (``stemma.cli.main``) against isolated
synthetic repositories, so the wiring itself — not just the library
functions — is proven to enforce the rules.  Fixtures are synthetic only
(``Jean Dupont``, ``Marie Martin``, ``Lucas Dupont``, ``Commune-Test``,
``example.test``).
"""

from __future__ import annotations

import importlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from stemma.cli import main

VALID_GEDCOM = """0 HEAD
1 SOUR stemma
2 VERS 0.1.0
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1900
2 PLAC Commune-Test
1 DEAT
2 DATE 1 JAN 1980
0 TRLR
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """An isolated synthetic repository with strict 0.2.0 rules enabled."""

    root = tmp_path / "repo"
    for relative in ("data", "sources", "individuals", "research", "staging", "state", "data/exports", "docs"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    (root / "stemma.yaml").write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "gedcom": "data/tree.ged",
                    "sources": "sources",
                    "index": "sources/INDEX.yaml",
                    "staging": "staging",
                    "state": "state",
                    "journal": "JOURNAL.md",
                    "crops": str(tmp_path / "crops"),
                },
                "connectors": {"min_delay_s": 0, "user_agent": "stemma-genealogy/0.1", "portals": {}},
                "gedcom": {"enforce_lf": True, "forbid_bom": True, "living_cutoff_years": 110},
                "registry": {"require_positive_control": True},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "tree.ged").write_text(VALID_GEDCOM, encoding="utf-8", newline="\n")
    (root / "sources" / "INDEX.yaml").write_text("sources: []\n", encoding="utf-8")
    (root / "JOURNAL.md").write_text("# Synthetic journal\n", encoding="utf-8")
    return root


def _run(capsys: pytest.CaptureFixture[str], *args: Any) -> tuple[int, str, str]:
    code = main([str(arg) for arg in args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_json(capsys: pytest.CaptureFixture[str], *args: Any) -> tuple[int, Any]:
    code, out, err = _run(capsys, *args)
    try:
        return code, json.loads(out)
    except json.JSONDecodeError:
        return code, {"_raw": out, "_err": err}


def _ok_json(capsys: pytest.CaptureFixture[str], root: Path, *args: Any) -> Any:
    code, payload = _run_json(capsys, "--root", str(root), *args)
    assert code == 0, payload
    return payload


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


# ---------------------------------------------------------------------------
# 1. registry add --verified-empty gating
# ---------------------------------------------------------------------------


def test_registry_verified_empty_requires_traceable_positive_control(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No positive control at all: blocked.
    code, _out, err = _run(
        capsys, "--root", str(repo), "registry", "add", "--verified-empty", "--portal", "geneanet",
        "--collection", "registres",
    )
    assert code == 2
    assert "positive_control" in err
    # An evidence_ref that resolves to nothing: blocked.
    code, _out, err = _run(
        capsys, "--root", str(repo), "registry", "add", "--verified-empty", "--portal", "geneanet",
        "--collection", "registres", "--query", "Jean Dupont", "--matched", "aucun",
        "--evidence-ref", "pc-missing",
    )
    assert code == 2
    assert "not verifiable" in err
    # Bootstrap a positive control on the same portal/collection via the CLI.
    bootstrapped = _ok_json(
        capsys, repo, "registry", "add", "--id", "pc-1", "--status", "positive_control",
        "--portal", "geneanet", "--collection", "registres", "--reference", "REG-1",
    )
    assert bootstrapped["status"] == "positive_control"
    # Same evidence_ref on a DIFFERENT collection: still blocked.
    code, _out, err = _run(
        capsys, "--root", str(repo), "registry", "add", "--verified-empty", "--portal", "geneanet",
        "--collection", "autre", "--query", "Jean Dupont", "--matched", "aucun", "--evidence-ref", "pc-1",
    )
    assert code == 2
    assert "not verifiable" in err
    # Traceable control on the same portal/collection: accepted.
    accepted = _ok_json(
        capsys, repo, "registry", "add", "--verified-empty", "--portal", "geneanet",
        "--collection", "registres", "--query", "Jean Dupont", "--matched", "aucun", "--evidence-ref", "pc-1",
    )
    assert accepted["verified_empty"] is True
    # A refusal kind always blocks verified_empty, even with a valid control.
    code, _out, err = _run(
        capsys, "--root", str(repo), "registry", "add", "--verified-empty", "--portal", "geneanet",
        "--collection", "registres", "--query", "Jean Dupont", "--matched", "aucun",
        "--evidence-ref", "pc-1", "--refusal-kind", "captcha",
    )
    assert code == 2
    assert "refusal" in err


# ---------------------------------------------------------------------------
# 2./3. archive-policy: recent refusals are informative, statuses are curated
# ---------------------------------------------------------------------------


def test_archive_policy_surfaces_recent_refusals_without_mutating_status(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from stemma.config import StemmaConfig
    from stemma.hitl import record_pause

    cfg = StemmaConfig.load(repo)
    record_pause(
        "geneanet", "search", "https://www.geneanet.org/recherche/", "HTTP 429 rate limited", "slow down",
        config=cfg, refusal_kind="too-many",
    )
    record_pause(
        "geneanet", "search", "https://www.geneanet.org/recherche/", "HTTP 503 backend error", "retry later",
        config=cfg, refusal_kind="error",
    )
    payload = _ok_json(capsys, repo, "archive-policy", "https://www.geneanet.org/recherche/")
    # The recorded 429/503 surface as recent_refusals...
    kinds = {item["refusal_kind"] for item in payload["recent_refusals"]}
    assert {"too-many", "error"} <= kinds
    # ...but policy_status is NEVER mutated by them.
    assert payload["policy_status"] == "human_only"
    assert payload["known"] is True


def test_archive_policy_curated_statuses(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    unknown = _ok_json(capsys, repo, "archive-policy", "example.test")
    assert unknown["policy_status"] == "unknown"
    assert unknown["known"] is False
    human_only = _ok_json(capsys, repo, "archive-policy", "https://www.geneanet.org/recherche/")
    assert human_only["policy_status"] == "human_only"
    locked = _ok_json(capsys, repo, "archive-policy", "familysearch.org")
    assert locked["policy_status"] == "locked"


# ---------------------------------------------------------------------------
# 4. claims flow
# ---------------------------------------------------------------------------


def test_claims_rules_bite(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Dispersed quotes across acts are refused at add time.
    (repo / "far.txt").write_text(
        "Act 1: Jean Dupont." + (" filler" * 30) + " Act 4: Marie Martin.", encoding="utf-8"
    )
    code, _out, err = _run(
        capsys, "--root", str(repo), "claims", "add", "Jean Dupont was born in Commune-Test",
        "--kind", "birth", "--source-id", "S1", "--quote", "Jean Dupont", "--quote", "Marie Martin",
        "--text-path", "far.txt", "--origin", "https://example.test/one", "--max-gap-chars", "10",
    )
    assert code == 2
    assert "not found" in err

    # A quote overlapping an uncertain reading yields unsure_word; proved fails.
    (repo / "unsure.txt").write_text("The reader wrote [?Jean Dupont] in the margin", encoding="utf-8")
    unsure = _ok_json(
        capsys, repo, "claims", "add", "Jean Dupont was born in Commune-Test", "--kind", "birth",
        "--source-id", "S1", "--quote", "[?Jean Dupont]", "--text-path", "unsure.txt",
        "--origin", "https://example.test/one",
    )
    unsure_id = unsure["claim_id"]
    assert unsure["verification"]["status"] == "unsure_word"
    code, _out, err = _run(capsys, "--root", str(repo), "claims", "set", unsure_id, "proved")
    assert code == 2
    assert "uncertain" in err
    code, payload = _run_json(capsys, "--root", str(repo), "claims", "check")
    assert code == 1
    assert payload["valid"] is False

    # kind=parent with a single origin refuses proved without --one-origin-because.
    (repo / "clean.txt").write_text("Jean Dupont and Marie Martin", encoding="utf-8")
    parent = _ok_json(
        capsys, repo, "claims", "add", "Jean Dupont is the father of Marie Martin", "--kind", "parent",
        "--source-id", "P1", "--quote", "Jean Dupont", "--text-path", "clean.txt",
        "--origin", "https://example.test/one",
    )
    parent_id = parent["claim_id"]
    code, _out, err = _run(capsys, "--root", str(repo), "claims", "set", parent_id, "proved")
    assert code == 2
    assert "origins" in err
    proved = _ok_json(
        capsys, repo, "claims", "set", parent_id, "proved",
        "--one-origin-because", "synthetic single-archive explanation",
    )
    assert proved["status"] == "proved"

    # A refuted claim cannot be re-proved via supersedes_source_id alone.
    refuted = _ok_json(
        capsys, repo, "claims", "add", "Marie Martin was born in Commune-Test", "--kind", "birth",
        "--source-id", "R1", "--quote", "Marie Martin", "--text-path", "clean.txt",
        "--origin", "https://example.test/one",
    )
    refuted_id = refuted["claim_id"]
    _ok_json(capsys, repo, "claims", "set", refuted_id, "refuted", "--reason", "synthetic conflict")
    code, _out, err = _run(capsys, "--root", str(repo), "claims", "set", refuted_id, "proved")
    assert code == 2
    assert "reopened" in err
    _ok_json(capsys, repo, "claims", "set", refuted_id, "open", "--reason", "synthetic reopen")
    (repo / "second.txt").write_text("Marie Martin", encoding="utf-8")
    _ok_json(
        capsys, repo, "claims", "add-source", refuted_id, "--source-id", "R2", "--quote", "Marie Martin",
        "--text-path", "second.txt", "--origin", "https://example.test/two", "--supersedes-source-id", "R1",
    )
    code, _out, err = _run(capsys, "--root", str(repo), "claims", "set", refuted_id, "proved")
    assert code == 2
    assert "new non-superseding source" in err
    _ok_json(
        capsys, repo, "claims", "add-source", refuted_id, "--source-id", "R3", "--quote", "Marie Martin",
        "--text-path", "second.txt", "--origin", "https://example.test/three",
    )
    reproved = _ok_json(capsys, repo, "claims", "set", refuted_id, "proved")
    assert reproved["status"] == "proved"

    # review never changes status.
    reviewed = _ok_json(
        capsys, repo, "claims", "review", refuted_id, "--reviewer", "Alice", "--kind", "human",
        "--verdict", "refuted", "--note", "synthetic note",
    )
    assert reviewed["status"] == "proved"
    summary = _ok_json(capsys, repo, "claims", "summary")
    assert summary["total"] == 3
    assert summary["by_status"] == {"open": 1, "proved": 2, "refuted": 0}


# ---------------------------------------------------------------------------
# 5. reading benchmark qualify + language-aware diff + register order
# ---------------------------------------------------------------------------


def _write_crop(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_reading_benchmark_qualify_rules(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    crops = repo / "crops"
    # Fewer than 20 words can never qualify, even with perfect answers.
    items = [
        {"id": f"item-{index}", "truth": f"word{index}", "crop_path": str(_write_crop(crops / f"a{index}.png", b"a"))}
        for index in range(3)
    ]
    input_path = repo / "bench-small.json"
    input_path.write_text(json.dumps(items), encoding="utf-8")
    built = _ok_json(capsys, repo, "reading", "benchmark", "build", "--input", str(input_path))
    assert built["item_count"] == 3
    answers = repo / "answers-small.json"
    answers.write_text(
        json.dumps(
            {
                "reader": "lecteur-test",
                "answers": [
                    {
                        "word_id": item["neutral_id"],
                        "reading": f"word{index}",
                        "how_sure": "certain",
                        "other_readings": [],
                    }
                    for index, item in enumerate(built["items"])
                ],
            }
        ),
        encoding="utf-8",
    )
    code, payload = _run_json(
        capsys, "--root", str(repo), "reading", "benchmark", "qualify", str(answers), "--reader", "lecteur-test"
    )
    assert code == 1
    assert payload["qualified"] is False
    assert any("word_count" in reason for reason in payload["reasons"])

    # 20 words with a single wrong_certain answer: disqualified.
    items = [
        {"id": f"ditem-{index}", "truth": f"mot{index}", "crop_path": str(_write_crop(crops / f"b{index}.png", b"b"))}
        for index in range(20)
    ]
    input_path.write_text(json.dumps(items), encoding="utf-8")
    built = _ok_json(capsys, repo, "reading", "benchmark", "build", "--input", str(input_path))
    assert built["item_count"] == 20
    id_by_source = {item["source_id"]: item["neutral_id"] for item in built["items"]}

    def write_answers(wrong_certain: bool) -> Path:
        path = repo / "answers-20.json"
        path.write_text(
            json.dumps(
                {
                    "reader": "lecteur-test",
                    "answers": [
                        {
                            "word_id": id_by_source[f"ditem-{index}"],
                            "reading": f"mot{index}" if (index < 19 or not wrong_certain) else "faux",
                            "how_sure": "certain",
                            "other_readings": [],
                        }
                        for index in range(20)
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    code, payload = _run_json(
        capsys, "--root", str(repo), "reading", "benchmark", "qualify",
        str(write_answers(wrong_certain=True)), "--reader", "lecteur-test",
    )
    assert code == 1
    assert payload["qualified"] is False
    assert payload["wrong_certain"] == 1
    assert any("wrong_certain" in reason for reason in payload["reasons"])
    # A clean run qualifies and persists; runs lists the persisted runs.
    code, payload = _run_json(
        capsys, "--root", str(repo), "reading", "benchmark", "qualify",
        str(write_answers(wrong_certain=False)), "--reader", "lecteur-test",
    )
    assert code == 0
    assert payload["qualified"] is True
    runs = _ok_json(capsys, repo, "reading", "benchmark", "runs")
    assert isinstance(runs, list) and len(runs) == 3


def test_reading_changes_german_and_order_stdin(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = repo / "before.txt"
    after = repo / "after.txt"
    # German common nouns are capitalized: case changes are not protected.
    before.write_text("das Haus ist alt", encoding="utf-8")
    after.write_text("das Hof ist alt", encoding="utf-8")
    payload = _ok_json(capsys, repo, "reading", "changes", str(before), str(after), "--lang", "de")
    assert payload["ok"] is True
    assert payload["check_capitals"] is False
    assert payload["protected_changes"] == []
    # ...but a digit change is always caught.
    before.write_text("das Haus von 1829", encoding="utf-8")
    after.write_text("das Haus von 1830", encoding="utf-8")
    payload = _ok_json(capsys, repo, "reading", "changes", str(before), str(after), "--lang", "de")
    assert payload["ok"] is False
    reasons = {item["reason"] for change in payload["protected_changes"] for item in change["protected"]}
    assert reasons == {"number_or_date"}

    # reading order accepts - for stdin.
    monkeypatch.setattr(sys, "stdin", io.StringIO("1, 1829-01-01\n2, 1829-02-01\n"))
    payload = _ok_json(capsys, repo, "reading", "order", "-")
    assert payload["ok"] is True
    monkeypatch.setattr(sys, "stdin", io.StringIO("1, 1829-05-01\n2, 1829-02-01\n"))
    payload = _ok_json(capsys, repo, "reading", "order", "-")
    assert payload["ok"] is False
    assert {flag["code"] for flag in payload["flags"]} == {"date_inversion"}


# ---------------------------------------------------------------------------
# 6. identity score / rank
# ---------------------------------------------------------------------------


def _base_record(**overrides: Any) -> dict[str, Any]:
    record = {
        "given": "Jean",
        "surname": "Dupont",
        "born": 1900,
        "birth_place": "Commune-Test",
        "residence": "Commune-Test",
        "father": "Jean Dupont",
        "mother": "Marie Martin",
        "spouse": "Marie Martin",
        "sex": "m",
    }
    record.update(overrides)
    return record


def test_identity_rank_downgrades_tied_homonyms(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = repo / "target.json"
    target.write_text(json.dumps(_base_record()), encoding="utf-8")
    candidates = repo / "candidates.json"
    candidates.write_text(
        json.dumps(
            [
                _base_record(id="C1"),
                _base_record(id="C2"),
                _base_record(id="C3", given="Marie", surname="Martin", sex="f"),
            ]
        ),
        encoding="utf-8",
    )
    payload = _ok_json(capsys, repo, "identity", "rank", str(target), str(candidates))
    assert payload["ambiguous_candidates"] is True
    tied = [item for item in payload["candidates"] if item.get("id") in {"C1", "C2"}]
    assert len(tied) == 2
    assert all(item["verdict"] == "needs_human" for item in tied)
    assert all(item["ambiguous_candidates"] is True for item in tied)
    assert all(item.get("downgraded_from") == "likely_same" for item in tied)


def test_identity_score_gendered_pairs_and_declarative_gap(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record_a = repo / "a.json"
    record_b = repo / "b.json"

    def score(given_a: str, given_b: str) -> Any:
        record_a.write_text(json.dumps({"given": given_a, "surname": "Dupont"}), encoding="utf-8")
        record_b.write_text(json.dumps({"given": given_b, "surname": "Dupont"}), encoding="utf-8")
        return _ok_json(capsys, repo, "identity", "score", str(record_a), str(record_b))

    # Gendered fuzzy pairs are rejected (given component is a conflict).
    for male, female in (
        ("martin", "martine"),
        ("francois", "francoise"),
        ("michel", "michele"),
        ("daniel", "daniele"),
        ("bernard", "bernarde"),
    ):
        payload = score(male, female)
        assert payload["components"]["given"]["points"] == -5, (male, female)
    # Declared equivalents still match.
    payload = score("marie", "maria")
    assert payload["components"]["given"]["points"] == 3

    # A declarative 4-year by_self age gap blocks likely_same without any
    # hard biological exclusion.
    record_a.write_text(json.dumps(_base_record(by_self=True)), encoding="utf-8")
    record_b.write_text(json.dumps(_base_record(born=1904, by_self=True)), encoding="utf-8")
    payload = _ok_json(capsys, repo, "identity", "score", str(record_a), str(record_b))
    assert payload["verdict"] == "needs_human"
    assert payload["blocks_likely_same"] is True
    assert payload["hard_conflicts"] == []
    assert payload["components"]["born"]["age_gap"] == 4
    assert payload["components"]["born"]["declarative_age_gap"] is True


# ---------------------------------------------------------------------------
# 7. gedcom-redact end to end
# ---------------------------------------------------------------------------

REDACT_HEAD = "0 HEAD\n1 SOUR stemma\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
REDACT_BODY = (
    "0 @I1@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1895\n1 DEAT\n2 DATE 1 JAN 1972\n1 FAMS @F1@\n"
    "1 ASSO @I5@\n2 RELA godfather\n"
    "1 OBJE\n2 FILE 2024_Jean_Dupont_photo.jpg\n2 TITL Photo of Jean Dupont\n"
    "0 @I2@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1900\n1 DEAT\n2 DATE BEF 2026\n1 FAMS @F1@\n"
    "0 @I3@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1920\n1 DEAT\n2 DATE 1 JAN 1990\n"
    "1 FAMC @F1@\n1 FAMS @F2@\n1 NOTE Jean was born in Commune-Test\n"
    "0 @I4@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 1925\n1 DEAT\n2 DATE BET 2020 AND 2026\n1 FAMS @F2@\n"
    "0 @I5@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1998\n1 FAMC @F2@\n1 FAMS @F3@\n1 ASSO @I6@\n"
    "1 OBJE\n2 FILE 2025_Jean_Dupont.jpg\n"
    "0 @I6@ INDI\n1 NAME Lucas /Dupont/\n1 BIRT\n2 DATE 1 JAN 1999\n1 FAMS @F3@\n1 ASSO @I5@\n2 RELA friend\n"
    "0 @I7@ INDI\n1 NAME Marie /Martin/\n1 BIRT\n2 DATE 1 JAN 2021\n1 FAMC @F3@\n"
    "0 @I8@ INDI\n1 NAME Henri /Dupont/\n1 FAMS @F4@\n"
    "0 @I9@ INDI\n1 NAME Paula /Dupont/\n1 FAMC @F4@\n1 FAMS @F5@\n"
    "0 @I10@ INDI\n1 NAME Jean /Dupont/\n1 BIRT\n2 DATE 1 JAN 1936\n1 FAMC @F5@\n"
    "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 CHIL @I3@\n1 MARR\n2 DATE 1 JAN 1920\n"
    "0 @F2@ FAM\n1 HUSB @I3@\n1 WIFE @I4@\n1 CHIL @I5@\n1 MARR\n2 DATE 1 JAN 1950\n"
    "1 NOTE Marie was born in Commune-Test\n"
    "0 @F3@ FAM\n1 HUSB @I5@\n1 WIFE @I6@\n1 CHIL @I7@\n1 MARR\n2 DATE 1 JAN 2020\n2 PLAC Commune-Test\n"
    "0 @F4@ FAM\n1 HUSB @I8@\n1 CHIL @I9@\n"
    "0 @F5@ FAM\n1 HUSB @I9@\n1 CHIL @I10@\n"
    "0 @N1@ NOTE About Jean\n1 CONT Dupont of Commune-Test\n"
    "0 @S1@ SOUR\n1 TITL Old papers\n"
)


def test_gedcom_redact_masks_living_and_keeps_deceased(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = repo / "tree-full.ged"
    source.write_text(REDACT_HEAD + REDACT_BODY + "0 TRLR\n", encoding="utf-8", newline="\n")
    output = repo / "redacted.ged"
    code, out, _err = _run(
        capsys, "--root", str(repo), "gedcom-redact", str(source), "--output", str(output), "--today", "2026-01-15"
    )
    assert code == 0
    report = json.loads(out)
    # The printed report never leaks private redacted names.
    for name in ("Jean", "Marie", "Lucas", "Paula", "Henri", "Dupont", "Martin"):
        assert name not in out
    assert report["valid"] is True
    assert report["living_redacted_count"] == 6
    assert report["deceased_count"] == 4
    assert report["notes_removed_count"] >= 1
    assert report["media_redacted_count"] >= 1
    assert report["fam_events_removed_count"] >= 1
    assert report["asso_removed_count"] >= 1

    text = output.read_text(encoding="utf-8")
    assert "\r" not in text
    # Living people are masked: recent MARR, living ASSO, living OBJE/FILE,
    # top-level @N1@ NOTE and inline family note, DEAT BET 2020 AND 2026.
    assert text.count("1 NAME Living") == 6
    assert "1 JAN 2020" not in text  # recent family MARR removed
    assert "1 JAN 1950" not in text  # MARR of a family with a living spouse removed
    assert "ASSO" not in text
    assert "2024_Jean_Dupont_photo.jpg" not in text
    assert "2025_Jean_Dupont.jpg" not in text
    assert "redacted_media_" in text
    assert "About Jean" not in text  # top-level @N1@ NOTE removed
    assert "Jean was born in Commune-Test" not in text  # inline note removed
    assert "Marie was born in Commune-Test" not in text  # inline family note removed
    assert "BET 2020" not in text  # unconfirmed death interval stays masked
    assert "1 JAN 1998" not in text
    assert "1 JAN 1936" not in text
    # Deceased people stay visible: homonym Jean Dupont, DEAT BEF 2026, and
    # the grandparent of the 90-year-old grandchild (born 1936).
    assert "1 NAME Jean /Dupont/" in text
    assert "1 NAME Marie /Martin/" in text
    assert "1 NAME Lucas /Dupont/" in text
    assert "1 NAME Henri /Dupont/" in text  # grandparent visible via propagation
    assert "BEF 2026" in text
    assert "1 JAN 1895" in text and "1 JAN 1972" in text
    assert "1 JAN 1920" in text  # MARR of an all-deceased family is kept
    assert "Old papers" in text  # unreferenced SOUR kept without a slice

    # The output passes the strict gedcom-check.
    code, _out, _err = _run(capsys, "--root", str(repo), "gedcom-check", str(output))
    assert code == 0

    # Subtree slice purges orphans and stays valid.
    sliced = repo / "redacted-slice.ged"
    code, out, _err = _run(
        capsys, "--root", str(repo), "gedcom-redact", str(source), "--output", str(sliced),
        "--today", "2026-01-15", "--root-xref", "@I5@", "--direction", "ancestors", "--max-generations", "1",
    )
    assert code == 0
    slice_report = json.loads(out)
    assert slice_report["valid"] is True
    assert slice_report["orphans_purged_count"] >= 1
    slice_text = sliced.read_text(encoding="utf-8")
    assert "Old papers" not in slice_text  # unreferenced SOUR purged on slice
    assert "1 JAN 1895" not in slice_text  # grandparents sliced away
    assert "1 NAME Lucas /Dupont/" in slice_text  # deceased parent kept
    assert slice_text.count("1 NAME Living") == 2
    code, _out, _err = _run(capsys, "--root", str(repo), "gedcom-check", str(sliced))
    assert code == 0


# ---------------------------------------------------------------------------
# 8. audit-staged / living allow end to end (real Git index)
# ---------------------------------------------------------------------------

LIVING_TREE_GEDCOM = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 BIRT
2 DATE 1 JAN 1998
0 @I2@ INDI
1 NAME Lucas /Dupont/
1 BIRT
2 DATE 1 JAN 1999
0 TRLR
"""


def test_audit_staged_blocks_and_living_allow_exempts(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Populate the living registry through the CLI itself.
    tree = repo / "living-tree.ged"
    tree.write_text(LIVING_TREE_GEDCOM, encoding="utf-8", newline="\n")
    result = _ok_json(capsys, repo, "living", "from-tree", str(tree), "--write")
    assert result["written"] is True
    assert result["count"] == 2

    _git(repo, "init", "-q")

    # (a) The living state files are hard-blocked when staged.
    (repo / "living_people.json").write_text(
        (repo / "state" / "living_people.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (repo / "living_allowlist.json").write_text("[]\n", encoding="utf-8")
    _git(repo, "add", "living_people.json", "living_allowlist.json")
    code, payload = _run_json(capsys, "--root", str(repo), "audit-staged")
    assert code == 1
    assert payload["valid"] is False
    blocked = {item["path"]: item["reason"] for item in payload["blocked"]}
    assert blocked["living_people.json"] == "living_state_file"
    assert blocked["living_allowlist.json"] == "living_state_file"
    _git(repo, "reset", "-q", "--", "living_people.json", "living_allowlist.json")
    (repo / "living_people.json").unlink()
    (repo / "living_allowlist.json").unlink()

    # (b) A staged blob diverging from the working tree is still scanned
    # (git show :path), including a name wrapped across a newline.
    notes = repo / "docs" / "notes.md"
    notes.write_text("Jean\nDupont was born in Commune-Test.\n", encoding="utf-8")
    _git(repo, "add", "docs/notes.md")
    notes.write_text("all clean now\n", encoding="utf-8")  # working tree cleaned after staging
    code, payload = _run_json(capsys, "--root", str(repo), "audit-staged")
    assert code == 1
    assert payload["valid"] is False
    flagged = [error for error in payload["errors"] if error["code"] == "living_person_match"]
    assert [error["path"] for error in flagged] == ["docs/notes.md"]
    match = flagged[0]
    assert match["masked_match"] == "J... D..."
    assert "Jean" not in json.dumps(match)
    assert "Dupont" not in json.dumps(match)

    # (c) The match is exempted via stemma living allow (path, snippet_hash).
    _ok_json(
        capsys, repo, "living", "allow", "docs/notes.md", "--snippet-hash", match["snippet_hash"],
        "--masked-match", match["masked_match"], "--reason", "Synthetic documentation excerpt approved.",
    )
    code, payload = _run_json(capsys, "--root", str(repo), "audit-staged")
    assert code == 0
    assert payload["valid"] is True

    # (d) A living name inside a binary filename blocks the audit.
    _git(repo, "reset", "-q", "--", "docs/notes.md")
    binary = repo / "sources" / "2025_Lucas_Dupont.jpg"
    binary.write_bytes(b"\xff\xd8\xff\x00binary")
    _git(repo, "add", "sources/2025_Lucas_Dupont.jpg")
    code, payload = _run_json(capsys, "--root", str(repo), "audit-staged")
    assert code == 1
    flagged = [error for error in payload["errors"] if error["code"] == "living_person_match"]
    assert [error["path"] for error in flagged] == ["sources/2025_Lucas_Dupont.jpg"]
    assert flagged[0]["masked_match"] == "L... D..."
    _ok_json(
        capsys, repo, "living", "allow", "sources/2025_Lucas_Dupont.jpg",
        "--snippet-hash", flagged[0]["snippet_hash"], "--masked-match", flagged[0]["masked_match"],
        "--reason", "Synthetic binary fixture approved.",
    )
    code, payload = _run_json(capsys, "--root", str(repo), "audit-staged")
    assert code == 0
    assert payload["valid"] is True

    # (e) living allow refuses a reason containing a living name.
    code, _out, err = _run(
        capsys, "--root", str(repo), "living", "allow", "docs/other.md", "--snippet-hash", "abc123",
        "--masked-match", "J... D...", "--reason", "Approved for Jean Dupont",
    )
    assert code == 2
    assert "living person" in err

    # (f) living scan exits 1 on unexempted matches, 0 after exemption.
    leak = repo / "docs" / "leak.md"
    leak.write_text("Lucas Dupont was here.\n", encoding="utf-8")
    code, payload = _run_json(capsys, "--root", str(repo), "living", "scan", "docs/leak.md")
    assert code == 1
    assert payload["valid"] is False
    scan_match = payload["content_matches"][0]
    _ok_json(
        capsys, repo, "living", "allow", "docs/leak.md", "--snippet-hash", scan_match["snippet_hash"],
        "--masked-match", scan_match["masked_match"], "--reason", "Synthetic scan fixture approved.",
    )
    code, payload = _run_json(capsys, "--root", str(repo), "living", "scan", "docs/leak.md")
    assert code == 0
    assert payload["valid"] is True


# ---------------------------------------------------------------------------
# 9. text-check
# ---------------------------------------------------------------------------


def test_text_check_flags_dangerous_chars_and_encodings(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    dangerous = repo / "dangerous.txt"
    dangerous.write_text("invisible \u200b tag \U000e0041 bidi \u202e end", encoding="utf-8")
    code, payload = _run_json(capsys, "--root", str(repo), "text-check", str(dangerous), "--json")
    assert code == 1
    assert payload["safe"] is False
    assert {"invisible_cf", "unicode_tags", "bidi_override"} <= set(payload["flags"])

    encoded = repo / "encoded.txt"
    encoded.write_text("dash &#x202E; and percent %E2%80%AE inside", encoding="utf-8")
    code, payload = _run_json(capsys, "--root", str(repo), "text-check", str(encoded), "--json")
    assert code == 1
    assert payload["safe"] is False
    kinds = {finding["kind"] for finding in payload["findings"]}
    assert kinds == {"html_entity", "percent_encoding"}

    clean = repo / "clean.txt"
    clean.write_text("normal %20 space %C3%A9 accent &amp; entity &#233; ok", encoding="utf-8")
    code, payload = _run_json(capsys, "--root", str(repo), "text-check", str(clean), "--json")
    assert code == 0
    assert payload["safe"] is True

    # Stdin via "-", with the human-readable (non-JSON) output mode.
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad \u202e stdin"))
    code, out, _err = _run(capsys, "--root", str(repo), "text-check", "-")
    assert code == 1
    assert "safe: false" in out
    monkeypatch.setattr(sys, "stdin", io.StringIO("plain text"))
    code, out, _err = _run(capsys, "--root", str(repo), "text-check", "-")
    assert code == 0
    assert "safe: true" in out


# ---------------------------------------------------------------------------
# 10. core-only isolation
# ---------------------------------------------------------------------------


def test_core_only_import_isolation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "mcp", None)
    # Core modules import cleanly with the optional extras blocked.
    for module in ("stemma", "stemma.cli", "stemma.server", "stemma.imaging"):
        importlib.import_module(module)
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    capsys.readouterr()
    # The vision preset fails with a clean ImagingError, not an ImportError.
    from stemma.imaging import ImagingError, prepare_image

    image_module = pytest.importorskip("PIL.Image")
    image = image_module.new("RGB", (8, 8), "white")
    with pytest.raises(ImagingError):
        prepare_image(image, preset="manuscript_irongall")
