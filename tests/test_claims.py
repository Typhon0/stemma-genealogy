from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from stemma.claims import (
    ClaimError,
    add_review,
    add_source,
    check_claims,
    claims_summary,
    create_claim,
    project_claims,
    set_claim_status,
    verify_quotes_in_text,
)
from stemma.state_io import locked_jsonl_transaction, read_jsonl


def _text(config, content: str, name: str = "transcript.txt") -> Path:
    path = config.root / name
    path.write_text(content, encoding="utf-8")
    return path


def _create(config, transcript: Path, **overrides):
    values = {
        "statement": "Jean Dupont was born in Commune-Test",
        "kind": "birth",
        "generation": 1,
        "source_id": "S1",
        "quotes": ["Jean Dupont"],
        "text_path": transcript,
        "origin": "https://example.test/one",
        "config": config,
    }
    values.update(overrides)
    return create_claim(**values)


def test_locked_transaction_supports_single_multiple_and_empty_results(tmp_path: Path) -> None:
    path = tmp_path / "state" / "records.jsonl"
    assert locked_jsonl_transaction(path, lambda existing: {"n": len(existing)}) == [{"n": 0}]
    assert locked_jsonl_transaction(path, lambda existing: [{"n": 1}, {"n": 2}]) == [{"n": 1}, {"n": 2}]
    assert locked_jsonl_transaction(path, lambda existing: None) == []
    assert [record["n"] for record in read_jsonl(path)] == [0, 1, 2]
    assert path.with_name(path.name + ".lock").exists()


