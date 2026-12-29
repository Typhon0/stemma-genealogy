"""Strict, read-only validation of ``sources/INDEX.yaml``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .state_io import append_jsonl, now_iso, read_jsonl

FR_KEYS = {
    "taille_octets": "size_bytes",
    "niveau_preuve": "evidence_level",
    "url_origine": "source_url",
    "cote_ou_acte": "reference",
    "individus": "individuals",
    "statut": "status",
    "chemin": "path",
    "empreinte": "sha256",
    "identifiant": "id",
}
EN_KEYS = {
    "id",
    "path",
    "sha256",
    "size_bytes",
    "evidence_level",
    "source_url",
    "reference",
    "individuals",
    "status",
    "date_document",
    "date_collecte",
    "document_date",
    "collected_date",
    "type",
    "transcription",
    "notes",
}


class IndexReport(dict):
    """JSON-serializable index report with attribute shortcuts."""

    def __init__(self, errors: list[dict[str, Any]], warnings: list[dict[str, Any]], **extra: Any):
        super().__init__(
            valid=not errors,
            errors=errors,
            warnings=warnings,
            error_count=len(errors),
            warning_count=len(warnings),
            error_codes=[item["code"] for item in errors],
            warning_codes=[item["code"] for item in warnings],
            **extra,
        )

    @property
    def valid(self) -> bool:
        return bool(self["valid"])


def _issue(code: str, message: str, **data: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **data}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _block_scalar_header(line: str) -> tuple[int, int | None] | None:
    """Return parent indentation and an optional explicit content indent."""

    stripped = line.lstrip(" ")
    if not stripped or stripped.startswith("#"):
        return None
    match = re.search(r"(?:^|:\s*|-\s+)([|>])([0-9+-]*)\s*(?:#.*)?$", stripped)
    if match is None:
        return None
    indicator = match.group(2)
    explicit = next((int(character) for character in indicator if character.isdigit()), None)
    return _line_indent(line), explicit


def _blank_inside_block(
    lines: list[str],
    index: int,
    parent_indent: int,
    content_indent: int | None,
    seen_content: bool,
) -> bool:
    """Use the next content line to distinguish paragraph and structural blanks."""

    threshold = content_indent if content_indent is not None else parent_indent + 1
    for candidate in lines[index + 1 :]:
        if candidate.strip():
            return _line_indent(candidate) >= threshold
    # Trailing empty lines belong to an active scalar at EOF.
    return seen_content


def _structural_blank_lines(text: str) -> list[int]:
    """Find blank lines outside literal/folded YAML block scalar content."""

    lines = text.splitlines()
    blanks: list[int] = []
    parent_indent: int | None = None
    content_indent: int | None = None
    seen_content = False
    for index, line in enumerate(lines):
        indent = _line_indent(line)
        if parent_indent is not None:
            if not line.strip():
                if not _blank_inside_block(lines, index, parent_indent, content_indent, seen_content):
                    blanks.append(index + 1)
                continue
            if indent > parent_indent:
                seen_content = True
                if content_indent is None:
                    content_indent = indent
                continue
            parent_indent = None
            content_indent = None
            seen_content = False
        if not line.strip():
            blanks.append(index + 1)
            continue
        header = _block_scalar_header(line)
        if header is not None:
            parent_indent, explicit_indent = header
            content_indent = parent_indent + explicit_indent if explicit_indent is not None else None
            seen_content = False
    return blanks


def _raw_entries(loaded: Any) -> list[tuple[Any, Any]]:
    """Return ``(mapping, fallback_id)`` pairs for supported YAML shapes."""

    if loaded is None:
        return []
    if isinstance(loaded, Mapping):
        if "sources" in loaded:
            loaded = loaded["sources"]
        elif "entries" in loaded:
            loaded = loaded["entries"]
        else:
            entrees_key = next(
                (key for key in loaded if isinstance(key, str) and key.casefold() == "entrees"),
                None,
            )
            if entrees_key is not None:
                loaded = loaded[entrees_key]
    if isinstance(loaded, list):
        return [(entry, None) for entry in loaded]
    if isinstance(loaded, Mapping):
        return [(value, key) for key, value in loaded.items()]
    raise ValueError("INDEX.yaml must contain a list or a sources mapping")


def _normalise_entry(raw: Any, fallback_id: Any = None) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("Each index entry must be a mapping")
    entry: dict[str, Any] = {}
    for key, value in raw.items():
        canonical = FR_KEYS.get(str(key), str(key))
        entry[canonical] = value
    if not entry.get("id") and fallback_id is not None:
        entry["id"] = str(fallback_id)
    return entry


def parse_index(index_path: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse an index without modifying it, returning entries/errors/warnings."""

    path = Path(index_path)
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if not path.is_file():
        return [], [_issue("missing_index", f"Index file not found: {path}", path=str(path))], warnings
    text = path.read_text(encoding="utf-8")
    for line_number in _structural_blank_lines(text):
        errors.append(_issue("blank_line", "Blank lines are forbidden in INDEX.yaml", line=line_number))
    try:
        loaded = yaml.safe_load(text)
        raw_entries = _raw_entries(loaded)
    except (yaml.YAMLError, ValueError) as exc:
        return [], [*errors, _issue("invalid_yaml", str(exc), path=str(path))], warnings
    entries: list[dict[str, Any]] = []
    for position, (raw, fallback_id) in enumerate(raw_entries, start=1):
        try:
            entry = _normalise_entry(raw, fallback_id)
        except ValueError as exc:
            errors.append(_issue("invalid_entry", str(exc), entry=position))
            continue
        unknown = set(entry) - EN_KEYS
        if unknown:
            warnings.append(
                _issue(
                    "unknown_key",
                    f"Unknown INDEX.yaml keys: {', '.join(sorted(unknown))}",
                    id=entry.get("id"),
                )
            )
        entry["_position"] = position
        entries.append(entry)
    return entries, errors, warnings


