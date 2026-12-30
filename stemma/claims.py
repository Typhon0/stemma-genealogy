"""Event-sourced genealogy claims with verifiable, append-only evidence.

Claims live in ``state/claims.jsonl``.  The log is the authority; current
claim state is always reconstructed by :func:`project_claims` rather than by
mutating earlier events.  Source quotes are checked against a confined transcript
on disk, including ordered quote windows and uncertain-reading intervals.

Adapted from ideas in the ethical-genealogy-agent-kit project
(MIT License, commit d4785f2).
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import RepoGuard, RepoGuardError, StemmaConfig
from .reading_qa import UNCERTAIN_TOKEN_RE
from .state_io import locked_jsonl_transaction, now_iso, read_jsonl

CLAIM_KINDS = ("parent", "birth", "marriage", "death", "residence", "other")
CLAIM_STATUSES = ("open", "proved", "refuted")
CLAIM_EVENTS = ("claim_created", "source_added", "review_added", "status_changed")
DEFAULT_MAX_GAP_CHARS = 600

_CLAIM_ID_RE = re.compile(r"^K(\d+)$")
_EVENT_METADATA_KEYS = {"event", "event_id", "ts", "claim_id", "payload"}


class ClaimError(ValueError):
    """Raised when a claim event or its evidence is invalid."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_claim",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


def _normalize_for_match(text: str) -> str:
    """Normalize text without changing the coordinates used for matching."""

    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _context(config: Any = None, state_dir: str | Path | None = None) -> tuple[StemmaConfig, Path, Path]:
    """Return ``(config, state directory, repository root)`` for an API call."""

    explicit_state = Path(state_dir).expanduser().resolve() if state_dir is not None else None
    if isinstance(config, StemmaConfig):
        cfg = config
    elif config is not None:
        cfg = StemmaConfig.load(config)
    elif explicit_state is not None:
        cfg = StemmaConfig.load(explicit_state, required=False)
        if cfg.config_file is None:
            # An explicit directory named ``state`` is conventionally a
            # repository child.  Otherwise it is the root of a small standalone
            # state fixture, which keeps the API useful without a YAML file.
            root = explicit_state.parent if explicit_state.name == "state" else explicit_state
            cfg = StemmaConfig(root=root, paths={"state": str(explicit_state)})
    else:
        cfg = StemmaConfig.load(None)
    state = explicit_state if explicit_state is not None else cfg.state_path.resolve()
    return cfg, state, cfg.root.resolve()


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _context(config, state_dir)[1]


def _log_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "claims.jsonl"


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ClaimError(f"{field} must be a non-empty string", code="invalid_" + field)
    return value.strip()


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ClaimError(f"{field} must be a string or None", code="invalid_" + field)
    return value.strip() or None


def _validate_generation(generation: Any) -> int | None:
    if generation is None:
        return None
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise ClaimError("generation must be a non-negative integer or None", code="invalid_generation")
    return generation


def _validate_max_gap(max_gap_chars: Any) -> int:
    if isinstance(max_gap_chars, bool) or not isinstance(max_gap_chars, int) or max_gap_chars < 0:
        raise ClaimError("max_gap_chars must be a non-negative integer", code="invalid_max_gap_chars")
    return max_gap_chars


def _clean_quotes(quotes: str | Sequence[str]) -> list[str]:
    """Return non-empty quote strings, rejecting ellipsis and invalid input."""

    if isinstance(quotes, str):
        raw_quotes = [quotes]
    elif isinstance(quotes, Sequence) and not isinstance(quotes, (bytes, bytearray)):
        raw_quotes = list(quotes)
    else:
        raise ClaimError("quotes must be a string or a sequence of strings", code="invalid_quotes")
    if not raw_quotes:
        raise ClaimError("at least one quote is required", code="empty_quotes")
    cleaned: list[str] = []
    for quote in raw_quotes:
        if not isinstance(quote, str):
            raise ClaimError("every quote must be a string", code="invalid_quotes")
        if "..." in quote or "…" in quote:
            raise ClaimError("ellipsis is not allowed in an exact quote", code="invalid_quote_ellipsis")
        value = quote.strip()
        if not value or not _normalize_for_match(value):
            raise ClaimError("quote segments must not be empty", code="empty_quote")
        cleaned.append(value)
    return cleaned