def test_claim_ids_are_sequential_and_unique_under_concurrency(config) -> None:
    transcript = _text(config, "Jean Dupont and Marie Martin")
    sequential = [_create(config, transcript, source_id=f"S{index}", statement=f"claim {index}") for index in range(4)]
    assert [claim["id"] for claim in sequential] == ["K001", "K002", "K003", "K004"]

    def create_one(index: int) -> str:
        return _create(
            config,
            transcript,
            source_id=f"S{index}",
            statement=f"concurrent {index}",
            origin=f"https://example.test/{index}",
        )["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(create_one, index) for index in range(4, 20)]
        concurrent = [future.result(timeout=15) for future in futures]
    identifiers = [claim["id"] for claim in sequential] + concurrent
    assert len(identifiers) == len(set(identifiers)) == 20
    assert set(identifiers) == {f"K{index:03d}" for index in range(1, 21)}
    events = read_jsonl(config.state_path / "claims.jsonl")
    created_ids = [event["claim_id"] for event in events if event["event"] == "claim_created"]
    assert len(created_ids) == len(set(created_ids)) == 20


def test_multi_quote_window_is_ordered_and_bounded(config) -> None:
    transcript = _text(config, "Act 1: Jean Dupont." + (" filler" * 30) + " Act 4: Marie Martin.")
    nearby = verify_quotes_in_text(["Jean Dupont", "Marie Martin"], transcript.read_text(), max_gap_chars=1000)
    assert nearby["status"] == "quote_found"
    assert len(nearby["spans"]) == 2
    dispersed = verify_quotes_in_text(["Jean Dupont", "Marie Martin"], transcript.read_text(), max_gap_chars=10)
    assert dispersed["status"] == "quote_not_found"
    reversed_quotes = verify_quotes_in_text(["Marie Martin", "Jean Dupont"], transcript.read_text(), max_gap_chars=1000)
    assert reversed_quotes["status"] == "quote_not_found"
    with pytest.raises(ClaimError) as error:
        _create(config, transcript, quotes=["Jean Dupont", "Marie Martin"], max_gap_chars=10)
    assert error.value.code == "quote_not_found"


def test_uncertain_interval_overlap_blocks_proved_even_inside_brackets(config) -> None:
    transcript = _text(config, "The reader wrote [?Jean Dupont] in the margin")
    result = verify_quotes_in_text(["Jean Dupont"], transcript.read_text())
    assert result["status"] == "unsure_word"
    assert result["overlaps"]
    claim = _create(config, transcript)
    with pytest.raises(ClaimError) as error:
        set_claim_status(claim["id"], "proved", config=config)
    assert error.value.code == "unsure_word"
    assert check_claims(config=config)["valid"] is False


def test_zero_overlap_chain_is_preferred_when_one_exists() -> None:
    result = verify_quotes_in_text(["Jean Dupont"], "[?Jean Dupont] then Jean Dupont")
    assert result["status"] == "quote_found"
    assert result["overlaps"] == []


def test_superseded_sources_are_inactive_and_do_not_unlock_reopen(config) -> None:
    first_text = _text(config, "Jean Dupont", "first.txt")
    second_text = _text(config, "Marie Martin", "second.txt")
    claim = _create(config, first_text)
    identifier = claim["id"]
    add_source(
        identifier,
        source_id="S2",
        quotes=["Marie Martin"],
        text_path=second_text,
        origin="https://example.test/two",
        supersedes_source_id="S1",
        config=config,
    )
    projected = project_claims(read_jsonl(config.state_path / "claims.jsonl"))[identifier]
    assert projected["sources"][0]["superseded_by"] == "S2"
    assert [source["source_id"] for source in projected["active_sources"]] == ["S2"]
    first_text.write_text("no longer present", encoding="utf-8")
    checked = check_claims(config=config)
    assert checked["valid"] is True
    assert checked["checked"] == 1

    set_claim_status(identifier, "refuted", reason="synthetic conflict", config=config)
    set_claim_status(identifier, "open", reason="synthetic reopen", config=config)
    add_source(
        identifier,
        source_id="S3",
        quotes=["Marie Martin"],
        text_path=second_text,
        origin="https://example.test/three",
        supersedes_source_id="S2",
        config=config,
    )
    with pytest.raises(ClaimError) as error:
        set_claim_status(identifier, "proved", config=config)
    assert error.value.code == "new_source_required"
    add_source(
        identifier,
        source_id="S4",
        quotes=["Marie Martin"],
        text_path=second_text,
        origin="https://example.test/four",
        config=config,
    )
    assert set_claim_status(identifier, "proved", config=config)["status"] == "proved"


def test_refutation_history_reopen_reason_and_reviews_never_change_status(config) -> None:
    transcript = _text(config, "Jean Dupont")
    claim = _create(config, transcript)
    identifier = claim["id"]
    reviewed = add_review(identifier, reviewer="Reviewer", kind="evidence", verdict="refuted", config=config)
    assert reviewed["status"] == "open"
    with pytest.raises(ClaimError):
        set_claim_status(identifier, "refuted", config=config)
    set_claim_status(identifier, "refuted", reason="synthetic contradiction", config=config)
    assert project_claims(read_jsonl(config.state_path / "claims.jsonl"))[identifier]["status"] == "refuted"
    with pytest.raises(ClaimError):
        set_claim_status(identifier, "open", config=config)
    reopened = set_claim_status(identifier, "open", reason="new synthetic reading", config=config)
    assert reopened["status"] == "open"
    assert reopened["reopened_from_refuted"] is True
    assert reopened["refutation_reason"] == "synthetic contradiction"
    statuses = [
        event["payload"]["status"]
        for event in read_jsonl(config.state_path / "claims.jsonl")
        if event["event"] == "status_changed"
    ]
    assert statuses == ["refuted", "open"]


def test_parent_claim_requires_two_origins_or_explicit_one_origin_reason(config) -> None:
    transcript = _text(config, "Jean Dupont and Marie Martin")
    claim = _create(config, transcript, kind="parent", source_id="P1")
    identifier = claim["id"]
    with pytest.raises(ClaimError) as error:
        set_claim_status(identifier, "proved", config=config)
    assert error.value.code == "distinct_origins_required"
    add_source(
        identifier,
        source_id="P2",
        quotes=["Marie Martin"],
        text_path=transcript,
        origin="https://example.test/one",
        config=config,
    )
    with pytest.raises(ClaimError):
        set_claim_status(identifier, "proved", config=config)
    add_source(
        identifier,
        source_id="P3",
        quotes=["Marie Martin"],
        text_path=transcript,
        origin="https://example.test/two",
        independence_group="shared-group",
        config=config,
    )
    # P2 and P3 have different origins but P3's explicit group is distinct;
    # add a matching group to P2 through a separate claim to test dedup below.
    assert set_claim_status(identifier, "proved", config=config)["status"] == "proved"

    single = _create(
        config,
        transcript,
        kind="parent",
        source_id="P4",
        one_origin_because="synthetic single-archive explanation",
    )
    assert set_claim_status(single["id"], "proved", config=config)["status"] == "proved"


def test_independent_origin_groups_are_deduplicated(config) -> None:
    transcript = _text(config, "Jean Dupont and Marie Martin")
    claim = _create(
        config,
        transcript,
        kind="parent",
        source_id="G1",
        origin="https://example.test/a",
        independence_group="same-group",
    )
    add_source(
        claim["id"],
        source_id="G2",
        quotes=["Marie Martin"],
        text_path=transcript,
        origin="https://example.test/b",
        independence_group="same-group",
        config=config,
    )
    with pytest.raises(ClaimError) as error:
        set_claim_status(claim["id"], "proved", config=config)
    assert error.value.code == "distinct_origins_required"


def test_text_path_refuses_traversal_outside_files_and_symlinks(config, tmp_path: Path) -> None:
    inside = _text(config, "Jean Dupont")
    outside = tmp_path / "outside.txt"
    outside.write_text("Jean Dupont", encoding="utf-8")
    for path in (outside, "../outside.txt", config.root / "missing.txt"):
        with pytest.raises(ClaimError):
            _create(config, inside, text_path=path)
    link = config.root / "linked.txt"
    link.symlink_to(outside)
    with pytest.raises(ClaimError) as error:
        _create(config, inside, text_path=link)
    assert error.value.code in {"symlink_path", "path_outside_root"}
    internal_link = config.root / "internal-link.txt"
    internal_link.symlink_to(inside)
    with pytest.raises(ClaimError):
        _create(config, inside, text_path=internal_link)
    with pytest.raises(ClaimError):
        _create(config, inside, quotes=[""])
    with pytest.raises(ClaimError):
        _create(config, inside, quotes=["Jean ... Dupont"])


def test_claims_summary_has_status_generation_and_nearest_open_stats(config) -> None:
    transcript = _text(config, "Jean Dupont")
    first = _create(config, transcript, generation=1, source_id="S1")
    second = _create(config, transcript, generation=3, source_id="S2")
    third = _create(config, transcript, generation=None, source_id="S3")
    set_claim_status(second["id"], "refuted", reason="synthetic conflict", config=config)
    before = (config.state_path / "claims.jsonl").read_bytes()
    summary = claims_summary(config=config)
    assert summary["total"] == 3
    assert summary["by_status"] == {"open": 2, "proved": 0, "refuted": 1}
    assert summary["by_generation"]["1"]["total"] == 1
    assert summary["by_generation"]["3"]["by_status"]["refuted"] == 1
    assert summary["by_generation"]["unknown"]["total"] == 1
    assert summary["open_nearest_generation_1"][0]["id"] == first["id"]
    assert third["id"] in summary["open_near_generation_1"]
    assert (config.state_path / "claims.jsonl").read_bytes() == before


def test_ledger_events_have_the_required_envelope(config) -> None:
    transcript = _text(config, "Jean Dupont")
    claim = _create(config, transcript)
    events = read_jsonl(config.state_path / "claims.jsonl")
    assert [event["event"] for event in events] == ["claim_created", "source_added"]
    for event in events:
        assert set(event) == {"event", "event_id", "ts", "claim_id", "payload"}
        assert event["claim_id"] == claim["id"]
        assert len(event["event_id"]) == 32
        json.dumps(event)
