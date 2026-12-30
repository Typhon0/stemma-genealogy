from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from stemma.connectors.iiif import build_word_annotation
from stemma.reading_qa import (
    BENCHMARK_MIN_ACCURACY,
    BENCHMARK_MIN_WORDS,
    SCORE_POINTS,
    ReadingQAError,
    build_benchmark_set,
    check_register_order,
    diff_protected_tokens,
    export_benchmark_sheet,
    list_benchmark_runs,
    qualify_blind_reader,
    score_reading_answers,
)
from stemma.state_io import append_jsonl

# Synthetic fixture pool only (no real personal data).
_TRUTH_POOL = ["Dupont", "Martin", "Jean", "Marie", "Commune-Test"]


# ---------------------------------------------------------------------------
# check_register_order
# ---------------------------------------------------------------------------


def test_register_order_clean_with_header_comments_and_separators() -> None:
    text = (
        "number, date\n"
        "# a comment line\n"
        "\n"
        "1, 1829-01-15\n"
        "2; 1829-03-01\n"
        "3\t1829-06-?\n"
        "4, 1829\n"
        "5, ?\n"
    )
    result = check_register_order(text)
    assert result["ok"] is True
    assert result["entry_count"] == 5
    assert result["flags"] == []


def test_register_order_empty_input() -> None:
    assert check_register_order("") == {"ok": True, "entry_count": 0, "flags": []}


def test_register_order_date_inversion() -> None:
    result = check_register_order("1, 1829-05-10\n2, 1829-02-01")
    assert result["ok"] is False
    assert [flag["code"] for flag in result["flags"]] == ["date_inversion"]
    assert result["flags"][0]["entry_number"] == 2


def test_register_order_date_inversion_running_envelope() -> None:
    # Entry 3 is later than entry 2 but still violates the running lower
    # bound set by entry 1 (strict envelope relative to earlier entries).
    result = check_register_order("1, 1829-06-?\n2, 1829-03-?\n3, 1829-05-?")
    assert [flag["code"] for flag in result["flags"]] == ["date_inversion", "date_inversion"]
    assert [flag["entry_number"] for flag in result["flags"]] == [2, 3]


def test_register_order_number_gap() -> None:
    result = check_register_order("1, 1829-01-01\n2, 1829-01-02\n4, 1829-01-03")
    assert [flag["code"] for flag in result["flags"]] == ["number_gap"]
    assert result["flags"][0]["previous_number"] == 2
    assert result["flags"][0]["entry_number"] == 4


def test_register_order_number_duplicate_and_backwards() -> None:
    result = check_register_order("1, 1829-01-01\n2, 1829-01-02\n2, 1829-01-03\n1, 1829-01-04")
    assert [flag["code"] for flag in result["flags"]] == ["number_duplicate", "number_duplicate"]
    assert [flag["entry_number"] for flag in result["flags"]] == [2, 1]


def test_register_order_invalid_calendar_day() -> None:
    result = check_register_order("1, 1829-02-30\n2, 1829-03-01")
    assert [flag["code"] for flag in result["flags"]] == ["invalid_date"]
    assert result["flags"][0]["entry_number"] == 1
    assert result["entry_count"] == 2
    # 1828 is a leap year: the 29th exists, the 30th still does not.
    assert check_register_order("1, 1828-02-29")["ok"] is True
    assert [flag["code"] for flag in check_register_order("1, 1828-02-30")["flags"]] == ["invalid_date"]


def test_register_order_partial_dates() -> None:
    result = check_register_order("1, 1829-05-?\n2, 1829-?-?\n3, 1829\n4, ?")
    assert result["ok"] is True
    assert result["entry_count"] == 4


def test_register_order_preparsed_mappings() -> None:
    entries = [
        {"number": 1, "date": "1829-01-15"},
        {"number": "2", "date": "1829-02-30"},
        {"number": 3, "date": "1829-01-01"},
    ]
    result = check_register_order(entries)
    assert [flag["code"] for flag in result["flags"]] == ["invalid_date", "date_inversion"]
    assert result["entry_count"] == 3


