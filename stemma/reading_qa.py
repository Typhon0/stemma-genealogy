"""Reading quality assurance: register order checks, protected-token diffs, and blind-reader benchmarks.

This module is pure standard library (plus :mod:`stemma.state_io`, itself
stdlib-only); the stemma config is imported lazily, only when no explicit
``state_dir`` is supplied.

Adapted from ideas in the ethical-genealogy-agent-kit project
(MIT License, commit d4785f2).
"""

from __future__ import annotations

import calendar
import difflib
import json
import re
import shutil
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .state_io import append_jsonl, atomic_write_json, atomic_write_text, now_iso, read_jsonl

# Uncertain-reading markers kept atomic during tokenization: ``[?...]``,
# ``[a|b]`` alternatives, and ``[illegible]`` / ``[illegible:...]`` notes.
UNCERTAIN_TOKEN_RE = re.compile(r"\[(?:\?[^\]\r\n]+|[^\]\r\n]+\|[^\]\r\n]+|illegible(?::[^\]\r\n]+)?)\]", re.IGNORECASE)

BENCHMARK_MIN_WORDS = 20
BENCHMARK_MIN_ACCURACY = 0.60

# Asymmetric scoring: confident mistakes cost more than honest uncertainty.
SCORE_POINTS = {
    "right_certain": 1.0,
    "right_unsure": 0.5,
    "cannot_read": 0.0,
    "no_answer": 0.0,
    "unsure_contains_truth": 0.0,
    "wrong_unsure": -1.0,
    "wrong_certain": -2.0,
}

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
_SENTENCE_START_CHARS = ".!?\n"
_DATE_RE = re.compile(r"(\d{4})(?:-(\d{2}|\?)(?:-(\d{2}|\?))?)?")
_NEUTRAL_ID_RE = re.compile(r"w(\d+)")

_HOW_TO_TEXT = """# Blind reading benchmark

You are participating in a blind paleography reading benchmark.  The word
crops in this directory (`w001.png`, `w002.png`, ...) carry neutral names;
the ground truth is never distributed with this sheet.

## Files

- `wNNN.png`: one word crop per benchmark item.
- `wNNN-line.png` (when present): the full line containing the word, for context.
- `answers.json`: the answer template to fill in.

## Protocol

1. Do not consult any transcription, index, tree data, or other reader while
   reading; this benchmark measures your unaided reading.
2. For each entry in `answers.json`, write your best reading in `reading`.
3. Set `how_sure` to exactly one of: `certain`, `unsure`, `cannot read`.
4. When you are unsure, list alternative readings in `other_readings`.
5. Fill in the top-level `reader` field with your name or pseudonym.
6. Save the file and return it to the research coordinator.

Scoring is asymmetric: a confident wrong reading costs more than an honest
`unsure` or `cannot read`, so declare your uncertainty freely.
"""


class ReadingQAError(ValueError):
    """Raised for invalid reading-QA inputs or missing benchmark state."""


# ---------------------------------------------------------------------------
# Register order checking
# ---------------------------------------------------------------------------


