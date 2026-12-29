"""Append-only human arbitration for competing vision readings."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import StemmaConfig
from .state_io import append_jsonl, now_iso, read_jsonl

_ENTRY_ID = re.compile(r"^V\d{1,2}-C\d{1,2}$")


class ArbitrationError(ValueError):
    """Raised for invalid or conflicting arbitration records."""


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _log_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "arbitration.jsonl"


def add_entry(
    entry_id: str | Mapping[str, Any],
    field: str | None = None,
    question: str | None = None,
    readings: Sequence[Any] | None = None,
    crop_paths: Sequence[str] | None = None,
    gedcom_consequence: str = "",
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    reference: str | None = None,
    independence_group: str | None = None,
    independence_note: str | None = None,
) -> dict[str, Any]:
    """Open one atomic field question; existing IDs are never overwritten."""

    if isinstance(entry_id, Mapping):
        data = dict(entry_id)
        entry_id = str(data.get("entry_id", data.get("id", "")))
        field = data.get("field", field)
        question = data.get("question", question)
        readings = data.get("readings", readings)
        crop_paths = data.get("crop_paths", crop_paths)
        gedcom_consequence = data.get("gedcom_consequence", gedcom_consequence)
        reference = data.get("reference", reference)
        independence_group = data.get("independence_group", independence_group)
        independence_note = data.get("independence_note", independence_note)
    identifier = str(entry_id)
    if not _ENTRY_ID.fullmatch(identifier):
        raise ArbitrationError("Arbitration ID must look like V01-C01")
    if not isinstance(field, str) or not field.strip() or isinstance(field, (list, tuple)):
        raise ArbitrationError("One non-empty atomic field is required")
    if not isinstance(question, str) or not question.strip():
        raise ArbitrationError("One atomic question is required")
    if readings is None or isinstance(readings, (str, bytes)) or not isinstance(readings, Sequence) or not readings:
        raise ArbitrationError("Competing readings must be a non-empty sequence")
    path = _log_path(config, state_dir)
    existing = read_jsonl(path)
    if any(record.get("event") == "open" and record.get("id") == identifier for record in existing):
        raise ArbitrationError(f"Arbitration entry already exists: {identifier}")
    record = {
        "event": "open",
        "id": identifier,
        "entry_id": identifier,
        "field": field.strip(),
        "question": question.strip(),
        "readings": list(readings),
        "crop_paths": list(crop_paths or []),
        "gedcom_consequence": gedcom_consequence,
        "reference": reference,
        "independence_group": independence_group,
        "independence_note": independence_note,
        "status": "open",
        "created_at": now_iso(),
    }
    append_jsonl(path, record)
    return dict(record)


def _current_records(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    current: dict[str, dict[str, Any]] = {}
    for record in records:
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
    return current


def list_entries(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return current entries, optionally filtered by open/resolved status."""

    if status is not None and status not in {"open", "resolved"}:
        raise ValueError("status must be 'open' or 'resolved'")
    records = read_jsonl(_log_path(config, state_dir))
    current = _current_records(records)
    return [entry for entry in current.values() if status is None or entry.get("status") == status]


def resolve_entry(
    entry_id: str,
    decision: str,
    reference: str,
    *,
    note: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a human decision and reference without editing the open record."""

    if not decision.strip() or not reference.strip():
        raise ArbitrationError("A human decision and reference are required")
    path = _log_path(config, state_dir)
    current = _current_records(read_jsonl(path))
    entry = current.get(entry_id)
    if entry is None:
        raise ArbitrationError(f"Unknown arbitration entry: {entry_id}")
    if entry.get("status") == "resolved":
        raise ArbitrationError(f"Arbitration entry is already resolved: {entry_id}")
    record = {
        "event": "resolve",
        "id": entry_id,
        "entry_id": entry_id,
        "status": "resolved",
        "decision": decision,
        "reference": reference,
        "note": note,
        "resolved_at": now_iso(),
    }
    append_jsonl(path, record)
    return dict(record)


def resolved_entries(config: Any = None, *, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    return list_entries(config, state_dir=state_dir, status="resolved")


# Functional aliases matching the CLI vocabulary.
add_arbitration = add_entry
list_arbitration = list_entries
resolve_arbitration = resolve_entry
add = add_entry
resolve = resolve_entry

__all__ = [
    "ArbitrationError",
    "add",
    "add_arbitration",
    "add_entry",
    "list_arbitration",
    "list_entries",
    "resolve",
    "resolve_arbitration",
    "resolve_entry",
    "resolved_entries",
]
