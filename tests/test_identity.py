from __future__ import annotations

import pytest

from stemma.identity import (
    compare_given,
    damerau_levenshtein,
    normalize_given,
    normalize_surname,
    normalized_similarity,
    rank_candidates,
    score_identity,
)


@pytest.mark.parametrize(
    ("male", "female"),
    [
        ("martin", "martine"),
        ("francois", "francoise"),
        ("augustin", "augustine"),
        ("justin", "justine"),
        ("michel", "michele"),
        ("daniel", "daniele"),
        ("bernard", "bernarde"),
    ],
)
def test_gendered_suffix_guard_rejects_fuzzy_match(male: str, female: str) -> None:
    assert compare_given(male, female) == 0.0
    assert compare_given(female, male) == 0.0


def test_declared_equivalents_and_multi_forms_are_full_matches() -> None:
    assert compare_given("marie", "maria") == 1.0
    assert compare_given("jean", "johannes") == 1.0
    assert compare_given("martin|jean", "johannes") == 1.0
    assert compare_given("marie|martine", "maria") == 1.0


def test_surname_archive_folding_does_not_leak_into_given_names() -> None:
    assert normalize_surname("Lefevre") == normalize_surname("Lefebvre")
    assert normalize_surname("Becker") == normalize_surname("Beker")
    assert normalize_surname("De la Becker") == normalize_surname("Beker")
    assert normalize_surname("McDonald") == normalize_surname("MacDonald")
    assert normalize_surname("Hansen") == normalize_surname("Hansson")
    assert normalize_surname("Hans") == normalize_surname("Hansen")
    assert normalize_given("Martine") == "martine"
    assert normalize_given("Anna") == "anna"
    assert normalize_given("Jean|Johannes") == "jean|johannes"
    assert normalize_given("Jean") != normalize_given("Jeanne")


def test_damerau_levenshtein_is_symmetric_and_normalized() -> None:
    assert damerau_levenshtein("Jean", "Jena") == 1
    assert damerau_levenshtein("CA", "ABC") == 2
    assert damerau_levenshtein("abcd", "abxd") == damerau_levenshtein("abxd", "abcd")
    assert normalized_similarity("abcd", "abxd") == pytest.approx(0.75)
    assert normalized_similarity("", "") == 1.0


def _base_record(**overrides):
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


def test_declarative_by_self_age_gap_is_penalty_not_hard_impossibility() -> None:
    result = score_identity(_base_record(by_self=True), _base_record(born=1904, by_self=True))
    assert result["components"]["born"]["points"] == -5
    assert result["blocks_likely_same"] is True
    assert result["hard_conflicts"] == []
    assert result["verdict"] == "needs_human"


def test_opposite_sex_is_a_hard_impossibility() -> None:
    result = score_identity(_base_record(), _base_record(sex="f"))
    assert result["verdict"] == "likely_different"
    assert "opposite_sex" in result["hard_conflicts"]


def test_parent_younger_than_twelve_at_child_birth_is_hard_impossibility() -> None:
    result = score_identity(
        {"born": 1900, "child_born": 1911},
        {"given": "Marie", "surname": "Martin"},
    )
    assert result["verdict"] == "likely_different"
    assert "parent_younger_than_12" in result["hard_conflicts"]
    exactly_twelve = score_identity(
        {"born": 1900, "child_born": 1912},
        {"given": "Marie", "surname": "Martin"},
    )
    assert "parent_younger_than_12" not in exactly_twelve["hard_conflicts"]


def test_active_event_after_proven_death_is_hard_impossibility() -> None:
    result = score_identity({"died": 1900, "event_year": 1901}, {"given": "Marie", "surname": "Martin"})
    assert result["verdict"] == "likely_different"
    assert "active_event_after_death" in result["hard_conflicts"]
    same_year = score_identity({"death_year": 1900, "event_year": 1900}, {"given": "Marie", "surname": "Martin"})
    assert "active_event_after_death" not in same_year["hard_conflicts"]
    unproven = score_identity(
        {"died": 1900, "death_proven": False, "event_year": 1901},
        {"given": "Marie", "surname": "Martin"},
    )
    assert "active_event_after_death" not in unproven["hard_conflicts"]


def test_likely_same_needs_family_agreement_and_transparent_points() -> None:
    without_family = score_identity(
        {"given": "Jean", "surname": "Dupont", "born": 1900},
        {"given": "Jean", "surname": "Dupont", "born": 1900},
    )
    assert without_family["score"] == 10
    assert without_family["verdict"] == "needs_human"
    with_family = score_identity(_base_record(), _base_record())
    assert with_family["components"]["given"]["points"] == 3
    assert with_family["components"]["surname"]["points"] == 4
    assert with_family["components"]["father"]["points"] == 3
    assert with_family["verdict"] == "likely_same"


def test_rank_candidates_downgrades_tied_likely_same_matches() -> None:
    target = _base_record()
    candidates = [
        _base_record(id="C1"),
        _base_record(id="C2"),
        _base_record(id="C3", given="Marie", surname="Martin", sex="f"),
    ]
    result = rank_candidates(target, candidates)
    assert result["ambiguous_candidates"] is True
    qualifying = [item for item in result["candidates"] if item.get("id") in {"C1", "C2"}]
    assert len(qualifying) == 2
    assert all(item["verdict"] == "needs_human" for item in qualifying)
    assert all(item["ambiguous_candidates"] is True for item in qualifying)
    scores = [item["score"] for item in result["candidates"]]
    assert scores == sorted(scores, reverse=True)
