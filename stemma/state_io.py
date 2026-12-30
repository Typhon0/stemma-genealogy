"""Small, durable state-file primitives.

State files are append-only JSONL unless a caller explicitly replaces a JSON
snapshot.  Writers use an adjacent lock file, flush, and fsync before returning.
The locked transaction primitive is adapted from ideas in the
ethical-genealogy-agent-kit project (MIT License, commit d4785f2).
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


def now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""

    return datetime.now(timezone.utc).isoformat()


@contextmanager
def file_lock(lock_path: str | Path) -> Iterator[TextIO]:
    """Hold an exclusive advisory lock for the duration of a context.

    The lock file is deliberately separate from the data file so replacing a
    JSON snapshot never invalidates a lock held by another process.
    """

    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        # fsync the directory where the platform supports it.
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if temporary.exists():
            temporary.unlink()


def atomic_write_text(path: str | Path, text: str, *, encoding: str = "utf-8") -> Path:
    """Atomically replace *path* with UTF text and return the path."""

    destination = Path(path)
    _atomic_write_bytes(destination, text.encode(encoding))
    return destination


def atomic_write_json(path: str | Path, value: Any) -> Path:
    """Atomically write a stable, human-readable JSON snapshot.

    ``allow_nan=False`` refuses NaN/Infinity so a corrupted clock can never
    poison a state file with non-standard JSON.
    """

    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    return atomic_write_text(path, text)


def append_jsonl(path: str | Path, record: Mapping[str, Any]) -> Path:
    """Append one JSON object with an inter-process lock and durable flush."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(destination.name + ".lock")
    encoded = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
    with file_lock(lock_path):
        with destination.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
    return destination


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read JSONL records, rejecting malformed non-blank lines loudly."""

    source = Path(path)
    if not source.exists():
        return []
    records: list[dict[str, Any]] = []
    with source.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at {source}:{line_number}: {exc.msg}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"Expected a JSON object at {source}:{line_number}")
            records.append(value)
    return records


def locked_jsonl_transaction(
    path: str | Path,
    fn: Callable[[list[dict[str, Any]]], Sequence[Mapping[str, Any]] | Mapping[str, Any] | None],
) -> list[dict[str, Any]]:
    """Run *fn* and append its records while holding the JSONL lock once.

    The callback receives a strictly parsed snapshot of the existing records.
    Its return value may be one mapping, a sequence of mappings, or ``None``.
    All returned records are encoded before one append handle is opened, then
    flushed and fsynced before the lock is released.  Callers must not call
    :func:`append_jsonl` for the same file from inside *fn*: flock exclusion is
    between open file descriptions, so nesting the lock can deadlock.
    """

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(destination.name + ".lock")
    with file_lock(lock_path):
        existing = read_jsonl(destination)
        produced = fn(existing)
        if produced is None:
            raw_records: list[Mapping[str, Any]] = []
        elif isinstance(produced, Mapping):
            raw_records = [produced]
        elif isinstance(produced, Sequence) and not isinstance(produced, (str, bytes, bytearray)):
            raw_records = list(produced)
        else:
            raise TypeError("locked_jsonl_transaction callback must return a mapping, a sequence, or None")

        records: list[dict[str, Any]] = []
        for index, record in enumerate(raw_records):
            if not isinstance(record, Mapping):
                raise TypeError(f"Transaction record {index} is not a mapping")
            records.append(dict(record))
        encoded = "".join(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in records
        )
        if records:
            with destination.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        return records


__all__ = [
    "append_jsonl",
    "atomic_write_json",
    "atomic_write_text",
    "file_lock",
    "locked_jsonl_transaction",
    "now_iso",
    "read_jsonl",
]