# ---------------------------------------------------------------------------
# diff_protected_tokens
# ---------------------------------------------------------------------------


def _reasons(result: dict) -> set[str]:
    return {touch["reason"] for change in result["protected_changes"] for touch in change["protected"]}


def test_diff_catches_digit_change() -> None:
    result = diff_protected_tokens("Jean est né en 1829", "Jean est né en 1830")
    assert result["ok"] is False
    assert _reasons(result) == {"number_or_date"}
    assert len(result["protected_changes"]) == 1


def test_diff_catches_uncertainty_marker_change_atomically() -> None:
    result = diff_protected_tokens("Jean [?Dupont] est né", "Jean [?Durand] est né")
    assert result["ok"] is False
    assert _reasons(result) == {"uncertainty_marker"}
    change = result["protected_changes"][0]
    assert change["before"] == ["[?Dupont]"]
    assert change["after"] == ["[?Durand]"]


def test_diff_alternative_and_illegible_markers_are_atomic() -> None:
    before = "Jean [Dupont|Durand] est [illegible]"
    after = "Jean [Dupont|Durand] est [illegible: nom]"
    result = diff_protected_tokens(before, after)
    assert result["ok"] is False
    assert _reasons(result) == {"uncertainty_marker"}
    # The untouched alternative marker is not flagged.
    assert len(result["protected_changes"]) == 1


def test_diff_german_ignores_capitalized_nouns_but_catches_digits_and_markers() -> None:
    result = diff_protected_tokens("das Haus ist alt", "das Hof ist alt", lang="de")
    assert result["check_capitals"] is False
    assert result["ok"] is True
    assert result["other_change_count"] == 1
    assert result["protected_changes"] == []

    digits = diff_protected_tokens("das Haus von 1829", "das Haus von 1830", lang="de")
    assert digits["ok"] is False
    assert _reasons(digits) == {"number_or_date"}

    marker = diff_protected_tokens("das [?Haus] ist alt", "das [?Hof] ist alt", lang="de")
    assert marker["ok"] is False
    assert _reasons(marker) == {"uncertainty_marker"}


def test_diff_french_catches_mid_sentence_capitalized_surname() -> None:
    result = diff_protected_tokens("Jean Dupont est né", "Jean Durand est né", lang="fr")
    assert result["check_capitals"] is True
    assert result["ok"] is False
    assert _reasons(result) == {"capitalized_name"}


def test_diff_sentence_start_capitals_are_not_protected() -> None:
    # "Dupont" at the start of the text and "Marie" after a period are at
    # sentence start, so their capital is not a protected signal.
    before = "Dupont Jean est né. Marie Martin est née"
    after = "Durand Jean est né. Marie Martin est née"
    result = diff_protected_tokens(before, after, lang="fr")
    assert result["ok"] is True
    assert result["other_change_count"] == 1


def test_diff_check_capitals_explicit_override() -> None:
    german_forced = diff_protected_tokens("das Haus ist alt", "das Hof ist alt", lang="de", check_capitals=True)
    assert german_forced["ok"] is False
    assert _reasons(german_forced) == {"capitalized_name"}

    french_relaxed = diff_protected_tokens("Jean Dupont est né", "Jean Durand est né", lang="fr", check_capitals=False)
    assert french_relaxed["ok"] is True
    assert french_relaxed["other_change_count"] == 1


def test_diff_identical_and_unprotected_texts() -> None:
    identical = diff_protected_tokens("Jean Dupont 1829", "Jean Dupont 1829")
    assert identical["ok"] is True
    assert identical["protected_changes"] == []
    assert identical["other_change_count"] == 0

    unprotected = diff_protected_tokens("le chat dort", "le chien dort")
    assert unprotected["ok"] is True
    assert unprotected["protected_changes"] == []
    assert unprotected["other_change_count"] == 1