def _parse_number(value: Any) -> int | None:
    """Parse an entry number; return None when the value is not an integer."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_date_bounds(raw: Any) -> tuple[date | None, date | None] | None:
    """Parse a partial register date into ``(min_date, max_date)`` bounds.

    Supported formats: ``YYYY-MM-DD``, ``YYYY-MM`` / ``YYYY-MM-?``,
    ``YYYY`` / ``YYYY-?-?``, and ``?`` (fully unknown).  Returns ``None``
    when the value is unparseable or a nonexistent calendar day (e.g.
    ``1829-02-30``), and ``(None, None)`` when the date is fully unknown.
    """

    if isinstance(raw, datetime):
        return (raw.date(), raw.date())
    if isinstance(raw, date):
        return (raw, raw)
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text == "?":
        return (None, None)
    match = _DATE_RE.fullmatch(text)
    if match is None:
        return None
    year = int(match.group(1))
    month_raw = match.group(2)
    day_raw = match.group(3)
    try:
        if month_raw is None or month_raw == "?":
            return (date(year, 1, 1), date(year, 12, 31))
        month = int(month_raw)
        if day_raw is None or day_raw == "?":
            last_day = calendar.monthrange(year, month)[1]
            return (date(year, month, 1), date(year, month, last_day))
        exact = date(year, month, int(day_raw))
        return (exact, exact)
    except ValueError:
        return None


def check_register_order(entries: str | Sequence[str] | Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Check register entry ordering; flag anomalies, never auto-correct.

    ``entries`` accepts raw text (one ``entry_number, date`` line per entry;
    comma, semicolon, or tab separated), a sequence of such lines, or a
    sequence of pre-parsed mappings with ``number`` / ``date`` keys.  Blank
    lines, ``#`` comments, and lines whose first field is not numeric (e.g. a
    header line) are skipped.

    Dates may be exact (``YYYY-MM-DD``), month-precision (``YYYY-MM-?``),
    year-precision (``YYYY`` or ``YYYY-?-?``), or fully unknown (``?``).
    Flags raised, in entry order:

    - ``date_inversion``: the entry's ``max_date`` falls before the running
      lower bound (the latest ``min_date`` of all earlier entries).
    - ``number_gap``: ``current_number > prev_number + 1``.
    - ``number_duplicate``: ``current_number <= prev_number``.
    - ``invalid_date``: unparseable or nonexistent calendar day.
    """

    if isinstance(entries, Mapping):
        entries = [entries]
    raw_items: list[Any] = entries.splitlines() if isinstance(entries, str) else list(entries)

    parsed: list[tuple[int, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            number = _parse_number(item.get("number"))
            if number is None:
                continue
            parsed.append((number, item.get("date")))
        elif isinstance(item, str):
            line = item.strip()
            if not line or line.startswith("#"):
                continue
            fields = re.split(r"[,;\t]", line)
            number = _parse_number(fields[0])
            if number is None:
                continue
            parsed.append((number, fields[1].strip() if len(fields) > 1 else ""))

    flags: list[dict[str, Any]] = []
    previous_number: int | None = None
    envelope_min: date | None = None
    for number, raw_date in parsed:
        if previous_number is not None:
            if number <= previous_number:
                flags.append(
                    {
                        "code": "number_duplicate",
                        "message": f"Entry number {number} does not follow {previous_number} (duplicate or backwards)",
                        "entry_number": number,
                        "previous_number": previous_number,
                    }
                )
            elif number > previous_number + 1:
                flags.append(
                    {
                        "code": "number_gap",
                        "message": f"Entry number gap: {previous_number} followed by {number}",
                        "entry_number": number,
                        "previous_number": previous_number,
                    }
                )
        previous_number = number
        bounds = _parse_date_bounds(raw_date)
        if bounds is None:
            flags.append(
                {
                    "code": "invalid_date",
                    "message": f"Unparseable or nonexistent calendar date: {raw_date!r}",
                    "entry_number": number,
                    "date": None if raw_date is None else str(raw_date),
                }
            )
            continue
        min_date, max_date = bounds
        if min_date is None or max_date is None:
            # Fully unknown date ("?"): no ordering evidence either way.
            continue
        if envelope_min is not None and max_date < envelope_min:
            flags.append(
                {
                    "code": "date_inversion",
                    "message": (
                        f"Entry {number} latest possible date {max_date.isoformat()} precedes the "
                        f"running lower bound {envelope_min.isoformat()}"
                    ),
                    "entry_number": number,
                    "max_date": max_date.isoformat(),
                    "envelope_min_date": envelope_min.isoformat(),
                }
            )
        if envelope_min is None or min_date > envelope_min:
            envelope_min = min_date
    return {"ok": not flags, "entry_count": len(parsed), "flags": flags}


# ---------------------------------------------------------------------------
# Language-aware protected-token diff
# ---------------------------------------------------------------------------


def _tokenize_with_sentence_starts(text: str) -> list[tuple[str, bool]]:
    """Split text into ``(token, at_sentence_start)`` pairs.

    Uncertain markers matching :data:`UNCERTAIN_TOKEN_RE` are kept as single
    atomic tokens.  A token is at sentence start when it follows the start of
    the text or one of ``. ! ? \\n`` (intervening whitespace is ignored).
    """

    tokens: list[tuple[str, bool]] = []

    def sentence_start(index: int) -> bool:
        cursor = index - 1
        while cursor >= 0 and text[cursor] in " \t\r":
            cursor -= 1
        return cursor < 0 or text[cursor] in _SENTENCE_START_CHARS

    def add_words(segment: str, offset: int) -> None:
        for match in re.finditer(r"\S+", segment):
            tokens.append((match.group(0), sentence_start(offset + match.start())))

    position = 0
    for match in UNCERTAIN_TOKEN_RE.finditer(text):
        if match.start() > position:
            add_words(text[position : match.start()], position)
        tokens.append((match.group(0), sentence_start(match.start())))
        position = match.end()
    if position < len(text):
        add_words(text[position:], position)
    return tokens


def _protection_reason(token: str, at_sentence_start: bool, check_capitals: bool) -> str | None:
    """Return why a token is protected, or None when it is freely editable."""

    if any(char.isdigit() for char in token):
        return "number_or_date"
    if UNCERTAIN_TOKEN_RE.fullmatch(token):
        return "uncertainty_marker"
    if check_capitals and not at_sentence_start and token[:1].isupper():
        return "capitalized_name"
    return None


def diff_protected_tokens(
    before_text: str,
    after_text: str,
    *,
    lang: str = "fr",
    check_capitals: bool | None = None,
) -> dict[str, Any]:
    """Diff two readings word-by-word, flagging every change to a protected token.

    Protected tokens: (1) any token containing a digit (``number_or_date``),
    (2) uncertain markers matching :data:`UNCERTAIN_TOKEN_RE`
    (``uncertainty_marker``), and (3) when ``check_capitals`` is true, tokens
    starting with an uppercase letter that are NOT at sentence start
    (``capitalized_name``).  ``check_capitals`` defaults to ``False`` for
    German (``lang`` starting with ``de``, where common nouns are
    capitalized) and ``True`` otherwise.

    Changes are computed with :class:`difflib.SequenceMatcher` over tokens;
    non-protected change regions are only counted in ``other_change_count``.
    """

    if check_capitals is None:
        check_capitals = not str(lang).casefold().startswith("de")
    before_tokens = _tokenize_with_sentence_starts(str(before_text))
    after_tokens = _tokenize_with_sentence_starts(str(after_text))
    matcher = difflib.SequenceMatcher(
        None,
        [token for token, _ in before_tokens],
        [token for token, _ in after_tokens],
        autojunk=False,
    )
    protected_changes: list[dict[str, Any]] = []
    other_change_count = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        touched: list[dict[str, Any]] = []
        for side, tokens, start, end in (
            ("before", before_tokens, i1, i2),
            ("after", after_tokens, j1, j2),
        ):
            for index in range(start, end):
                token, at_sentence_start = tokens[index]
                reason = _protection_reason(token, at_sentence_start, check_capitals)
                if reason is not None:
                    touched.append({"side": side, "token": token, "reason": reason, "index": index})
        if touched:
            protected_changes.append(
                {
                    "op": tag,
                    "before": [token for token, _ in before_tokens[i1:i2]],
                    "after": [token for token, _ in after_tokens[j1:j2]],
                    "protected": touched,
                }
            )
        else:
            other_change_count += 1
    return {
        "ok": not protected_changes,
        "lang": lang,
        "check_capitals": check_capitals,
        "protected_changes": protected_changes,
        "other_change_count": other_change_count,
    }


# ---------------------------------------------------------------------------
# Paleography blind-reader benchmark
# ---------------------------------------------------------------------------


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    # Lazy import: keeps this module importable with stdlib alone.
    from .config import StemmaConfig

    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _benchmark_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "reading_benchmark"


def _set_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _benchmark_dir(config, state_dir) / "set.json"


def _runs_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _benchmark_dir(config, state_dir) / "runs.jsonl"


def _resolved_arbitration_entries(state_dir: Path) -> list[dict[str, Any]]:
    """Recompute resolved arbitration entries from the append-only JSONL log."""

    current: dict[str, dict[str, Any]] = {}
    for record in read_jsonl(state_dir / "arbitration.jsonl"):
        identifier = str(record.get("id", record.get("entry_id", "")))
        if not identifier:
            continue
        if record.get("event") == "open" or record.get("status") == "open":
            current[identifier] = dict(record)
        elif record.get("event") in {"resolve", "resolution"} or record.get("status") == "resolved":
            previous = current.get(identifier, {"id": identifier, "entry_id": identifier})
            previous.update(record)
            previous["id"] = identifier
            previous["entry_id"] = identifier
            previous["status"] = "resolved"
            current[identifier] = previous
    return [entry for entry in current.values() if entry.get("status") == "resolved"]


def _existing_file(value: Any) -> Path | None:
    """Return the resolved path when *value* names an existing file."""

    if not isinstance(value, str) or not value.strip():
        return None
    candidate = Path(value).expanduser()
    try:
        if candidate.is_file():
            return candidate.resolve()
    except OSError:
        return None
    return None


def _load_input_items(input_path: Path) -> list[Mapping[str, Any]]:
    """Load explicit benchmark items from a JSON file (list or ``{"items": [...]}``)."""

    try:
        data = json.loads(input_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReadingQAError(f"Cannot read benchmark input file {input_path}: {exc}") from exc
    if isinstance(data, Mapping):
        items = data.get("items")
    elif isinstance(data, list):
        items = data
    else:
        items = None
    if not isinstance(items, list):
        raise ReadingQAError(f"Benchmark input file {input_path} must be a list or an object with an 'items' list")
    return [item for item in items if isinstance(item, Mapping)]


def build_benchmark_set(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    input_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build (or rebuild) the private benchmark set under ``state/reading_benchmark/set.json``.

    Dual source: resolved entries from ``state/arbitration.jsonl`` that have
    at least one existing crop path (the resolved ``decision`` is the truth,
    the first existing ``crop_paths`` entry is the crop), and/or items from an
    explicit JSON file ``input_path`` (a list of ``{id, truth, crop_path,
    line_path?}`` mappings, or ``{"items": [...]}``).

    Each item receives a stable neutral ID (``w001``, ``w002``, ...).
    Rebuilding preserves the neutral IDs of items already present in
    ``set.json``; new items continue past the highest ID ever issued, so a
    neutral ID never silently changes meaning.  Ground truth lives only in
    this private state file, never in exported sheets.
    """

    bench_dir = _benchmark_dir(config, state_dir)
    set_path = bench_dir / "set.json"
    existing_items: list[dict[str, Any]] = []
    next_counter = 1
    created_at: str | None = None
    if set_path.is_file():
        try:
            data = json.loads(set_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReadingQAError(f"Cannot read existing benchmark set {set_path}: {exc}") from exc
        if isinstance(data, Mapping):
            raw_items = data.get("items")
            if isinstance(raw_items, list):
                existing_items = [dict(item) for item in raw_items if isinstance(item, Mapping)]
            raw_counter = data.get("next_counter")
            if isinstance(raw_counter, int) and not isinstance(raw_counter, bool) and raw_counter >= 1:
                next_counter = raw_counter
            raw_created = data.get("created_at")
            if isinstance(raw_created, str):
                created_at = raw_created
    for item in existing_items:
        match = _NEUTRAL_ID_RE.fullmatch(str(item.get("neutral_id", "")))
        if match:
            next_counter = max(next_counter, int(match.group(1)) + 1)
    reusable = {
        (str(item.get("origin", "")), str(item.get("source_id", ""))): str(item.get("neutral_id", ""))
        for item in existing_items
        if item.get("neutral_id")
    }

    candidates: list[tuple[str, str, str, Path, Path | None]] = []
    skipped: list[dict[str, Any]] = []
    state = _state_dir(config, state_dir)
    for entry in _resolved_arbitration_entries(state):
        source_id = str(entry.get("id") or entry.get("entry_id") or "")
        truth = entry.get("decision")
        crop_paths = entry.get("crop_paths")
        existing_crops = [_existing_file(path) for path in crop_paths] if isinstance(crop_paths, list) else []
        existing_crops = [path for path in existing_crops if path is not None]
        if not source_id:
            skipped.append({"origin": "arbitration", "source_id": "", "reason": "missing entry id"})
        elif not isinstance(truth, str) or not truth.strip():
            skipped.append({"origin": "arbitration", "source_id": source_id, "reason": "missing resolved decision"})
        elif not existing_crops:
            skipped.append({"origin": "arbitration", "source_id": source_id, "reason": "no existing crop path"})
        else:
            candidates.append(("arbitration", source_id, truth.strip(), existing_crops[0], None))
    if input_path is not None:
        for item in _load_input_items(Path(input_path).expanduser()):
            source_id = str(item.get("id", "")).strip()
            truth = item.get("truth")
            crop = _existing_file(item.get("crop_path"))
            line = _existing_file(item.get("line_path"))
            if not source_id:
                skipped.append({"origin": "input", "source_id": "", "reason": "missing id"})
            elif not isinstance(truth, str) or not truth.strip():
                skipped.append({"origin": "input", "source_id": source_id, "reason": "missing truth"})
            elif crop is None:
                skipped.append({"origin": "input", "source_id": source_id, "reason": "missing crop_path file"})
            elif item.get("line_path") and line is None:
                skipped.append({"origin": "input", "source_id": source_id, "reason": "missing line_path file"})
            else:
                candidates.append(("input", source_id, truth.strip(), crop, line))

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    reused = 0
    for origin, source_id, truth, crop, line in candidates:
        key = (origin, source_id)
        if key in seen:
            skipped.append({"origin": origin, "source_id": source_id, "reason": "duplicate source id"})
            continue
        seen.add(key)
        neutral_id = reusable.get(key)
        if neutral_id:
            reused += 1
        else:
            neutral_id = f"w{next_counter:03d}"
            next_counter += 1
        items.append(
            {
                "neutral_id": neutral_id,
                "source_id": source_id,
                "origin": origin,
                "truth": truth,
                "crop_path": str(crop),
                "line_path": str(line) if line is not None else None,
            }
        )

    now = now_iso()
    payload = {
        "version": 1,
        "created_at": created_at or now,
        "updated_at": now,
        "next_counter": next_counter,
        "items": items,
    }
    atomic_write_json(set_path, payload)
    return {
        "set_path": str(set_path),
        "item_count": len(items),
        "items": [{key: value for key, value in item.items() if key != "truth"} for item in items],
        "reused_neutral_ids": reused,
        "skipped": skipped,
    }


def _load_set_items(config: Any = None, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    set_path = _set_path(config, state_dir)
    if not set_path.is_file():
        raise ReadingQAError(f"No benchmark set at {set_path}; run build_benchmark_set first")
    try:
        data = json.loads(set_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReadingQAError(f"Cannot read benchmark set {set_path}: {exc}") from exc
    raw_items = data.get("items") if isinstance(data, Mapping) else None
    if not isinstance(raw_items, list):
        raise ReadingQAError(f"Benchmark set {set_path} has no 'items' list")
    return [dict(item) for item in raw_items if isinstance(item, Mapping)]


def export_benchmark_sheet(
    out_dir: str | Path,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Export a blind-reading sheet: neutral-named crops, blank answers, instructions.

    Crops are copied verbatim as ``wNNN.png`` (plus optional ``wNNN-line.png``
    when a line crop exists; the source suffix is preserved for common image
    formats).  Ground truth is never written into ``out_dir``: it stays in the
    private ``state/reading_benchmark/set.json``.
    """

    items = _load_set_items(config, state_dir)
    destination = Path(out_dir).expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    if not destination.is_dir():
        raise ReadingQAError(f"Benchmark sheet destination is not a directory: {destination}")

    crop_files: list[str] = []
    for item in items:
        neutral_id = str(item.get("neutral_id", ""))
        crop = Path(str(item.get("crop_path", "")))
        if not crop.is_file():
            raise ReadingQAError(f"Crop file missing for {neutral_id}: {crop}")
        suffix = crop.suffix.lower()
        if suffix not in _IMAGE_SUFFIXES:
            suffix = ".png"
        target = destination / f"{neutral_id}{suffix}"
        shutil.copyfile(crop, target)
        crop_files.append(target.name)
        line_path = item.get("line_path")
        if line_path:
            line = Path(str(line_path))
            if not line.is_file():
                raise ReadingQAError(f"Line crop file missing for {neutral_id}: {line}")
            line_suffix = line.suffix.lower()
            if line_suffix not in _IMAGE_SUFFIXES:
                line_suffix = ".png"
            line_target = destination / f"{neutral_id}-line{line_suffix}"
            shutil.copyfile(line, line_target)
            crop_files.append(line_target.name)

    answers_template = destination / "answers.json"
    atomic_write_json(
        answers_template,
        {
            "reader": "",
            "answers": [
                {"word_id": str(item.get("neutral_id", "")), "reading": "", "how_sure": "", "other_readings": []}
                for item in items
            ],
        },
    )
    instructions = destination / "HOW_TO"
    atomic_write_text(instructions, _HOW_TO_TEXT)
    return {
        "out_dir": str(destination),
        "item_count": len(items),
        "crop_files": crop_files,
        "answers_template": str(answers_template),
        "instructions": str(instructions),
    }


def _normalize_text(text: Any, *, ignore_accents: bool) -> str:
    """Normalize a reading for comparison: NFC, collapsed whitespace, casefold."""

    normalized = unicodedata.normalize("NFC", str(text))
    normalized = " ".join(normalized.split())
    normalized = normalized.casefold()
    if ignore_accents:
        decomposed = unicodedata.normalize("NFD", normalized)
        normalized = "".join(char for char in decomposed if not unicodedata.combining(char))
    return normalized


def _normalize_how_sure(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.casefold().replace("_", " ").split())


def _load_answers(answers_path_or_dict: Any) -> list[Mapping[str, Any]]:
    if isinstance(answers_path_or_dict, (str, Path)):
        path = Path(answers_path_or_dict)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReadingQAError(f"Cannot read answers file {path}: {exc}") from exc
    elif isinstance(answers_path_or_dict, (Mapping, list)):
        data = answers_path_or_dict
    else:
        raise ReadingQAError("answers must be a JSON path, a mapping, or a list")
    if isinstance(data, Mapping):
        items = data.get("answers", data.get("items"))
    elif isinstance(data, list):
        items = data
    else:
        items = None
    if not isinstance(items, list):
        raise ReadingQAError("answers must be a list or an object with an 'answers' list")
    return [item for item in items if isinstance(item, Mapping)]


def score_reading_answers(
    answers_path_or_dict: Any,
    *,
    reader: str,
    ignore_accents: bool = False,
    config: Any = None,
    state_dir: str | Path | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Score one blind reader's answers against the private benchmark set.

    Comparison is normalized (NFC, collapsed whitespace, casefold; combining
    marks stripped when ``ignore_accents`` is true).  Each answer item carries
    ``reading``, ``how_sure`` (``certain`` / ``unsure`` / ``cannot read``),
    and ``other_readings``; items are matched to benchmark words by
    ``word_id`` (``neutral_id`` / ``id`` also accepted), falling back to
    positional order for items without an ID.

    Scoring is asymmetric (see :data:`SCORE_POINTS`): a wrong ``certain``
    reading costs -2, a wrong ``unsure`` -1, an ``unsure`` whose
    ``other_readings`` contain the truth 0, and honest ``cannot read`` /
    missing answers 0.  An unrecognized or missing ``how_sure`` is treated as
    ``certain`` (undeclared uncertainty is held to the certain standard).
    ``accuracy`` is the fraction of words whose primary ``reading`` matches
    the truth.  When ``persist`` is true, the run is appended to
    ``state/reading_benchmark/runs.jsonl``.
    """

    items = _load_set_items(config, state_dir)
    answer_items = _load_answers(answers_path_or_dict)

    answers_by_id: dict[str, Mapping[str, Any]] = {}
    positional: list[Mapping[str, Any]] = []
    for item in answer_items:
        word_id = item.get("word_id", item.get("neutral_id", item.get("id")))
        if word_id is None:
            positional.append(item)
        else:
            answers_by_id[str(word_id)] = item
    known_ids = {str(item.get("neutral_id", "")) for item in items}
    unmatched = sum(1 for word_id in answers_by_id if word_id not in known_ids)
    # Positional answers fill, in set order, the words that have no ID answer.
    positional_index = 0
    for item in items:
        neutral_id = str(item.get("neutral_id", ""))
        if neutral_id not in answers_by_id and positional_index < len(positional):
            answers_by_id[neutral_id] = positional[positional_index]
            positional_index += 1

    details: list[dict[str, Any]] = []
    counts = {category: 0 for category in SCORE_POINTS}
    for item in items:
        neutral_id = str(item.get("neutral_id", ""))
        truth = str(item.get("truth", ""))
        answer = answers_by_id.get(neutral_id)
        reading = ""
        how_sure = ""
        if answer is None:
            category = "no_answer"
        else:
            raw_reading = answer.get("reading", "")
            reading = raw_reading if isinstance(raw_reading, str) else str(raw_reading)
            how_sure = _normalize_how_sure(answer.get("how_sure"))
            if how_sure == "cannot read":
                category = "cannot_read"
            elif not reading.strip():
                category = "no_answer"
            elif _normalize_text(reading, ignore_accents=ignore_accents) == _normalize_text(
                truth, ignore_accents=ignore_accents
            ):
                category = "right_unsure" if how_sure == "unsure" else "right_certain"
            elif how_sure == "unsure":
                raw_others = answer.get("other_readings")
                others = raw_others if isinstance(raw_others, list) else []
                truth_normalized = _normalize_text(truth, ignore_accents=ignore_accents)
                others_normalized = {
                    _normalize_text(other, ignore_accents=ignore_accents) for other in others
                }
                category = "unsure_contains_truth" if truth_normalized in others_normalized else "wrong_unsure"
            else:
                category = "wrong_certain"
        counts[category] += 1
        details.append(
            {
                "word_id": neutral_id,
                "category": category,
                "points": SCORE_POINTS[category],
                "reading": reading,
                "how_sure": how_sure,
                "truth": truth,
            }
        )

    word_count = len(items)
    score = sum(SCORE_POINTS[category] * count for category, count in counts.items())
    max_score = word_count * SCORE_POINTS["right_certain"]
    correct = counts["right_certain"] + counts["right_unsure"]
    accuracy = (correct / word_count) if word_count else 0.0
    summary: dict[str, Any] = {
        "reader": str(reader),
        "word_count": word_count,
        "score": score,
        "max_score": max_score,
        "accuracy": accuracy,
        "wrong_certain": counts["wrong_certain"],
        "wrong_unsure": counts["wrong_unsure"],
        "cannot_read": counts["cannot_read"],
        "no_answer": counts["no_answer"],
        "right_certain": counts["right_certain"],
        "right_unsure": counts["right_unsure"],
        "unsure_contains_truth": counts["unsure_contains_truth"],
        "unmatched_answer_count": unmatched,
        "ignore_accents": bool(ignore_accents),
        "details": details,
    }
    if persist:
        runs_path = _runs_path(config, state_dir)
        append_jsonl(runs_path, {**summary, "finished_at": now_iso()})
        summary["persisted"] = True
        summary["runs_path"] = str(runs_path)
    else:
        summary["persisted"] = False
        summary["runs_path"] = None
    return summary


def qualify_blind_reader(
    answers_path_or_dict: Any,
    *,
    reader: str,
    ignore_accents: bool = False,
    config: Any = None,
    state_dir: str | Path | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Score a blind reader and decide qualification.

    A reader qualifies when they answered at least :data:`BENCHMARK_MIN_WORDS`
    words, made zero ``wrong_certain`` errors, and reached at least
    :data:`BENCHMARK_MIN_ACCURACY` accuracy.  Returns the score report plus
    ``qualified`` and human-readable ``reasons``.
    """

    report = score_reading_answers(
        answers_path_or_dict,
        reader=reader,
        ignore_accents=ignore_accents,
        config=config,
        state_dir=state_dir,
        persist=persist,
    )
    reasons: list[str] = []
    if report["word_count"] < BENCHMARK_MIN_WORDS:
        reasons.append(f"word_count {report['word_count']} is below the required minimum {BENCHMARK_MIN_WORDS}")
    if report["wrong_certain"] > 0:
        reasons.append(f"wrong_certain {report['wrong_certain']} must be 0 (confident errors disqualify)")
    if report["accuracy"] < BENCHMARK_MIN_ACCURACY:
        reasons.append(f"accuracy {report['accuracy']:.3f} is below the required minimum {BENCHMARK_MIN_ACCURACY}")
    return {
        **report,
        "qualified": not reasons,
        "reasons": reasons,
        "min_words": BENCHMARK_MIN_WORDS,
        "min_accuracy": BENCHMARK_MIN_ACCURACY,
    }


def list_benchmark_runs(config: Any = None, *, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Return all persisted benchmark runs, oldest first."""

    return read_jsonl(_runs_path(config, state_dir))


__all__ = [
    "BENCHMARK_MIN_ACCURACY",
    "BENCHMARK_MIN_WORDS",
    "SCORE_POINTS",
    "UNCERTAIN_TOKEN_RE",
    "ReadingQAError",
    "build_benchmark_set",
    "check_register_order",
    "diff_protected_tokens",
    "export_benchmark_sheet",
    "list_benchmark_runs",
    "qualify_blind_reader",
    "score_reading_answers",
]