def _word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _occurrence_spans(flat: str, segment: str) -> list[tuple[int, int]]:
    """Find literal occurrences with boundaries only at alphanumeric edges."""

    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        found = flat.find(segment, start)
        if found < 0:
            return spans
        end = found + len(segment)
        left_ok = not _word_char(segment[0]) or found == 0 or not _word_char(flat[found - 1])
        right_ok = not _word_char(segment[-1]) or end == len(flat) or not _word_char(flat[end])
        if left_ok and right_ok:
            spans.append((found, end))
        start = found + 1


def _overlap_count(span: tuple[int, int], uncertain: Sequence[tuple[int, int]]) -> int:
    start, end = span
    return sum(1 for uncertain_start, uncertain_end in uncertain if start < uncertain_end and uncertain_start < end)


def _chain_cost(chain: tuple[int, int, tuple[tuple[int, int], ...]]) -> tuple[Any, ...]:
    return chain[0], chain[1], chain[2]


def _best_ordered_chain(
    occurrences: Sequence[Sequence[tuple[int, int]]],
    uncertain: Sequence[tuple[int, int]],
    max_gap_chars: int,
) -> tuple[tuple[int, int], ...] | None:
    """Find the best bounded chain, preferring no uncertain interval overlap."""

    if not occurrences or any(not spans for spans in occurrences):
        return None
    states: list[tuple[int, int, tuple[tuple[int, int], ...]]] = [
        (_overlap_count(span, uncertain), 0, (span,)) for span in occurrences[0]
    ]
    for spans in occurrences[1:]:
        next_states: list[tuple[int, int, tuple[tuple[int, int], ...]]] = []
        for span in spans:
            candidates: list[tuple[int, int, tuple[tuple[int, int], ...]]] = []
            for previous in states:
                previous_end = previous[2][-1][1]
                gap = span[0] - previous_end
                if gap < 0 or gap > max_gap_chars:
                    continue
                candidates.append(
                    (
                        previous[0] + _overlap_count(span, uncertain),
                        previous[1] + gap,
                        previous[2] + (span,),
                    )
                )
            if candidates:
                next_states.append(min(candidates, key=_chain_cost))
        states = next_states
        if not states:
            return None
    return min(states, key=_chain_cost)[2]


def _span_lists(spans: Sequence[tuple[int, int]]) -> list[list[int]]:
    return [[start, end] for start, end in spans]


def verify_quotes_in_text(
    quotes: Sequence[str] | str,
    transcript_text: str,
    *,
    max_gap_chars: int = DEFAULT_MAX_GAP_CHARS,
) -> dict[str, Any]:
    """Verify exact quote segments in order within a bounded character window.

    Matching and uncertainty detection both use the same NFC/casefolded,
    whitespace-collapsed transcript.  A chain with no overlap with an
    ``UNCERTAIN_TOKEN_RE`` span is preferred; if every valid chain touches an
    uncertain span, the result is ``unsure_word`` rather than ``quote_found``.
    """

    max_gap = _validate_max_gap(max_gap_chars)
    cleaned = _clean_quotes(quotes)
    if not isinstance(transcript_text, str):
        raise ClaimError("transcript_text must be a string", code="invalid_transcript")
    flat = _normalize_for_match(transcript_text)
    normalized_quotes = [_normalize_for_match(quote) for quote in cleaned]
    uncertain = [(match.start(), match.end()) for match in UNCERTAIN_TOKEN_RE.finditer(flat)]
    occurrences = [_occurrence_spans(flat, segment) for segment in normalized_quotes]
    chain = _best_ordered_chain(occurrences, uncertain, max_gap)
    result: dict[str, Any] = {
        "status": "quote_not_found",
        "spans": [],
        "matched_spans": [],
        "matched": [],
        "matches": [],
        "occurrences": [_span_lists(spans) for spans in occurrences],
        "uncertain_spans": _span_lists(uncertain),
        "overlaps": [],
        "max_gap_chars": max_gap,
    }
    if chain is None:
        result["reason"] = "no ordered chain within max_gap_chars"
        result["missing_quotes"] = [cleaned[index] for index, spans in enumerate(occurrences) if not spans]
        return result

    spans = list(chain)
    overlaps = [
        {
            "segment_index": index,
            "segment_start": start,
            "segment_end": end,
            "uncertain_start": uncertain_start,
            "uncertain_end": uncertain_end,
        }
        for index, (start, end) in enumerate(spans)
        for uncertain_start, uncertain_end in uncertain
        if start < uncertain_end and uncertain_start < end
    ]
    quote_has_marker = any(UNCERTAIN_TOKEN_RE.search(quote) for quote in normalized_quotes)
    status = "unsure_word" if overlaps or quote_has_marker else "quote_found"
    matches = [
        {"quote": cleaned[index], "start": start, "end": end}
        for index, (start, end) in enumerate(spans)
    ]
    result.update(
        {
            "status": status,
            "spans": _span_lists(spans),
            "matched_spans": _span_lists(spans),
            "matched": _span_lists(spans),
            "matches": matches,
            "overlaps": overlaps,
            "reason": "uncertain reading overlap" if status == "unsure_word" else "",
        }
    )
    return result