# ---------------------------------------------------------------------------
# Blind-reader benchmark pipeline
# ---------------------------------------------------------------------------


def _write_fake_crop(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _build_input_set(tmp_path: Path, state_dir: Path, items: list[tuple[str, str]]) -> dict:
    """Build a benchmark set from an explicit input JSON file."""

    input_items = []
    for item_id, truth in items:
        crop = _write_fake_crop(tmp_path / "crops" / f"{item_id}.png", f"bytes-{item_id}".encode())
        input_items.append({"id": item_id, "truth": truth, "crop_path": str(crop)})
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps({"items": input_items}), encoding="utf-8")
    return build_benchmark_set(state_dir=state_dir, input_path=input_path)


def _build_words(tmp_path: Path, state_dir: Path, count: int) -> list[str]:
    """Build a set of ``count`` words from the synthetic pool; return neutral IDs."""

    items = [(f"src-{index}", _TRUTH_POOL[index % len(_TRUTH_POOL)]) for index in range(count)]
    built = _build_input_set(tmp_path, state_dir, items)
    assert built["item_count"] == count
    return [item["neutral_id"] for item in built["items"]]


def _make_answers(ids: list[str], plan: list[str]) -> dict:
    """Answer sheet following ``plan`` categories, aligned with ``_TRUTH_POOL``."""

    answers = []
    for index, (word_id, category) in enumerate(zip(ids, plan)):
        truth = _TRUTH_POOL[index % len(_TRUTH_POOL)]
        if category == "right_certain":
            answers.append({"word_id": word_id, "reading": truth, "how_sure": "certain", "other_readings": []})
        elif category == "right_unsure":
            answers.append({"word_id": word_id, "reading": truth, "how_sure": "unsure", "other_readings": []})
        elif category == "cannot_read":
            answers.append({"word_id": word_id, "reading": "", "how_sure": "cannot read", "other_readings": []})
        elif category == "wrong_certain":
            answers.append({"word_id": word_id, "reading": "Inconnu", "how_sure": "certain", "other_readings": []})
        elif category == "wrong_unsure":
            answers.append({"word_id": word_id, "reading": "Inconnu", "how_sure": "unsure", "other_readings": []})
        else:
            raise AssertionError(f"unknown plan category: {category}")
    return {"reader": "lecteur-test", "answers": answers}


def test_score_points_constants() -> None:
    assert SCORE_POINTS == {
        "right_certain": 1.0,
        "right_unsure": 0.5,
        "cannot_read": 0.0,
        "no_answer": 0.0,
        "unsure_contains_truth": 0.0,
        "wrong_unsure": -1.0,
        "wrong_certain": -2.0,
    }
    assert BENCHMARK_MIN_WORDS == 20
    assert BENCHMARK_MIN_ACCURACY == 0.60