def load_index_entries(index_path: str | Path) -> list[dict[str, Any]]:
    """Load canonical entries, raising ``ValueError`` for malformed YAML."""

    entries, errors, _ = parse_index(index_path)
    if errors:
        raise ValueError("; ".join(error["message"] for error in errors))
    return [{key: value for key, value in entry.items() if not key.startswith("_")} for entry in entries]


def _entry_path(entry: Mapping[str, Any], index_path: Path, sources_root: Path) -> Path:
    raw_path = Path(str(entry.get("path", "")))
    if raw_path.is_absolute():
        return raw_path.resolve()
    # Both ``file.jpg`` and ``sources/file.jpg`` are accepted in existing
    # indexes.  Prefer the candidate that exists, then the sources-relative one.
    relative_to_sources = sources_root / raw_path
    relative_to_repo = index_path.parent.parent / raw_path
    if relative_to_sources.exists() or not relative_to_repo.exists():
        return relative_to_sources.resolve()
    return relative_to_repo.resolve()


TOMBSTONE_EVENTS = ("baseline", "retired", "deleted")


def _tombstone_records(path: Path) -> list[dict[str, Any]]:
    records = read_jsonl(path)
    result: list[dict[str, Any]] = []
    for record in records:
        if isinstance(record.get("entry"), Mapping):
            merged = dict(record["entry"])
            merged.update({key: value for key, value in record.items() if key != "entry"})
        else:
            merged = dict(record)
        # ``ts`` is accepted as an alias for ``created_at``.
        if "created_at" not in merged and "ts" in merged:
            merged["created_at"] = merged["ts"]
        result.append(merged)
    return result


def init_tombstones(index_path: str | Path, tombstones_path: str | Path) -> dict[str, Any]:
    """Append baseline tombstones for current IDs without duplicating IDs."""

    index = Path(index_path)
    tombstones = Path(tombstones_path)
    entries, errors, _ = parse_index(index)
    if errors:
        messages = "; ".join(error["message"] for error in errors)
        raise ValueError("Cannot initialize tombstones from an invalid index: " + messages)
    existing = _tombstone_records(tombstones) if tombstones.exists() else []
    seen = {str(record.get("id")) for record in existing if record.get("id")}
    appended: list[str] = []
    for entry in entries:
        identifier = str(entry.get("id", ""))
        if not identifier or identifier in seen:
            continue
        record = {
            "event": "baseline",
            "id": identifier,
            "path": entry.get("path"),
            "sha256": entry.get("sha256"),
            "created_at": now_iso(),
        }
        append_jsonl(tombstones, record)
        seen.add(identifier)
        appended.append(identifier)
    return {"appended": appended, "count": len(appended), "tombstones_path": str(tombstones)}