def _resolve_text_path(text_path: str | Path, root: Path) -> Path:
    """Resolve a regular transcript file while refusing traversal and symlinks."""

    if not isinstance(text_path, (str, Path)) or not str(text_path).strip():
        raise ClaimError("text_path must be a non-empty path", code="invalid_text_path")
    raw = Path(text_path).expanduser()
    if ".." in raw.parts:
        raise ClaimError("text_path must not contain '..'", code="path_traversal")
    boundary = root.expanduser().resolve()
    candidate = raw if raw.is_absolute() else boundary / raw
    candidate = Path(os.path.abspath(candidate))
    try:
        resolved = RepoGuard(root=boundary).assert_under(candidate, boundary)
    except (RepoGuardError, OSError, RuntimeError) as exc:
        raise ClaimError(f"text_path escapes the repository root: {candidate}", code="path_outside_root") from exc

    # Check the unresolved path as well as the resolved path: a symlink that
    # points back inside the root is still refused, and dangling links cannot
    # hide behind Path.resolve().
    current = candidate
    while current.is_relative_to(boundary):
        if current.is_symlink():
            raise ClaimError(f"symlinked text_path component is refused: {current}", code="symlink_path")
        if current == boundary:
            break
        current = current.parent
    try:
        mode = os.lstat(resolved).st_mode
    except FileNotFoundError as exc:
        raise ClaimError(f"transcript file does not exist: {resolved}", code="missing_text_file") from exc
    except OSError as exc:
        raise ClaimError(f"cannot inspect transcript file: {resolved}", code="invalid_text_path") from exc
    if not stat.S_ISREG(mode):
        raise ClaimError(f"transcript path is not a regular file: {resolved}", code="invalid_text_path")
    return resolved


def _read_transcript(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeError) as exc:
        raise ClaimError(f"cannot read transcript file: {path}", code="unreadable_text_file") from exc


def _prepare_source(
    *,
    source_id: Any,
    quotes: str | Sequence[str],
    text_path: str | Path,
    origin: Any,
    independence_group: Any,
    supersedes_source_id: Any,
    max_gap_chars: Any,
    root: Path,
) -> dict[str, Any]:
    identifier = _required_text(source_id, "source_id")
    origin_value = _required_text(origin, "origin")
    group = _optional_text(independence_group, "independence_group")
    supersedes = _optional_text(supersedes_source_id, "supersedes_source_id")
    max_gap = _validate_max_gap(max_gap_chars)
    cleaned = _clean_quotes(quotes)
    path = _resolve_text_path(text_path, root)
    verification = verify_quotes_in_text(cleaned, _read_transcript(path), max_gap_chars=max_gap)
    if verification["status"] == "quote_not_found":
        raise ClaimError(
            f"quotes for source {identifier!r} were not found in the transcript",
            code="quote_not_found",
            details={"source_id": identifier, "verification": verification},
        )
    return {
        "source_id": identifier,
        "quotes": cleaned,
        "text_path": str(path),
        "origin": origin_value,
        "independence_group": group,
        "supersedes_source_id": supersedes,
        "is_superseding": bool(supersedes),
        "max_gap_chars": max_gap,
        "verification": verification,
    }


def _make_event(event: str, claim_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event": event,
        "event_id": uuid4().hex,
        "ts": now_iso(),
        "claim_id": claim_id,
        "payload": deepcopy(dict(payload)),
    }


