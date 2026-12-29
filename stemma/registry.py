"""Combined read-only legacy and append-only purged-register registry."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .config import StemmaConfig
from .connectors.refusals import REFUSAL_KINDS
from .index_check import load_index_entries
from .state_io import append_jsonl, now_iso, read_jsonl

_FORBIDDEN_SCREENING = re.compile(r"grid|grille|planche|contact", re.IGNORECASE)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

# Statuses that count as a verifiable positive control, and statuses that
# indicate a refusal (a refused search can never prove a register empty).
POSITIVE_STATUSES = {"found", "positive", "ok", "positive_control"}
REFUSAL_STATUSES = set(REFUSAL_KINDS) | {"unavailable", "indisponible", "refused"}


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


def _non_empty(value: Any) -> bool:
    """True when a positive-control field carries actual content."""

    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, Mapping)):
        return len(value) > 0
    return bool(value)


def _specified(entry: Mapping[str, Any], key: str) -> str:
    value = entry.get(key)
    return str(value).strip() if value is not None else ""


def _same_portal(entry: Mapping[str, Any], candidate_portal: str) -> bool:
    """Portal must match (case-insensitive) when the claim specifies one."""

    entry_portal = _specified(entry, "portal")
    if not entry_portal:
        return True
    return bool(candidate_portal.strip()) and _fold(candidate_portal) == _fold(entry_portal)


def _same_collection(entry: Mapping[str, Any], candidate_collection: str) -> bool:
    """Collection must match when the verified_empty claim specifies one."""

    entry_collection = _specified(entry, "collection")
    if not entry_collection:
        return True
    return bool(candidate_collection.strip()) and _fold(candidate_collection) == _fold(entry_collection)


def _record_portal(record: Mapping[str, Any]) -> str:
    portal = record.get("portal")
    if portal:
        return str(portal)
    locator = record.get("locator")
    if isinstance(locator, Mapping) and locator.get("portal"):
        return str(locator["portal"])
    return ""


def _record_collection(record: Mapping[str, Any]) -> str:
    collection = record.get("collection")
    if collection:
        return str(collection)
    locator = record.get("locator")
    if isinstance(locator, Mapping) and locator.get("collection"):
        return str(locator["collection"])
    return ""


def _resolve_entry_reference(
    entry: Mapping[str, Any],
    evidence_ref: str,
    existing_entries: list[dict[str, Any]] | None,
    state_dir: str | Path | None,
) -> bool:
    """Resolve evidence_ref against existing registry entries by id."""

    if existing_entries is not None:
        pool = existing_entries
    elif state_dir is not None:
        pool = _new_entries(Path(state_dir) / "purged_registers.jsonl")
    else:
        pool = []
    for candidate in pool:
        if not isinstance(candidate, Mapping):
            continue
        if str(candidate.get("id", "")) != evidence_ref:
            continue
        if _fold(candidate.get("status", "")) not in POSITIVE_STATUSES:
            continue
        if not _same_portal(entry, _record_portal(candidate)):
            continue
        if not _same_collection(entry, _record_collection(candidate)):
            continue
        return True
    return False


def _resolve_sha256_reference(
    entry: Mapping[str, Any],
    digest: str,
    state_dir: str | Path | None,
    index_path: str | Path | None,
) -> bool:
    """Resolve a 64-hex evidence_ref against the download ledger and INDEX.yaml."""

    records: list[dict[str, Any]] = []
    if state_dir is not None:
        ledger_path = Path(state_dir) / "download_ledger.jsonl"
        if ledger_path.is_file():
            try:
                records.extend(read_jsonl(ledger_path))
            except ValueError:
                pass
    if index_path is not None:
        path = Path(index_path)
        if path.is_file():
            try:
                records.extend(load_index_entries(path))
            except ValueError:
                pass
    for record in records:
        if not isinstance(record, Mapping):
            continue
        candidate_digest = str(record.get("sha256") or record.get("source_sha256") or "").strip().lower()
        if candidate_digest != digest:
            continue
        if not _same_portal(entry, _record_portal(record)):
            continue
        if not _same_collection(entry, _record_collection(record)):
            continue
        return True
    return False


def _validate_positive_control(
    entry: Mapping[str, Any],
    *,
    existing_entries: list[dict[str, Any]] | None,
    state_dir: str | Path | None,
    index_path: str | Path | None,
) -> None:
    """Require a verifiable positive control for a verified_empty claim.

    The control must reference either an existing registry entry with a
    positive status on the same portal/collection, or a lowercase 64-hex
    source SHA-256 present in ``state/download_ledger.jsonl`` or
    ``sources/INDEX.yaml`` on the same portal/collection.
    """

    control = entry.get("positive_control")
    if not isinstance(control, Mapping) or not control:
        raise RegistryError(
            "verified_empty requires a non-empty 'positive_control' mapping with 'query', "
            "'matched' and 'evidence_ref' when require_positive_control is enabled"
        )
    for key in ("query", "matched", "evidence_ref"):
        if not _non_empty(control.get(key)):
            raise RegistryError(f"positive_control.{key!r} must be non-empty for a verified_empty claim")
    evidence_ref = str(control.get("evidence_ref")).strip()
    if _resolve_entry_reference(entry, evidence_ref, existing_entries, state_dir):
        return
    if _SHA256_RE.fullmatch(evidence_ref) and _resolve_sha256_reference(entry, evidence_ref, state_dir, index_path):
        return
    raise RegistryError(
        f"positive_control.evidence_ref {evidence_ref!r} is not verifiable: expected an existing registry "
        "entry id with a positive status on the same portal/collection, or a lowercase 64-hex source "
        "SHA-256 recorded in state/download_ledger.jsonl or sources/INDEX.yaml on the same portal/collection"
    )


def validate_registry_entry(
    entry: Mapping[str, Any],
    *,
    require_positive_control: bool = False,
    existing_entries: list[dict[str, Any]] | None = None,
    state_dir: str | Path | None = None,
    index_path: str | Path | None = None,
) -> None:
    """Refuse an unsafe registry assertion.

    Existing guards stay intact: contact-sheet screening and
    ``search_capability in {"none", "ocr_partial"}`` can never justify
    ``verified_empty``.  C1 additions: a refusal (``refusal_kind`` or a
    refusal status/result) never justifies ``verified_empty``, and when
    ``require_positive_control`` is enabled a ``verified_empty`` claim
    must carry a verifiable positive control.
    """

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
    if not verified_empty:
        return
    refusal_kind = entry.get("refusal_kind")
    if refusal_kind is not None and str(refusal_kind).strip():
        raise RegistryError(
            f"verified_empty is forbidden when refusal_kind is {refusal_kind!r}: "
            "a refused search cannot prove a register is empty"
        )
    if _fold(entry.get("status", "")) in REFUSAL_STATUSES or _fold(entry.get("result", "")) in REFUSAL_STATUSES:
        raise RegistryError(
            "verified_empty is forbidden when status/result indicates a refusal: "
            "a refused or unavailable search cannot prove a register is empty"
        )
    if require_positive_control:
        _validate_positive_control(
            entry,
            existing_entries=existing_entries,
            state_dir=state_dir,
            index_path=index_path,
        )


def add_registry_entry(
    entry: Mapping[str, Any],
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    require_positive_control: bool | None = None,
) -> dict[str, Any]:
    """Append a new registry assertion; legacy YAML is never written.

    ``require_positive_control`` defaults to the ``registry`` section of
    the configuration (``require_positive_control: false`` unless set).
    Lightweight bootstrap entries with ``status="positive_control"`` are
    explicitly allowed and can serve as evidence for later claims.
    """

    if not isinstance(entry, Mapping):
        raise RegistryError("Registry entry must be a mapping")
    cfg = _config(config)
    actual_state_dir = _state_dir(cfg, state_dir)
    if require_positive_control is None:
        registry_settings = cfg.registry if isinstance(cfg.registry, Mapping) else {}
        require_positive_control = bool(registry_settings.get("require_positive_control", False))
    index_value = cfg.paths.get("index")
    validate_registry_entry(
        entry,
        require_positive_control=require_positive_control,
        existing_entries=_new_entries(actual_state_dir / "purged_registers.jsonl"),
        state_dir=actual_state_dir,
        index_path=Path(index_value) if index_value is not None else None,
    )
    record = {**dict(entry), "event": "registry_add", "created_at": now_iso()}
    path = actual_state_dir / "purged_registers.jsonl"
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
    "POSITIVE_STATUSES",
    "REFUSAL_STATUSES",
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