def check_index(
    index_path: str | Path,
    *,
    sources_root: str | Path | None = None,
    tombstones_path: str | Path | None = None,
) -> IndexReport:
    """Check an index and its files strictly read-only.

    No repair mode is provided: callers must correct the YAML or files
    explicitly and rerun this function.
    """

    index = Path(index_path).expanduser().resolve()
    root = Path(sources_root).expanduser().resolve() if sources_root else index.parent
    entries, errors, warnings = parse_index(index)
    seen_ids: dict[str, int] = {}
    seen_paths: dict[str, int] = {}
    seen_hashes: dict[str, str] = {}
    indexed_files: set[Path] = set()
    canonical_entries: list[dict[str, Any]] = []
    for entry in entries:
        position = entry.pop("_position", 0)
        identifier = str(entry.get("id", "")).strip()
        raw_path = str(entry.get("path", "")).strip()
        sha256 = str(entry.get("sha256", "")).strip().lower()
        if not identifier:
            errors.append(_issue("missing_id", "Every entry needs an id", entry=position))
        elif identifier in seen_ids:
            errors.append(_issue("duplicate_id", f"Duplicate id {identifier}", id=identifier))
        else:
            seen_ids[identifier] = position
        if not raw_path:
            errors.append(_issue("missing_path", "Every entry needs a path", id=identifier))
            continue
        candidate = _entry_path(entry, index, root)
        if not candidate.is_relative_to(root):
            errors.append(
                _issue(
                    "path_outside_sources",
                    f"Indexed path escapes sources/: {raw_path}",
                    id=identifier,
                    path=raw_path,
                )
            )
            continue
        indexed_files.add(candidate)
        path_key = str(candidate)
        if path_key in seen_paths:
            errors.append(_issue("duplicate_path", f"Duplicate path {raw_path}", id=identifier, path=raw_path))
        else:
            seen_paths[path_key] = position
        if not sha256:
            errors.append(_issue("missing_sha256", "Every entry needs sha256", id=identifier, path=raw_path))
        elif sha256 in seen_hashes:
            warnings.append(
                _issue(
                    "duplicate_sha256",
                    f"SHA-256 is also used by {seen_hashes[sha256]}",
                    id=identifier,
                    sha256=sha256,
                )
            )
        else:
            seen_hashes[sha256] = identifier
        if not candidate.is_file():
            errors.append(_issue("missing_file", f"Indexed file is missing: {raw_path}", id=identifier, path=raw_path))
        else:
            actual_hash = _sha256(candidate)
            if sha256 and actual_hash != sha256:
                errors.append(
                    _issue(
                        "sha256_drift",
                        f"SHA-256 drift for {raw_path}: index {sha256}, disk {actual_hash}",
                        id=identifier,
                        path=raw_path,
                        expected=sha256,
                        actual=actual_hash,
                    )
                )
            if entry.get("size_bytes") is not None:
                try:
                    expected_size = int(entry["size_bytes"])
                except (TypeError, ValueError):
                    errors.append(_issue("invalid_size", "size_bytes must be an integer", id=identifier))
                else:
                    actual_size = candidate.stat().st_size
                    if actual_size != expected_size:
                        errors.append(
                            _issue(
                                "size_drift",
                                f"Size drift for {raw_path}: index {expected_size}, disk {actual_size}",
                                id=identifier,
                                path=raw_path,
                            )
                        )
        canonical_entries.append(
            {
                key: value
                for key, value in entry.items()
                if not key.startswith("_")
            }
        )
    if root.is_dir():
        for candidate in sorted(root.rglob("*")):
            if not candidate.is_file():
                continue
            relative = candidate.relative_to(root)
            if any(part.startswith(".") for part in relative.parts):
                continue
            if candidate.name == "INDEX.yaml" or candidate == index:
                continue
            resolved = candidate.resolve()
            if resolved not in indexed_files:
                warnings.append(
                    _issue(
                        "unindexed_file",
                        f"File under sources/ is not indexed: {relative}",
                        path=str(relative),
                    )
                )
    if tombstones_path is not None:
        tombstone_file = Path(tombstones_path)
        current_by_id = {str(entry.get("id")): entry for entry in canonical_entries if entry.get("id")}
        for tombstone in _tombstone_records(tombstone_file) if tombstone_file.exists() else []:
            identifier = str(tombstone.get("id", ""))
            if not identifier:
                continue
            event = tombstone.get("event")
            if event is not None and str(event) not in TOMBSTONE_EVENTS:
                errors.append(
                    _issue(
                        "unknown_tombstone_event",
                        f"Unknown tombstone event {event!r}; expected one of {TOMBSTONE_EVENTS}",
                        id=identifier,
                    )
                )
                continue
            current = current_by_id.get(identifier)
            if current is None:
                errors.append(
                    _issue(
                        "tombstone_missing",
                        f"Tombstoned {identifier} is missing from INDEX.yaml",
                        id=identifier,
                    )
                )
                continue
            old_path = str(tombstone.get("path", ""))
            new_path = str(current.get("path", ""))
            if old_path != new_path:
                errors.append(
                    _issue(
                        "tombstone_path_reassigned",
                        f"Tombstoned {identifier} changed path from {old_path} to {new_path}",
                        id=identifier,
                    )
                )
            if str(tombstone.get("sha256", "")).lower() != str(current.get("sha256", "")).lower():
                errors.append(
                    _issue(
                        "tombstone_sha256_reassigned",
                        f"Tombstoned {identifier} changed SHA-256",
                        id=identifier,
                    )
                )
    return IndexReport(
        errors,
        warnings,
        entries=canonical_entries,
        entry_count=len(canonical_entries),
        index_path=str(index),
        sources_root=str(root),
    )


# Explicit alias for callers that use the command name as a function name.
index_check = check_index

__all__ = [
    "EN_KEYS",
    "FR_KEYS",
    "TOMBSTONE_EVENTS",
    "IndexReport",
    "check_index",
    "index_check",
    "init_tombstones",
    "load_index_entries",
    "parse_index",
]