def _event_payload(event: Mapping[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    if isinstance(payload, Mapping):
        return deepcopy(dict(payload))
    return deepcopy({key: value for key, value in event.items() if key not in _EVENT_METADATA_KEYS})


def _nested_payload(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    nested = payload.get(key)
    if not isinstance(nested, Mapping):
        return dict(payload)
    merged = dict(payload)
    merged.update(deepcopy(dict(nested)))
    return merged


def _event_claim_id(event: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    value = event.get("claim_id") or payload.get("claim_id") or payload.get("id") or ""
    return str(value).strip()


def _new_claim(claim_id: str) -> dict[str, Any]:
    return {
        "id": claim_id,
        "claim_id": claim_id,
        "statement": "",
        "kind": "other",
        "generation": None,
        "status": "open",
        "reason": "",
        "one_origin_because": "",
        "sources": [],
        "active_sources": [],
        "reviews": [],
        "status_history": [],
        "refutation_reason": "",
        "refuted_event_index": None,
        "reopened_from_refuted": False,
        "reopen_event_index": None,
        "reopened_event_index": None,
        "has_new_source_since_reopen": False,
        "distinct_origins": [],
        "distinct_origin_count": 0,
    }


def _project_quotes(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [str(item) for item in value]
    return []


def _origin_key(source: Mapping[str, Any]) -> str:
    group = source.get("independence_group")
    value = group if isinstance(group, str) and group.strip() else source.get("origin")
    if value is None:
        return ""
    return _normalize_for_match(str(value)).strip()


def _source_identifier(source: Mapping[str, Any]) -> str:
    return str(source.get("source_id") or source.get("id") or "").strip()


def project_claims(events: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Project an event sequence into deterministic current claim state.

    Reviews are evidence about a claim, never status changes.  Supersession is
    applied in a second pass so even a hand-written forward reference cannot
    make a superseded source appear active.
    """

    claims: dict[str, dict[str, Any]] = {}
    superseded: dict[str, dict[str, list[tuple[str, str, int]]]] = {}
    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            continue
        event_kind = event.get("event")
        if event_kind not in CLAIM_EVENTS:
            continue
        payload = _event_payload(event)
        claim_id = _event_claim_id(event, payload)
        if not claim_id:
            continue
        claim = claims.setdefault(claim_id, _new_claim(claim_id))
        if event_kind == "claim_created":
            data = _nested_payload(payload, "claim")
            for field in ("statement", "kind", "generation", "status", "reason", "one_origin_because"):
                if field in data:
                    claim[field] = deepcopy(data[field])
            claim.setdefault("created_event_index", index)
            claim["created_event_id"] = event.get("event_id")
            claim["created_at"] = event.get("ts")
            claim["status_history"].append(
                {
                    "event_index": index,
                    "event_id": event.get("event_id"),
                    "status": claim["status"],
                    "reason": claim.get("reason", ""),
                }
            )
        elif event_kind == "source_added":
            data = _nested_payload(payload, "source")
            source = deepcopy(data)
            source["source_id"] = _source_identifier(data)
            source["quotes"] = _project_quotes(data.get("quotes"))
            supersedes_value = data.get("supersedes_source_id", data.get("supersedes"))
            supersedes_id = str(supersedes_value).strip() if supersedes_value else ""
            source["supersedes_source_id"] = supersedes_id or None
            source["is_superseding"] = bool(supersedes_id)
            source["superseded_by"] = None
            source["event_id"] = event.get("event_id")
            source["ts"] = event.get("ts")
            source["event_index"] = index
            claim["sources"].append(source)
            if supersedes_id:
                superseded.setdefault(claim_id, {}).setdefault(supersedes_id, []).append(
                    (source["source_id"], str(event.get("event_id") or ""), index)
                )
            reopen_index = claim.get("reopen_event_index")
            if reopen_index is not None and index > reopen_index and not supersedes_id:
                claim["has_new_source_since_reopen"] = True
        elif event_kind == "review_added":
            data = _nested_payload(payload, "review")
            review = deepcopy(data)
            review["event_id"] = event.get("event_id")
            review["ts"] = event.get("ts")
            review["event_index"] = index
            claim["reviews"].append(review)
        elif event_kind == "status_changed":
            data = _nested_payload(payload, "status_change")
            previous_status = claim.get("status", "open")
            new_status = data.get(
                "status",
                data.get("new_status", data.get("to_status", event.get("status"))),
            )
            if new_status not in CLAIM_STATUSES:
                continue
            if "reason" in data:
                claim["reason"] = deepcopy(data["reason"])
            if "one_origin_because" in data:
                claim["one_origin_because"] = deepcopy(data["one_origin_because"])
            claim["status"] = new_status
            if new_status == "refuted":
                claim["refutation_reason"] = deepcopy(claim.get("reason", ""))
                claim["refuted_event_index"] = index
            claim["status_history"].append(
                {
                    "event_index": index,
                    "event_id": event.get("event_id"),
                    "previous_status": previous_status,
                    "status": new_status,
                    "reason": claim.get("reason", ""),
                }
            )
            if previous_status == "refuted" and new_status == "open":
                claim["reopened_from_refuted"] = True
                claim["reopen_event_index"] = index
                claim["reopened_event_index"] = index
                claim["has_new_source_since_reopen"] = False

    for claim_id, claim in claims.items():
        markers = superseded.get(claim_id, {})
        for source in claim["sources"]:
            source_id = _source_identifier(source)
            changes = markers.get(source_id) or []
            if changes:
                latest = changes[-1]
                source["superseded_by"] = latest[0]
                source["superseded_by_event_id"] = latest[1] or None
                source["superseded_event_index"] = latest[2]
        active = [source for source in claim["sources"] if not source.get("superseded_by")]
        claim["active_sources"] = deepcopy(active)
        origins = sorted({key for source in active if (key := _origin_key(source))})
        claim["distinct_origins"] = origins
        claim["distinct_origin_count"] = len(origins)
        claim["all_distinct_origins"] = sorted(
            {key for source in claim["sources"] if (key := _origin_key(source))}
        )
    return claims


def _claim_for_update(claims: Mapping[str, dict[str, Any]], claim_id: Any) -> tuple[str, dict[str, Any]]:
    identifier = _required_text(claim_id, "claim_id")
    claim = claims.get(identifier)
    if claim is None:
        raise ClaimError(f"unknown claim: {identifier}", code="unknown_claim", details={"claim_id": identifier})
    return identifier, claim


def _next_claim_id(events: Sequence[Mapping[str, Any]]) -> str:
    highest = 0
    for event in events:
        if not isinstance(event, Mapping):
            continue
        payload = _event_payload(event)
        nested_claim = payload.get("claim")
        nested_values = (
            nested_claim.get("claim_id"),
            nested_claim.get("id"),
        ) if isinstance(nested_claim, Mapping) else (None, None)
        values = (
            event.get("claim_id"),
            payload.get("claim_id"),
            payload.get("id"),
            *nested_values,
        )
        for value in values:
            match = _CLAIM_ID_RE.fullmatch(str(value or "").strip())
            if match:
                highest = max(highest, int(match.group(1)))
    return f"K{highest + 1:03d}"


def _public_claim(claim: Mapping[str, Any]) -> dict[str, Any]:
    result = deepcopy(dict(claim))
    result["claim_id"] = result.get("id", result.get("claim_id", ""))
    return result


def _mutation_result(
    claim: Mapping[str, Any],
    appended: Sequence[Mapping[str, Any]],
    *,
    primary_index: int = -1,
    **extra: Any,
) -> dict[str, Any]:
    result = _public_claim(claim)
    result["claim"] = _public_claim(claim)
    result["events"] = deepcopy(list(appended))
    if appended:
        primary = appended[primary_index]
        result["event"] = primary.get("event")
        result["event_id"] = primary.get("event_id")
        result["payload"] = deepcopy(primary.get("payload", {}))
        result["record"] = deepcopy(dict(primary))
    result.update(deepcopy(extra))
    return result


def _source_result_fields(source: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "source_id",
        "quotes",
        "text_path",
        "origin",
        "independence_group",
        "supersedes_source_id",
        "is_superseding",
        "max_gap_chars",
        "verification",
    )
    return {key: deepcopy(source.get(key)) for key in keys}


def create_claim(
    statement: str,
    *,
    kind: str,
    generation: int | None = None,
    source_id: str,
    quotes: str | Sequence[str],
    text_path: str | Path,
    origin: str,
    independence_group: str | None = None,
    one_origin_because: str = "",
    max_gap_chars: int = DEFAULT_MAX_GAP_CHARS,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Create a claim and its initial source in one locked transaction."""

    statement_value = _required_text(statement, "statement")
    if kind not in CLAIM_KINDS:
        raise ClaimError(f"unknown claim kind: {kind!r}", code="invalid_kind")
    generation_value = _validate_generation(generation)
    max_gap = _validate_max_gap(max_gap_chars)
    origin_reason = _optional_text(one_origin_because, "one_origin_because") or ""
    _, state, root = _context(config, state_dir)
    path = state / "claims.jsonl"

    def transaction(existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
        claim_id = _next_claim_id(existing)
        source = _prepare_source(
            source_id=source_id,
            quotes=quotes,
            text_path=text_path,
            origin=origin,
            independence_group=independence_group,
            supersedes_source_id=None,
            max_gap_chars=max_gap,
            root=root,
        )
        created = _make_event(
            "claim_created",
            claim_id,
            {
                "statement": statement_value,
                "kind": kind,
                "generation": generation_value,
                "status": "open",
                "reason": "",
                "one_origin_because": origin_reason,
            },
        )
        added = _make_event("source_added", claim_id, source)
        return [created, added]

    appended = locked_jsonl_transaction(path, transaction)
    claim_id = str(appended[0]["claim_id"])
    claim = project_claims(read_jsonl(path))[claim_id]
    source = claim["sources"][0]
    return _mutation_result(
        claim,
        appended,
        primary_index=0,
        source=source,
        **_source_result_fields(source),
    )


def add_source(
    claim_id: str,
    *,
    source_id: str,
    quotes: str | Sequence[str],
    text_path: str | Path,
    origin: str,
    independence_group: str | None = None,
    supersedes_source_id: str | None = None,
    max_gap_chars: int = DEFAULT_MAX_GAP_CHARS,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a source, optionally superseding one source on the same claim."""

    max_gap = _validate_max_gap(max_gap_chars)
    _, state, root = _context(config, state_dir)
    path = state / "claims.jsonl"

    def transaction(existing: list[dict[str, Any]]) -> Mapping[str, Any]:
        identifier, claim = _claim_for_update(project_claims(existing), claim_id)
        source_identifier = _required_text(source_id, "source_id")
        if any(_source_identifier(source) == source_identifier for source in claim["sources"]):
            raise ClaimError(
                f"source already exists on {identifier}: {source_identifier}",
                code="duplicate_source_id",
            )
        supersedes = _optional_text(supersedes_source_id, "supersedes_source_id")
        if supersedes and not any(_source_identifier(source) == supersedes for source in claim["sources"]):
            raise ClaimError(
                f"superseded source {supersedes!r} does not exist on {identifier}",
                code="unknown_superseded_source",
            )
        source = _prepare_source(
            source_id=source_identifier,
            quotes=quotes,
            text_path=text_path,
            origin=origin,
            independence_group=independence_group,
            supersedes_source_id=supersedes,
            max_gap_chars=max_gap,
            root=root,
        )
        return _make_event("source_added", identifier, source)

    appended = locked_jsonl_transaction(path, transaction)
    identifier = str(appended[0]["claim_id"])
    claim = project_claims(read_jsonl(path))[identifier]
    source = next(source for source in claim["sources"] if _source_identifier(source) == str(source_id).strip())
    return _mutation_result(claim, appended, source=source, **_source_result_fields(source))


def add_review(
    claim_id: str,
    *,
    reviewer: str,
    kind: str,
    verdict: str,
    note: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a review without changing the claim's status."""

    reviewer_value = _required_text(reviewer, "reviewer")
    kind_value = _required_text(kind, "kind")
    verdict_value = _required_text(verdict, "verdict")
    if not isinstance(note, str):
        raise ClaimError("note must be a string", code="invalid_note")
    _, state, _ = _context(config, state_dir)
    path = state / "claims.jsonl"

    def transaction(existing: list[dict[str, Any]]) -> Mapping[str, Any]:
        identifier, _ = _claim_for_update(project_claims(existing), claim_id)
        return _make_event(
            "review_added",
            identifier,
            {
                "reviewer": reviewer_value,
                "kind": kind_value,
                "verdict": verdict_value,
                "note": note,
            },
        )

    appended = locked_jsonl_transaction(path, transaction)
    identifier = str(appended[0]["claim_id"])
    claim = project_claims(read_jsonl(path))[identifier]
    review = claim["reviews"][-1]
    return _mutation_result(claim, appended, review=review)


def _verify_source(source: Mapping[str, Any], root: Path) -> dict[str, Any]:
    quotes = _project_quotes(source.get("quotes"))
    path = _resolve_text_path(str(source.get("text_path") or ""), root)
    max_gap = _validate_max_gap(source.get("max_gap_chars", DEFAULT_MAX_GAP_CHARS))
    return verify_quotes_in_text(quotes, _read_transcript(path), max_gap_chars=max_gap)


def _proof_verification(claim: Mapping[str, Any], root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for source in claim["active_sources"]:
        try:
            verification = _verify_source(source, root)
        except ClaimError as exc:
            verification = {
                "status": "quote_not_found",
                "reason": str(exc),
                "error_code": exc.code,
                "spans": [],
                "matched_spans": [],
                "overlaps": [],
            }
        results.append({"source_id": _source_identifier(source), "source": source, "verification": verification})
    return results


def _proof_error(claim: Mapping[str, Any], results: Sequence[Mapping[str, Any]], one_origin: str) -> ClaimError | None:
    found = [item for item in results if item["verification"].get("status") == "quote_found"]
    unsure = [item for item in results if item["verification"].get("status") == "unsure_word"]
    if unsure:
        return ClaimError(
            "an active source contains an uncertain reading",
            code="unsure_word",
            details={"source_ids": [item["source_id"] for item in unsure]},
        )
    if not found:
        return ClaimError("proved requires at least one active quote_found source", code="no_verified_source")
    not_found = [item for item in results if item["verification"].get("status") != "quote_found"]
    if not_found:
        return ClaimError(
            "every active source must re-verify before proved",
            code="active_source_not_verified",
            details={"source_ids": [item["source_id"] for item in not_found]},
        )
    if claim.get("kind") == "parent":
        origins = {
            key
            for item in found
            if (key := _origin_key(item["source"]))
        }
        if len(origins) < 2 and not one_origin.strip():
            return ClaimError(
                "parent claims require two distinct origins or one_origin_because",
                code="distinct_origins_required",
                details={"distinct_origins": sorted(origins)},
            )
    return None


def set_claim_status(
    claim_id: str,
    status: str,
    *,
    reason: str = "",
    one_origin_because: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a status event after enforcing the claim's proof gates."""

    if status not in CLAIM_STATUSES:
        raise ClaimError(f"unknown claim status: {status!r}", code="invalid_status")
    if not isinstance(reason, str) or not isinstance(one_origin_because, str):
        raise ClaimError("reason and one_origin_because must be strings", code="invalid_status_reason")
    _, state, root = _context(config, state_dir)
    path = state / "claims.jsonl"

    def transaction(existing: list[dict[str, Any]]) -> Mapping[str, Any]:
        identifier, claim = _claim_for_update(project_claims(existing), claim_id)
        previous_status = str(claim.get("status", "open"))
        if status == "refuted" and not reason.strip():
            raise ClaimError("refuted requires a non-empty reason", code="reason_required")
        if status == "open" and previous_status == "refuted" and not reason.strip():
            raise ClaimError("reopening a refuted claim requires a non-empty reason", code="reason_required")
        verification_results: list[dict[str, Any]] = []
        effective_one_origin = one_origin_because or str(claim.get("one_origin_because") or "")
        if status == "proved":
            if previous_status == "refuted":
                raise ClaimError(
                    "a refuted claim must be reopened and receive new evidence before proved",
                    code="refuted_requires_reopen",
                )
            if claim.get("reopened_from_refuted") and not claim.get("has_new_source_since_reopen"):
                raise ClaimError(
                    "a reopened claim needs a new non-superseding source before proved",
                    code="new_source_required",
                )
            verification_results = _proof_verification(claim, root)
            problem = _proof_error(claim, verification_results, effective_one_origin)
            if problem is not None:
                raise problem
        payload: dict[str, Any] = {
            "status": status,
            "previous_status": previous_status,
            "reason": reason,
            "reopened": previous_status == "refuted" and status == "open",
        }
        if one_origin_because:
            payload["one_origin_because"] = one_origin_because
        if status == "proved":
            payload["verification"] = [
                {
                    "source_id": item["source_id"],
                    "status": item["verification"].get("status"),
                    "spans": item["verification"].get("spans", []),
                }
                for item in verification_results
            ]
        return _make_event("status_changed", identifier, payload)

    appended = locked_jsonl_transaction(path, transaction)
    identifier = str(appended[0]["claim_id"])
    claim = project_claims(read_jsonl(path))[identifier]
    return _mutation_result(claim, appended)


def check_claims(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Re-verify every active source against its current transcript on disk."""

    _, state, root = _context(config, state_dir)
    events = read_jsonl(state / "claims.jsonl")
    projected = project_claims(events)
    if claim_id is not None:
        identifier = str(claim_id)
        if identifier not in projected:
            return {
                "valid": False,
                "checked": 0,
                "issues": [{"code": "unknown_claim", "claim_id": identifier}],
                "claims": [],
            }
        projected = {identifier: projected[identifier]}
    issues: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    checked = 0
    for identifier, original in sorted(projected.items()):
        claim = deepcopy(original)
        verified_active: list[dict[str, Any]] = []
        verified_by_id: dict[str, dict[str, Any]] = {}
        for source in claim["active_sources"]:
            checked += 1
            source_identifier = _source_identifier(source)
            try:
                verification = _verify_source(source, root)
            except ClaimError as exc:
                verification = {
                    "status": "quote_not_found",
                    "reason": str(exc),
                    "error_code": exc.code,
                    "spans": [],
                    "matched_spans": [],
                    "overlaps": [],
                }
            source["current_verification"] = verification
            source["verification"] = verification
            verified_active.append(source)
            verified_by_id[source_identifier] = source
            if verification.get("status") != "quote_found":
                issues.append(
                    {
                        "code": verification.get("error_code") or verification.get("status"),
                        "claim_id": identifier,
                        "source_id": source_identifier,
                        "status": verification.get("status"),
                        "reason": verification.get("reason", ""),
                        "verification": verification,
                    }
                )
        claim["active_sources"] = verified_active
        for source in claim["sources"]:
            updated = verified_by_id.get(_source_identifier(source))
            if updated is not None:
                source["current_verification"] = deepcopy(updated["current_verification"])
                source["verification"] = deepcopy(updated["verification"])
        claim["valid"] = not any(issue["claim_id"] == identifier for issue in issues)
        claims.append(claim)
    return {
        "valid": not issues,
        "checked": checked,
        "claims_checked": len(claims),
        "issues": issues,
        "claims": claims,
    }


def _generation_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def claims_summary(config: Any = None, *, state_dir: str | Path | None = None) -> dict[str, Any]:
    """Return read-only status, generation, and generation-1 proximity stats."""

    _, state, _ = _context(config, state_dir)
    claims = project_claims(read_jsonl(state / "claims.jsonl"))
    by_status = {status: 0 for status in CLAIM_STATUSES}
    generations: dict[str, dict[str, Any]] = {}
    open_claims: list[dict[str, Any]] = []
    for identifier, claim in sorted(claims.items()):
        status = str(claim.get("status", "open"))
        if status not in by_status:
            status = "open"
        by_status[status] += 1
        generation = _generation_number(claim.get("generation"))
        generation_key = str(generation) if generation is not None else "unknown"
        bucket = generations.setdefault(
            generation_key,
            {"total": 0, "by_status": {item: 0 for item in CLAIM_STATUSES}, "claim_ids": []},
        )
        bucket["total"] += 1
        bucket["by_status"][status] += 1
        bucket["claim_ids"].append(identifier)
        if status == "open":
            distance = abs(generation - 1) if generation is not None else None
            open_claims.append(
                {
                    "id": identifier,
                    "claim_id": identifier,
                    "statement": claim.get("statement", ""),
                    "kind": claim.get("kind"),
                    "generation": claim.get("generation"),
                    "distance_to_generation_1": distance,
                }
            )
    open_claims.sort(
        key=lambda item: (
            item["distance_to_generation_1"] is None,
            item["distance_to_generation_1"] if item["distance_to_generation_1"] is not None else 0,
            item["id"],
        )
    )
    generation_list = [
        {"generation": key, **value} for key, value in sorted(generations.items(), key=lambda item: item[0])
    ]
    nearest_ids = [item["id"] for item in open_claims]
    return {
        "total": len(claims),
        "total_claims": len(claims),
        "by_status": by_status,
        "status_counts": dict(by_status),
        "by_generation": generations,
        "generation_breakdown": generation_list,
        "open_nearest_generation_1": open_claims,
        "open_claims_nearest_generation_1": deepcopy(open_claims),
        "open_near_generation_1": nearest_ids,
        "nearest_open_claim": open_claims[0] if open_claims else None,
    }


# The verb used by early callers; keep it as an alias, not a second code path.
add_claim = create_claim

__all__ = [
    "CLAIM_EVENTS",
    "CLAIM_KINDS",
    "CLAIM_STATUSES",
    "DEFAULT_MAX_GAP_CHARS",
    "ClaimError",
    "add_claim",
    "add_review",
    "add_source",
    "check_claims",
    "claims_summary",
    "create_claim",
    "project_claims",
    "set_claim_status",
    "verify_quotes_in_text",
]
