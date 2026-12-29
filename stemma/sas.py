"""Staging-only, recoverable purge operations (SAS)."""

from __future__ import annotations

import fnmatch
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import StemmaConfig
from .index_check import load_index_entries
from .source_integrity import sha256_file


class SasError(PermissionError):
    """Raised when purge scope or source verification is unsafe."""


def _config(config: Any) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _matches(relative: Path, patterns: Iterable[str]) -> bool:
    value = relative.as_posix()
    return any(fnmatch.fnmatch(value, pattern) or fnmatch.fnmatch(relative.name, pattern) for pattern in patterns)


def _index_hashes(config: StemmaConfig) -> dict[str, str]:
    path = config.index_path
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for entry in load_index_entries(path):
        raw = Path(str(entry.get("path", "")))
        candidates = [raw] if raw.is_absolute() else [config.sources_path / raw, config.root / raw]
        for candidate in candidates:
            if candidate.is_file():
                result[str(candidate.resolve())] = str(entry.get("sha256", "")).lower()
                result[raw.as_posix()] = str(entry.get("sha256", "")).lower()
                break
    return result


def purge_staging(
    config: Any,
    dry_run: bool = True,
    allowlist_globs: Iterable[str] | None = None,
    *,
    verify_index: bool = False,
    verify_sha256: bool | None = None,
) -> dict[str, Any]:
    """Move approved staging files to timestamped recoverable trash.

    No file inside ``state/`` or outside the resolved staging root is ever a
    valid candidate.  The default is a dry run; no trash directory is created
    until an actual approved move is requested.
    """

    cfg = _config(config)
    staging = cfg.staging_path.resolve()
    state = cfg.state_path.resolve()
    if staging == state or staging.is_relative_to(state):
        raise SasError("staging/ cannot be inside state/")
    patterns = list(allowlist_globs) if allowlist_globs is not None else ["**/*", "*"]
    for pattern in patterns:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise SasError(f"Unsafe purge allowlist glob: {pattern}")
    should_verify = verify_index if verify_sha256 is None else verify_sha256
    hashes = _index_hashes(cfg) if should_verify else {}
    candidates: list[Path] = []
    if staging.is_dir():
        for path in sorted(staging.rglob("*")):
            if not path.is_file() and not path.is_symlink():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(staging):
                raise SasError(f"Symlink escapes staging/: {path}")
            if resolved.is_relative_to(state):
                raise SasError(f"Refusing to purge state file: {path}")
            relative = path.relative_to(staging)
            if ".trash" in relative.parts or relative.as_posix() == ".gitkeep":
                continue
            if not _matches(relative, patterns):
                continue
            candidates.append(path)
    # Explicitly reject a state path even when a caller supplies a unusual
    # staging configuration or a symlinked allowlist target.
    for path in candidates:
        resolved = path.resolve()
        if not resolved.is_relative_to(staging) or resolved.is_relative_to(state):
            raise SasError(f"Purge candidate outside staging/state safety boundary: {path}")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    trash = staging / ".trash" / timestamp
    planned: list[dict[str, Any]] = []
    for path in candidates:
        relative = path.relative_to(staging)
        digest = sha256_file(path)
        if should_verify:
            expected = hashes.get(str(path.resolve())) or hashes.get(relative.as_posix())
            if expected is None:
                # Also try a sources-relative index key.
                expected = hashes.get((Path("sources") / relative).as_posix())
            if expected is None:
                raise SasError(f"No INDEX.yaml SHA-256 entry for {relative}")
            if digest != expected:
                raise SasError(f"SHA-256 mismatch before purge for {relative}")
        planned.append(
            {
                "from": str(path),
                "relative_path": relative.as_posix(),
                "to": str(trash / relative),
                "sha256": digest,
            }
        )
    if not dry_run:
        for item in planned:
            source = Path(item["from"])
            destination = Path(item["to"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                raise SasError(f"Trash destination already exists: {destination}")
            shutil.move(str(source), str(destination))
    return {
        "dry_run": dry_run,
        "trash_dir": str(trash),
        "planned": planned,
        "would_move": planned if dry_run else [],
        "moved": [] if dry_run else planned,
        "paths": [item["to"] if not dry_run else item["from"] for item in planned],
        "count": len(planned),
    }


__all__ = ["SasError", "purge_staging"]
