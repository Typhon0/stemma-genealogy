"""Combined read-only legacy and append-only purged-register registry."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .config import StemmaConfig
from .state_io import append_jsonl, now_iso, read_jsonl

_FORBIDDEN_SCREENING = re.compile(r"grid|grille|planche|contact", re.IGNORECASE)


class RegistryError(ValueError):
    """Raised for an unsafe or invalid registry assertion."""


def _config(config: Any = None) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    return _config(config).state_path.resolve()


def _legacy_entries(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    if isinstance(loaded, Mapping):
        for key in ("registers", "registres", "entries", "purges"):
            if key in loaded:
                loaded = loaded[key]
                break
    if isinstance(loaded, Mapping):
        result = []
        for key, value in loaded.items():
            if isinstance(value, Mapping):
                result.append({"id": str(key), **dict(value)})
            else:
                result.append({"id": str(key), "value": value})
        return result
    if not isinstance(loaded, list):
        raise RegistryError("Legacy registry must contain a list or mapping")
    return [dict(entry) for entry in loaded if isinstance(entry, Mapping)]


def _new_entries(path: Path) -> list[dict[str, Any]]:
    result = []
    for record in read_jsonl(path):
        entry = record.get("entry") if isinstance(record.get("entry"), Mapping) else record
        result.append({key: value for key, value in dict(entry).items() if key not in {"event", "created_at"}})
    return result


def load_registry(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    legacy_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read legacy YAML and new JSONL appends without modifying either."""

    cfg = _config(config)
    legacy = Path(legacy_path).expanduser().resolve() if legacy_path else cfg.registry_legacy_path
    state = _state_dir(cfg, state_dir)
    return [*_legacy_entries(legacy), *_new_entries(state / "purged_registers.jsonl")]


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value))
    return "".join(char for char in text if not unicodedata.combining(char)).casefold()


def validate_registry_entry(entry: Mapping[str, Any]) -> None:
    """Refuse an empty-verified claim based on a contact-sheet screening."""

    verified_empty = entry.get("verified_empty") is True or _fold(entry.get("status", "")) in {
        "verified_empty",
        "vide_verifie",
        "empty_verified",
    }
    screened_by = entry.get("screened_by", "")
    if isinstance(screened_by, (list, tuple)):
        screened_by = " ".join(str(value) for value in screened_by)
    if verified_empty and _FORBIDDEN_SCREENING.search(_fold(screened_by)):
        raise RegistryError("verified_empty is forbidden when screened_by mentions grid/grille/planche/contact")
    search_capability = entry.get("search_capability")
    if (
        verified_empty
        and isinstance(search_capability, str)
        and search_capability.strip().casefold() in {"none", "ocr_partial"}
    ):
        raise RegistryError(
            f"verified_empty is forbidden when search_capability is {search_capability!r}: "
            "a portal without indexed search cannot prove a register is empty"
        )


def add_registry_entry(
    entry: Mapping[str, Any],
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a new registry assertion; legacy YAML is never written."""

    if not isinstance(entry, Mapping):
        raise RegistryError("Registry entry must be a mapping")
    validate_registry_entry(entry)
    record = {**dict(entry), "event": "registry_add", "created_at": now_iso()}
    path = _state_dir(config, state_dir) / "purged_registers.jsonl"
    append_jsonl(path, record)
    return dict(record)


def query_registry(
    query: str = "",
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    legacy_path: str | Path | None = None,
    portal: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Search combined entries using case-insensitive synthetic-safe text."""

    needle = _fold(query).strip()
    results = []
    for entry in load_registry(config, state_dir=state_dir, legacy_path=legacy_path):
        if portal is not None and _fold(entry.get("portal", "")) != _fold(portal):
            continue
        if status is not None and _fold(entry.get("status", "")) != _fold(status):
            continue
        haystack = _fold(" ".join(str(value) for value in entry.values()))
        if needle and needle not in haystack:
            continue
        results.append(entry)
    return results


class Registry:
    """Object facade for applications that prefer a configured registry."""

    def __init__(self, config: Any = None, *, state_dir: str | Path | None = None):
        self.config = _config(config)
        self.state_dir = state_dir

    def all(self) -> list[dict[str, Any]]:
        return load_registry(self.config, state_dir=self.state_dir)

    def query(self, query: str = "", **filters: Any) -> list[dict[str, Any]]:
        return query_registry(query, config=self.config, state_dir=self.state_dir, **filters)

    def add(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        return add_registry_entry(entry, config=self.config, state_dir=self.state_dir)


# CLI-friendly aliases.
registry_query = query_registry
registry_add = add_registry_entry
query = query_registry
add = add_registry_entry

__all__ = [
    "Registry",
    "RegistryError",
    "add",
    "add_registry_entry",
    "load_registry",
    "query",
    "query_registry",
    "registry_add",
    "registry_query",
    "validate_registry_entry",
]