def test_benchmark_dual_source_arbitration_and_input(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    crop_a = _write_fake_crop(tmp_path / "crops" / "a.png", b"aaa")
    crop_b = _write_fake_crop(tmp_path / "crops" / "b.png", b"bbb")
    append_jsonl(
        state_dir / "arbitration.jsonl",
        {
            "event": "open",
            "id": "V01-C01",
            "entry_id": "V01-C01",
            "field": "surname",
            "question": "Surname?",
            "readings": ["Dupont"],
            "crop_paths": [str(crop_a)],
        },
    )
    append_jsonl(
        state_dir / "arbitration.jsonl",
        {
            "event": "resolve",
            "id": "V01-C01",
            "entry_id": "V01-C01",
            "status": "resolved",
            "decision": "Dupont",
            "reference": "act-1",
        },
    )
    # Resolved but without any existing crop path: skipped.
    append_jsonl(
        state_dir / "arbitration.jsonl",
        {
            "event": "open",
            "id": "V01-C02",
            "entry_id": "V01-C02",
            "field": "givenname",
            "question": "q",
            "readings": ["y"],
            "crop_paths": [str(tmp_path / "missing.png")],
        },
    )
    append_jsonl(
        state_dir / "arbitration.jsonl",
        {
            "event": "resolve",
            "id": "V01-C02",
            "entry_id": "V01-C02",
            "status": "resolved",
            "decision": "Martin",
            "reference": "act-2",
        },
    )
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps([{"id": "in-1", "truth": "Jean", "crop_path": str(crop_b)}]), encoding="utf-8")

    result = build_benchmark_set(state_dir=state_dir, input_path=input_path)
    assert result["item_count"] == 2
    assert [item["neutral_id"] for item in result["items"]] == ["w001", "w002"]
    origins = {item["source_id"]: item["origin"] for item in result["items"]}
    assert origins == {"V01-C01": "arbitration", "in-1": "input"}
    skipped = {item["source_id"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"V01-C02": "no existing crop path"}
    # Ground truth never leaves the private set file through the return value.
    assert "Dupont" not in json.dumps(result["items"])
    set_data = json.loads(Path(result["set_path"]).read_text(encoding="utf-8"))
    truths = {item["neutral_id"]: item["truth"] for item in set_data["items"]}
    assert truths == {"w001": "Dupont", "w002": "Jean"}


def test_benchmark_neutral_ids_stable_across_rebuilds(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    first = _build_input_set(tmp_path, state_dir, [("a", "Dupont"), ("b", "Martin")])
    assert [item["neutral_id"] for item in first["items"]] == ["w001", "w002"]

    second = _build_input_set(tmp_path, state_dir, [("a", "Dupont"), ("b", "Martin"), ("c", "Jean")])
    assert [item["neutral_id"] for item in second["items"]] == ["w001", "w002", "w003"]
    assert second["reused_neutral_ids"] == 2

    # Dropping items never reassigns their old IDs to new content.
    third = _build_input_set(tmp_path, state_dir, [("b", "Martin"), ("d", "Marie")])
    ids = {item["source_id"]: item["neutral_id"] for item in third["items"]}
    assert ids == {"b": "w002", "d": "w004"}


def test_export_sheet_neutral_names_and_no_truth_leak(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    line_crop = _write_fake_crop(tmp_path / "crops" / "line.png", b"line-bytes")
    crop_a = _write_fake_crop(tmp_path / "crops" / "a.png", b"aaa")
    crop_b = _write_fake_crop(tmp_path / "crops" / "b.png", b"bbb")
    input_path = tmp_path / "input.json"
    input_path.write_text(
        json.dumps(
            {
                "items": [
                    {"id": "a", "truth": "Dupont", "crop_path": str(crop_a), "line_path": str(line_crop)},
                    {"id": "b", "truth": "Jean", "crop_path": str(crop_b)},
                ]
            }
        ),
        encoding="utf-8",
    )
    build_benchmark_set(state_dir=state_dir, input_path=input_path)

    out_dir = tmp_path / "sheet"
    result = export_benchmark_sheet(out_dir, state_dir=state_dir)
    assert result["item_count"] == 2
    names = sorted(path.name for path in out_dir.iterdir())
    assert names == ["HOW_TO", "answers.json", "w001-line.png", "w001.png", "w002.png"]
    # Crops are copied verbatim under neutral names.
    assert (out_dir / "w001.png").read_bytes() == b"aaa"
    assert (out_dir / "w001-line.png").read_bytes() == b"line-bytes"
    # No ground truth anywhere in the exported sheet.
    for path in out_dir.iterdir():
        assert "Dupont" not in path.name and "Jean" not in path.name
        if path.name in {"answers.json", "HOW_TO"}:
            content = path.read_text(encoding="utf-8")
            assert "Dupont" not in content
            assert "Jean" not in content
    # The answers template is blank and keyed by neutral IDs only.
    template = json.loads((out_dir / "answers.json").read_text(encoding="utf-8"))
    assert [answer["word_id"] for answer in template["answers"]] == ["w001", "w002"]
    assert all(answer["reading"] == "" and answer["how_sure"] == "" for answer in template["answers"])


def test_score_asymmetric_points_and_persisted_run(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 7)
    answers = {
        "answers": [
            {"word_id": ids[0], "reading": "Dupont", "how_sure": "certain", "other_readings": []},  # +1
            {"word_id": ids[1], "reading": "martin", "how_sure": "unsure", "other_readings": []},  # +0.5
            {"word_id": ids[2], "reading": "", "how_sure": "cannot read", "other_readings": []},  # 0
            {"word_id": ids[3], "reading": "Inconnu", "how_sure": "unsure", "other_readings": ["Marie"]},  # 0
            {"word_id": ids[4], "reading": "Inconnu", "how_sure": "unsure", "other_readings": []},  # -1
            {"word_id": ids[5], "reading": "Inconnu", "how_sure": "certain", "other_readings": []},  # -2
            # ids[6] unanswered -> no_answer (0)
        ]
    }
    report = score_reading_answers(answers, reader="lecteur-test", state_dir=state_dir)
    assert report["word_count"] == 7
    assert report["max_score"] == 7.0
    assert report["score"] == pytest.approx(1.0 + 0.5 - 1.0 - 2.0)
    assert report["accuracy"] == pytest.approx(2 / 7)
    assert report["right_certain"] == 1
    assert report["right_unsure"] == 1
    assert report["cannot_read"] == 1
    assert report["unsure_contains_truth"] == 1
    assert report["wrong_unsure"] == 1
    assert report["wrong_certain"] == 1
    assert report["no_answer"] == 1
    assert [detail["category"] for detail in report["details"]] == [
        "right_certain",
        "right_unsure",
        "cannot_read",
        "unsure_contains_truth",
        "wrong_unsure",
        "wrong_certain",
        "no_answer",
    ]
    # The run is appended to runs.jsonl.
    runs = list_benchmark_runs(state_dir=state_dir)
    assert len(runs) == 1
    assert runs[0]["reader"] == "lecteur-test"
    assert runs[0]["score"] == pytest.approx(report["score"])
    assert runs[0]["word_count"] == 7


def test_score_ignore_accents_and_no_persist(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    built = _build_input_set(tmp_path, state_dir, [("a", "Émile"), ("b", "Noël")])
    ids = [item["neutral_id"] for item in built["items"]]
    answers = {
        "answers": [
            {"word_id": ids[0], "reading": "Emile", "how_sure": "certain", "other_readings": []},
            {"word_id": ids[1], "reading": "Noel", "how_sure": "certain", "other_readings": []},
        ]
    }
    strict = score_reading_answers(answers, reader="r", state_dir=state_dir, persist=False)
    assert strict["accuracy"] == 0.0
    assert strict["persisted"] is False
    lenient = score_reading_answers(answers, reader="r", state_dir=state_dir, ignore_accents=True, persist=False)
    assert lenient["accuracy"] == 1.0
    assert list_benchmark_runs(state_dir=state_dir) == []


def test_score_positional_answers_without_ids(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _build_words(tmp_path, state_dir, 3)
    answers = {
        "answers": [
            {"reading": "Dupont", "how_sure": "certain", "other_readings": []},
            {"reading": "Martin", "how_sure": "certain", "other_readings": []},
            {"reading": "Jean", "how_sure": "certain", "other_readings": []},
        ]
    }
    report = score_reading_answers(answers, reader="r", state_dir=state_dir, persist=False)
    assert report["accuracy"] == 1.0
    assert report["word_count"] == 3


def test_score_roundtrip_from_exported_template_file(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 2)
    out_dir = tmp_path / "sheet"
    export_benchmark_sheet(out_dir, state_dir=state_dir)
    template_path = out_dir / "answers.json"
    template = json.loads(template_path.read_text(encoding="utf-8"))
    template["reader"] = "lecteur-test"
    template["answers"][0]["reading"] = "Dupont"
    template["answers"][0]["how_sure"] = "certain"
    template["answers"][1]["reading"] = ""
    template["answers"][1]["how_sure"] = "cannot read"
    template_path.write_text(json.dumps(template), encoding="utf-8")

    report = score_reading_answers(template_path, reader="lecteur-test", state_dir=state_dir)
    assert report["word_count"] == 2
    assert report["right_certain"] == 1
    assert report["cannot_read"] == 1
    assert report["accuracy"] == pytest.approx(0.5)
    assert ids == ["w001", "w002"]


def test_score_and_export_without_set_raise(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with pytest.raises(ReadingQAError):
        score_reading_answers({"answers": []}, reader="r", state_dir=state_dir)
    with pytest.raises(ReadingQAError):
        export_benchmark_sheet(tmp_path / "out", state_dir=state_dir)
    # No runs recorded yet: an empty list, not an error.
    assert list_benchmark_runs(state_dir=state_dir) == []
    with pytest.raises(ReadingQAError):
        build_benchmark_set(state_dir=state_dir, input_path=tmp_path / "missing.json")


def test_qualify_rejects_too_few_words(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 19)
    answers = _make_answers(ids, ["right_certain"] * 19)
    result = qualify_blind_reader(answers, reader="r", state_dir=state_dir)
    assert result["word_count"] == 19
    assert result["accuracy"] == 1.0
    assert result["qualified"] is False
    assert any("word_count" in reason for reason in result["reasons"])


def test_qualify_rejects_single_wrong_certain_despite_high_accuracy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 20)
    answers = _make_answers(ids, ["right_certain"] * 19 + ["wrong_certain"])
    result = qualify_blind_reader(answers, reader="r", state_dir=state_dir)
    assert result["accuracy"] == pytest.approx(0.95)
    assert result["wrong_certain"] == 1
    assert result["qualified"] is False
    assert any("wrong_certain" in reason for reason in result["reasons"])


def test_qualify_rejects_low_accuracy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 20)
    answers = _make_answers(ids, ["right_certain"] * 11 + ["wrong_unsure"] * 9)
    result = qualify_blind_reader(answers, reader="r", state_dir=state_dir)
    assert result["wrong_certain"] == 0
    assert result["accuracy"] == pytest.approx(0.55)
    assert result["qualified"] is False
    assert any("accuracy" in reason for reason in result["reasons"])


def test_qualify_accepts_boundary_reader(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 20)
    answers = _make_answers(ids, ["right_certain"] * 12 + ["cannot_read"] * 8)
    result = qualify_blind_reader(answers, reader="r", state_dir=state_dir)
    assert result["accuracy"] == pytest.approx(0.60)
    assert result["wrong_certain"] == 0
    assert result["word_count"] == 20
    assert result["qualified"] is True
    assert result["reasons"] == []


def test_qualify_accepts_strong_reader_and_appends_run(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ids = _build_words(tmp_path, state_dir, 25)
    answers = _make_answers(ids, ["right_certain"] * 20 + ["right_unsure"] * 5)
    result = qualify_blind_reader(answers, reader="r", state_dir=state_dir)
    assert result["qualified"] is True
    assert result["score"] == pytest.approx(20 * 1.0 + 5 * 0.5)
    assert result["max_score"] == 25.0
    runs = list_benchmark_runs(state_dir=state_dir)
    assert len(runs) == 1
    assert runs[0]["reader"] == "r"


# ---------------------------------------------------------------------------
# build_word_annotation (IIIF / W3C Web Annotation)
# ---------------------------------------------------------------------------


def test_build_word_annotation_w3c_shape() -> None:
    annotation = build_word_annotation(
        "https://example.test/iiif/service/",
        [10, 20.5, 30, 5],
        "Dupont",
        status="confirmed",
        source_sha256="abc123",
        crop_sha256="def456",
        entry_id="V01-C01",
    )
    assert annotation["@context"] == "http://www.w3.org/ns/anno.jsonld"
    assert annotation["type"] == "Annotation"
    assert annotation["motivation"] == "commenting"
    assert annotation["body"] == {"type": "TextualBody", "value": "Dupont", "format": "text/plain"}
    target = annotation["target"]
    assert target["source"] == "https://example.test/iiif/service"
    selector = target["selector"]
    assert selector["type"] == "FragmentSelector"
    assert selector["conformsTo"] == "http://www.w3.org/TR/media-frags/"
    assert selector["value"] == "xywh=percent:10.00,20.50,30.00,5.00"
    assert annotation["region_url"] == (
        "https://example.test/iiif/service/pct:10.00,20.50,30.00,5.00/max/0/default.jpg"
    )
    assert annotation["status"] == "confirmed"
    assert annotation["source_sha256"] == "abc123"
    assert annotation["crop_sha256"] == "def456"
    assert annotation["entry_id"] == "V01-C01"


def test_build_word_annotation_defaults_and_mapping_box() -> None:
    annotation = build_word_annotation(
        "https://example.test/iiif/s", {"x": 0, "y": 0, "w": 100, "h": 100}, "Marie"
    )
    assert annotation["status"] == "tentative"
    assert annotation["region_url"] == "https://example.test/iiif/s/pct:0.00,0.00,100.00,100.00/max/0/default.jpg"
    assert annotation["target"]["selector"]["value"] == "xywh=percent:0.00,0.00,100.00,100.00"
    assert "source_sha256" not in annotation
    assert "crop_sha256" not in annotation
    assert "entry_id" not in annotation


def test_build_word_annotation_rejects_invalid_boxes() -> None:
    url = "https://example.test/iiif/s"
    with pytest.raises(ValueError):
        build_word_annotation(url, [90, 0, 20, 10], "x")  # x + w > 100.01
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 95, 10, 10], "x")  # y + h > 100.01
    with pytest.raises(ValueError):
        build_word_annotation(url, [-1, 0, 10, 10], "x")
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 0, 0, 10], "x")  # zero width
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 0, 10, 101], "x")  # h > 100
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 0, float("nan"), 10], "x")
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 0, float("inf"), 10], "x")
    with pytest.raises(ValueError):
        build_word_annotation(url, [0, 0, 10], "x")  # wrong length
    with pytest.raises(ValueError):
        build_word_annotation(url, {"x": 0, "y": 0, "w": 10}, "x")  # missing key
    with pytest.raises(ValueError):
        build_word_annotation(url, "not-a-box", "x")


def test_build_word_annotation_rounding_tolerance() -> None:
    url = "https://example.test/iiif/s"
    # x + w may exceed 100 by up to 0.01 (formatting tolerance).
    annotation = build_word_annotation(url, [99.995, 0, 0.01, 10], "x")
    assert annotation["target"]["selector"]["value"].startswith("xywh=percent:")
    with pytest.raises(ValueError):
        build_word_annotation(url, [99.9, 0, 0.2, 10], "x")  # sum 100.1 > 100.01


def test_build_word_annotation_performs_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    import stemma.connectors.iiif as iiif_module

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(iiif_module, "fetch_public", _forbidden)
    monkeypatch.setattr(iiif_module, "fetch_url", _forbidden)
    monkeypatch.setattr(socket, "socket", _forbidden)
    annotation = build_word_annotation("https://example.test/iiif/s", [1, 2, 3, 4], "Jean")
    assert annotation["type"] == "Annotation"
    assert annotation["body"]["value"] == "Jean"
