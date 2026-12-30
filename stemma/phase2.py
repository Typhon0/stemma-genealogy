"""Phase-2 manifest planning, guarded application, and staged-path audits."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import living
from .arbitration import resolved_entries
from .config import RepoGuard, RepoGuardError, StemmaConfig
from .gedcom_model import GedcomDocument, lint_stale, parse_gedcom
from .index_check import TOMBSTONE_EVENTS, _tombstone_records, check_index, parse_index
from .source_integrity import sha256_file
from .state_io import file_lock


class Phase2Error(RuntimeError):
    """Raised when a manifest is unsafe, stale, or invalid."""


def _config(config: Any) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _relative(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _destination_for(relative: Path) -> Path:
    parts = list(relative.parts)
    if parts and parts[0] in {"repo", "root"}:
        parts = parts[1:]
    return Path(*parts) if parts else Path("")


def _protected_destination(relative: Path) -> bool:
    parts = relative.parts
    return (
        not parts
        or ".." in parts
        or parts[0] in {".git", "state", "staging"}
        or any(part.startswith(".env") for part in parts)
        or relative.name.endswith(".part")
    )


_VISION_SCREEN_MARKER_KEYS = ("origin", "source_kind", "sourced_from", "provenance", "via", "tool")


def _vision_screen_sourced(file: dict[str, Any]) -> bool:
    """True when a manifest item declares a vision_screen (navigation-only) origin."""

    return any(str(file.get(key, "")).strip().casefold() == "vision_screen" for key in _VISION_SCREEN_MARKER_KEYS)


_JWT_MARKER_RE = re.compile(r"jwt_token", re.IGNORECASE)
_JWT_PATTERN_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*")
# POSIX /home/<user>, macOS /Users/<user>, and Windows <drive>:\Users\<user>.
_HOME_PATH_RE = re.compile(r"/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[^\\\s]+")
_CONTENT_SCAN_SUFFIXES = {".json", ".jsonl", ".log", ".html", ".csv"}
_CONTENT_SCAN_NAMES = {"SHA256SUMS.txt"}
_CONTENT_SCAN_SKIP_DIRS = {"tests", "docs"}
_CONTENT_SCAN_SKIP_SUFFIXES = {".md", ".markdown"}


def _content_scan_path(relative: Path) -> bool:
    """Only manifests/JSON/logs/HTML/exports are scanned for embedded secrets.

    Docs, markdown, and tests are never content-scanned for absolute paths.
    """

    parts = relative.parts
    if not parts:
        return False
    if any(part in _CONTENT_SCAN_SKIP_DIRS for part in parts):
        return False
    suffix = relative.suffix.lower()
    if suffix in _CONTENT_SCAN_SKIP_SUFFIXES:
        return False
    if suffix in _CONTENT_SCAN_SUFFIXES or relative.name in _CONTENT_SCAN_NAMES:
        return True
    return len(parts) >= 2 and parts[0] == "data" and parts[1] == "exports"


def _scan_staged_content(raw: str, text: str) -> list[dict[str, str]]:
    """Scan one staged file's text for JWT markers and absolute home paths."""

    findings: list[dict[str, str]] = []
    if _JWT_MARKER_RE.search(text):
        findings.append({"code": "jwt_marker", "message": "Staged file contains a jwt_token marker", "path": raw})
    if _JWT_PATTERN_RE.search(text):
        findings.append({"code": "jwt_pattern", "message": "Staged file contains a 3-segment JWT", "path": raw})
    if _HOME_PATH_RE.search(text):
        findings.append(
            {
                "code": "absolute_home_path",
                "message": "Staged file contains an absolute user home path (/home, /Users, or <drive>:\\Users)",
                "path": raw,
            }
        )
    return findings


def _staged_files(config: StemmaConfig) -> list[Path]:
    staging = config.staging_path.resolve()
    if not staging.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(staging.rglob("*")):
        if not path.is_file() and not path.is_symlink():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(staging):
            raise Phase2Error(f"Staged symlink escapes staging/: {path}")
        relative = path.relative_to(staging)
        if ".trash" in relative.parts or relative.as_posix() == ".gitkeep" or path.name.endswith(".part"):
            continue
        files.append(path)
    return files


def plan_phase2(config: Any) -> dict[str, Any]:
    """Build a manifest without writing to any protected repository path."""

    cfg = _config(config)
    staging = cfg.staging_path.resolve()
    files: list[dict[str, Any]] = []
    warnings: list[str] = []
    for source in _staged_files(cfg):
        relative = source.relative_to(staging)
        destination = _destination_for(relative)
        allowed = not _protected_destination(destination)
        if not allowed:
            warnings.append(f"Blocked destination: {destination.as_posix()}")
        target = cfg.root / destination
        existed = target.exists()
        files.append(
            {
                "source": str(source.resolve()),
                "staged_path": relative.as_posix(),
                "destination": destination.as_posix(),
                "sha256": sha256_file(source),
                "size_bytes": source.stat().st_size,
                "allowed": allowed,
                # Precondition hashes: apply re-verifies these under the
                # phase2 lock so a destination changed between plan and apply
                # (TOCTOU) is refused instead of silently overwritten.
                "destination_existed": existed,
                "destination_sha256": sha256_file(target) if existed and target.is_file() else None,
            }
        )
    arbitration = resolved_entries(cfg)
    return {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "root": str(cfg.root),
        "staging_root": str(staging),
        "files": files,
        "arbitration": arbitration,
        "warnings": warnings,
    }


_COMPACT_FILE_KEYS = ("staged_path", "destination", "sha256", "size_bytes", "allowed", "destination_existed")

# Non-dry-run apply authorizers beyond STEMMA_PHASE=2 (never mutates os.environ).
_APPLY_AUTHORIZERS = frozenset({"cli_tty", "human_desk", "mcp_opt_in"})


def scrub_host_paths(value: Any, *roots: str) -> Any:
    """Recursively remove absolute host-path prefixes from strings in *value*."""

    if isinstance(value, str):
        scrubbed = value
        for root in sorted((str(item) for item in roots if item), key=len, reverse=True):
            scrubbed = scrubbed.replace(root, "")
        return scrubbed
    if isinstance(value, Mapping):
        return {key: scrub_host_paths(item, *roots) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_host_paths(item, *roots) for item in value]
    return value


def compact_phase2_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Return a host-path-free, deterministic summary of a phase-2 plan.

    Absolute host paths (``source``, ``root``, ``staging_root``) are omitted
    and scrubbed from every warning string, so the result is safe to expose
    through MCP tools and the Human Desk HTTP API.  ``plan_sha256`` is a
    deterministic digest of the compact files + warnings payload: recomputing
    the plan and comparing digests detects any staging change between a
    plan read and an apply confirmation.
    """

    root = str(plan.get("root", "") or "")
    staging_root = str(plan.get("staging_root", "") or "")
    files = [
        {key: file.get(key) for key in _COMPACT_FILE_KEYS}
        for file in plan.get("files", [])
        if isinstance(file, Mapping)
    ]
    files.sort(key=lambda file: (str(file.get("staged_path", "")), str(file.get("destination", ""))))
    warnings = [
        scrub_host_paths(str(warning), staging_root, root) for warning in plan.get("warnings", []) or []
    ]
    payload = json.dumps({"files": files, "warnings": warnings}, sort_keys=True, separators=(",", ":"))
    blocked_count = sum(1 for file in files if not file.get("allowed", True))
    return {
        "files": files,
        "warnings": warnings,
        "arbitration_count": len(plan.get("arbitration") or []),
        "ready_count": len(files) - blocked_count,
        "blocked_count": blocked_count,
        "plan_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def _load_manifest(config: StemmaConfig, manifest: dict[str, Any] | str | Path | None) -> dict[str, Any]:
    if manifest is None:
        return plan_phase2(config)
    if isinstance(manifest, (str, Path)):
        value = json.loads(Path(manifest).read_text(encoding="utf-8"))
    else:
        value = manifest
    if not isinstance(value, dict) or not isinstance(value.get("files"), list):
        raise Phase2Error("Manifest must be an object with a files list")
    if value.get("root") and Path(value["root"]).resolve() != config.root:
        raise Phase2Error("Manifest root does not match this repository")
    return value


def _check_gedcom_bytes(data: bytes, config: StemmaConfig) -> GedcomDocument:
    """Validate staged GEDCOM bytes and return the parsed document.

    The document is returned so callers (e.g. ``lint_stale``) never parse the
    same ``.ged``/``.gedcom`` file twice.
    """

    document = parse_gedcom(
        data,
        enforce_lf=bool(config.gedcom.get("enforce_lf", True)),
        forbid_bom=bool(config.gedcom.get("forbid_bom", True)),
    )
    report = document.check()
    if not report.valid:
        raise Phase2Error("Staged GEDCOM failed validation: " + "; ".join(item["code"] for item in report.errors))
    return document


def _check_index_tombstones(entries: list[dict[str, Any]], config: StemmaConfig) -> None:
    """Verify staged INDEX.yaml entries directly against src_tombstones.jsonl.

    Checking the staged entries (rather than the on-disk index) is exact and
    handles source files co-planned in the same manifest cleanly.
    """

    tombstones_path = config.state_path / "src_tombstones.jsonl"
    if not tombstones_path.is_file():
        return
    current_by_id = {str(entry.get("id")): entry for entry in entries if entry.get("id")}
    for tombstone in _tombstone_records(tombstones_path):
        identifier = str(tombstone.get("id", ""))
        if not identifier:
            continue
        event = tombstone.get("event")
        if event is not None and str(event) not in TOMBSTONE_EVENTS:
            raise Phase2Error(f"Unknown tombstone event {event!r} for {identifier}")
        current = current_by_id.get(identifier)
        if current is None:
            raise Phase2Error(f"Tombstoned {identifier} is missing from the staged INDEX.yaml")
        if str(tombstone.get("path", "")) != str(current.get("path", "")):
            raise Phase2Error(f"Tombstoned {identifier} changed path in the staged INDEX.yaml")
        if str(tombstone.get("sha256", "")).lower() != str(current.get("sha256", "")).lower():
            raise Phase2Error(f"Tombstoned {identifier} changed SHA-256 in the staged INDEX.yaml")


def _check_index_manifest(file: dict[str, Any], config: StemmaConfig, all_files: list[dict[str, Any]]) -> None:
    source = Path(file["source"])
    entries, errors, _ = parse_index(source)
    if errors:
        raise Phase2Error("Staged INDEX.yaml failed validation: " + "; ".join(item["code"] for item in errors))
    _check_index_tombstones(entries, config)
    planned_destinations = {item["destination"] for item in all_files}
    for entry in entries:
        raw = Path(str(entry.get("path", "")))
        candidates = [raw] if raw.is_absolute() else [source.parent / raw, config.sources_path / raw, config.root / raw]
        existing = next((candidate for candidate in candidates if candidate.is_file()), None)
        if existing is not None:
            if entry.get("sha256") and sha256_file(existing) != str(entry["sha256"]).lower():
                raise Phase2Error(f"Staged INDEX.yaml SHA-256 mismatch for {raw}")
        else:
            # A file can be introduced by the same manifest.  Check its
            # explicit destination rather than silently accepting a missing
            # source or writing an unverified index.
            possible = {
                (Path("sources") / raw).as_posix(),
                raw.as_posix(),
                (Path("data") / raw).as_posix(),
            }
            if not possible & planned_destinations:
                raise Phase2Error(f"Staged INDEX.yaml references missing file: {raw}")


def _atomic_write(path: Path, data: bytes, atomic: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not atomic:
        path.write_bytes(data)
        return
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def apply_phase2(
    config: Any,
    manifest: dict[str, Any] | str | Path | None = None,
    dry_run: bool = True,
    atomic: bool = True,
    _authorized_by: str | None = None,
) -> dict[str, Any]:
    """Verify and apply explicit manifest files, with rollback on failure.

    The whole verify+apply section runs under ``state/phase2.lock``; source
    hashes and planned destination preconditions (``destination_existed`` /
    ``destination_sha256``) are re-verified under the lock so a change
    between planning and applying (TOCTOU) raises :class:`Phase2Error`.

    Non-dry-run applies require ``STEMMA_PHASE=2`` OR an explicit
    ``_authorized_by`` authorizer (``cli_tty`` / ``human_desk`` /
    ``mcp_opt_in``) — the environment is never mutated to grant authorization.
    """

    cfg = _config(config)
    guard = RepoGuard(cfg)
    if not dry_run and _authorized_by not in _APPLY_AUTHORIZERS and guard.active_phase() != 2:
        raise Phase2Error("Non-dry-run phase2 apply requires STEMMA_PHASE=2")
    with file_lock(cfg.state_path / "phase2.lock"):
        return _apply_phase2_locked(cfg, guard, manifest, dry_run, atomic)


def _apply_phase2_locked(
    cfg: StemmaConfig,
    guard: RepoGuard,
    manifest: dict[str, Any] | str | Path | None,
    dry_run: bool,
    atomic: bool,
) -> dict[str, Any]:
    value = _load_manifest(cfg, manifest)
    staging = cfg.staging_path.resolve()
    all_files = value["files"]
    warnings: list[dict[str, Any]] = []
    verified: list[tuple[dict[str, Any], Path, Path, bytes]] = []
    for file in all_files:
        if not isinstance(file, dict):
            raise Phase2Error("Each manifest file must be an object")
        if not file.get("allowed", True):
            raise Phase2Error(f"Manifest contains a blocked destination: {file.get('destination')}")
        if file.get("promotable") is False:
            raise Phase2Error(
                f"Manifest item is marked promotable: false (navigation-only output): {file.get('destination')}"
            )
        if _vision_screen_sourced(file):
            raise Phase2Error(
                f"Manifest item originates from vision_screen (navigation only, never promotable): "
                f"{file.get('destination')}"
            )
        source = Path(file.get("source", "")).expanduser().resolve()
        relative_destination = Path(file.get("destination", ""))
        if not source.is_relative_to(staging):
            raise Phase2Error(f"Manifest source is outside staging/: {source}")
        if _protected_destination(relative_destination):
            raise Phase2Error(f"Protected destination: {relative_destination}")
        try:
            destination = guard.assert_writable(cfg.root / relative_destination)
        except RepoGuardError as exc:
            raise Phase2Error(str(exc)) from exc
        if not source.is_file():
            raise Phase2Error(f"Staged file is missing: {source}")
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != str(file.get("sha256", "")).lower():
            raise Phase2Error(f"SHA-256 changed after planning: {source}")
        # Anti-TOCTOU: re-verify the planned destination preconditions under
        # the lock.  Manifests without these keys (hand-written or from older
        # planners) skip the check.
        if "destination_existed" in file:
            current_existed = destination.exists()
            if current_existed != bool(file.get("destination_existed")):
                raise Phase2Error(f"Destination existence changed after planning: {destination}")
            planned_sha = file.get("destination_sha256")
            if planned_sha and current_existed and destination.is_file():
                if sha256_file(destination) != str(planned_sha).lower():
                    raise Phase2Error(f"Destination content changed after planning: {destination}")
        if destination.suffix.lower() in {".ged", ".gedcom"}:
            document = _check_gedcom_bytes(data, cfg)
            # Strictly non-blocking: stale-uncertainty findings are reported
            # as warnings on both dry-run and apply, never raised.
            for issue in lint_stale(document):
                warnings.append({**issue.to_dict(), "path": destination.as_posix()})
        if destination.name == "INDEX.yaml" and "sources" in destination.parts:
            _check_index_manifest(file, cfg, all_files)
        verified.append((file, source, destination, data))
    stage_paths = [str(destination) for _, _, destination, _ in verified]
    if dry_run:
        return {
            "dry_run": True,
            "valid": True,
            "applied": [],
            "would_apply": stage_paths,
            "stage_paths": stage_paths,
            "stage_commands": [["git", "add", "--", path] for path in stage_paths],
            "file_count": len(verified),
            "warnings": warnings,
        }
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup_dir = cfg.state_path / "phase2_backups" / timestamp
    applied: list[dict[str, Any]] = []
    try:
        for file, source, destination, data in verified:
            del source
            existed = destination.exists()
            backup: Path | None = None
            if existed:
                backup = backup_dir / destination.relative_to(cfg.root)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(destination, backup)
            _atomic_write(destination, data, atomic)
            applied.append({"path": str(destination), "backup": str(backup) if backup else None, "existed": existed})
    except Exception as exc:
        rollback_errors: list[str] = []
        for item in reversed(applied):
            destination = Path(item["path"])
            try:
                if item["existed"] and item["backup"]:
                    shutil.copy2(item["backup"], destination)
                elif destination.exists():
                    destination.unlink()
            except OSError as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        raise Phase2Error(f"Phase2 apply failed; rollback attempted: {exc}; {rollback_errors}") from exc
    result = {
        "dry_run": False,
        "valid": True,
        "applied": [item["path"] for item in applied],
        "stage_paths": stage_paths,
        "stage_commands": [["git", "add", "--", path] for path in stage_paths],
        "backup_dir": str(backup_dir),
        "file_count": len(applied),
        "warnings": warnings,
    }
    _refresh_living_after_commit(cfg, result, applied)
    return result


def _refresh_living_after_commit(
    cfg: StemmaConfig,
    result: dict[str, Any],
    applied: list[dict[str, Any]],
) -> None:
    """Refresh the living registry after a committed GEDCOM write.

    Runs ONLY after the write committed (no rollback happened) and only when
    a written destination resolves to ``cfg.gedcom_path``.  A refresh failure
    is recorded as a warning — it never fails or rolls back the committed
    apply.
    """

    gedcom_path = cfg.gedcom_path.resolve()
    if not any(Path(item["path"]).resolve() == gedcom_path for item in applied):
        return
    if not (cfg.state_path / living.LIVING_FILE).exists():
        result.setdefault("warnings", []).append("living_registry_missing")
        return
    try:
        refreshed = living.from_tree(cfg.gedcom_path, write=True, config=cfg)
        result["living_refreshed"] = True
        result["living_count"] = refreshed["count"]
    except Exception as exc:
        result["living_refreshed"] = False
        result.setdefault("warnings", []).append(f"living_refresh_failed: {exc}")


def _git_staged_paths(config: StemmaConfig) -> list[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(config.root), "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Phase2Error(f"Cannot inspect staged Git paths: {exc}") from exc
    if completed.returncode != 0:
        raise Phase2Error(completed.stderr.strip() or "git diff --cached failed")
    return [line for line in completed.stdout.splitlines() if line]


# Basenames that must never be committed: the plaintext living-person registry
# and its allowlist (living-person scan adapted from ideas in the
# ethical-genealogy-agent-kit project, MIT License, commit d4785f2).
_LIVING_STATE_BASENAMES = frozenset({living.LIVING_FILE.casefold(), living.ALLOWLIST_FILE.casefold()})


def _git_staged_blob(config: StemmaConfig, raw_path: str) -> bytes | None:
    """Return the staged blob of *raw_path* via ``git show :<raw_path>``.

    Reads the Git index, never the working tree, so a cleaned working tree
    cannot hide staged content.  Returns ``None`` when the blob is unreadable.
    """

    try:
        completed = subprocess.run(
            ["git", "-C", str(config.root), "show", f":{raw_path}"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _staged_content_reader(
    config: StemmaConfig,
    staged_paths: Iterable[str] | None,
    blob_reader: Callable[[str], bytes | None] | None,
) -> Callable[[str], bytes | None]:
    """Return a ``raw_path -> bytes | None`` reader for staged content.

    - *blob_reader* (unit tests) wins when provided.
    - Explicit *staged_paths* without a reader read ``config.root / raw``.
    - ``staged_paths=None`` (real Git index) ALWAYS reads the staged blob.
    """

    if blob_reader is not None:
        return lambda raw: blob_reader(raw)
    if staged_paths is not None:

        def read_worktree(raw: str) -> bytes | None:
            path = config.root / raw
            try:
                return path.read_bytes() if path.is_file() else None
            except OSError:
                return None

        return read_worktree
    return lambda raw: _git_staged_blob(config, raw)


def audit_staged(
    config: Any,
    staged_paths: Iterable[str] | None = None,
    *,
    blob_reader: Callable[[str], bytes | None] | None = None,
) -> dict[str, Any]:
    """Audit explicit staged paths (or the real Git index) and run validators.

    Content is read through *blob_reader* when given (unit tests), from the
    working tree for explicit *staged_paths*, and always from the staged Git
    blob when *staged_paths* is ``None`` — the working tree is never trusted
    for content in that mode.

    When ``state/living_people.json`` exists and is non-empty, every staged
    path name (binary files included) and every UTF-8 text blob is scanned
    for living people's names; only ``tests/`` is skipped (``docs/`` is
    scanned).  Unexempted matches are blocking ``living_person_match`` errors
    keyed by ``(path, snippet_hash)`` against ``state/living_allowlist.json``.
    """

    cfg = _config(config)
    paths = list(staged_paths) if staged_paths is not None else _git_staged_paths(cfg)
    read_content = _staged_content_reader(cfg, staged_paths, blob_reader)
    from_blob = blob_reader is not None or staged_paths is None
    blocked: list[dict[str, str]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    clean_paths: list[str] = []
    for raw in paths:
        path = Path(raw)
        if path.is_absolute() or ".." in path.parts:
            blocked.append({"path": raw, "reason": "absolute_or_parent_path"})
            continue
        if path.parts and path.parts[0] == "staging":
            blocked.append({"path": raw, "reason": "staging_directory"})
            continue
        if path.name.startswith(".env"):
            blocked.append({"path": raw, "reason": "dotenv_file"})
            continue
        if path.name.endswith(".part"):
            blocked.append({"path": raw, "reason": "partial_file"})
            continue
        if path.name.casefold() in _LIVING_STATE_BASENAMES:
            blocked.append({"path": raw, "reason": "living_state_file"})
            continue
        clean_paths.append(path.as_posix())

    living_entries = living.load_living_list(config=cfg)
    allowlist = living.load_allowlist(config=cfg) if living_entries else None

    gedcom_reports: dict[str, Any] = {}
    index_reports: dict[str, Any] = {}
    contents: dict[str, bytes | None] = {}
    for raw in clean_paths:
        data = read_content(raw)
        contents[raw] = data
        if data is None:
            errors.append({"code": "missing_staged_file", "message": f"Staged file is missing: {raw}", "path": raw})
            continue
        path = cfg.root / raw
        if _content_scan_path(Path(raw)):
            errors.extend(_scan_staged_content(raw, data.decode("utf-8", errors="replace")))
        if path.suffix.lower() in {".ged", ".gedcom"}:
            document = parse_gedcom(
                data,
                enforce_lf=bool(cfg.gedcom.get("enforce_lf", True)),
                forbid_bom=bool(cfg.gedcom.get("forbid_bom", True)),
            )
            report = document.check()
            gedcom_reports[raw] = dict(report)
            if not report.valid:
                errors.extend({"path": raw, **error} for error in report.errors)
        try:
            index_relative = path.resolve().relative_to(cfg.index_path.parent.resolve())
        except ValueError:
            index_relative = None
        if path.name == "INDEX.yaml" and index_relative is not None:
            tombstones = cfg.state_path / "src_tombstones.jsonl"
            tombstones_path = tombstones if tombstones.exists() else None
            if from_blob:
                # check_index needs a real file: materialize the staged blob
                # in a temporary mirror rather than trusting the working tree.
                with tempfile.TemporaryDirectory(prefix="stemma_audit_") as mirror_root:
                    mirror = Path(mirror_root) / raw
                    mirror.parent.mkdir(parents=True, exist_ok=True)
                    mirror.write_bytes(data)
                    report = check_index(mirror, sources_root=cfg.sources_path, tombstones_path=tombstones_path)
            else:
                report = check_index(path, sources_root=cfg.sources_path, tombstones_path=tombstones_path)
            index_reports[raw] = dict(report)
            if not report.valid:
                errors.extend({"path": raw, **error} for error in report.errors)

    if living_entries:
        # Only tests/ is exempt from the living-person scan; docs/ is scanned.
        scannable = [raw for raw in clean_paths if Path(raw).parts[:1] != ("tests",)]
        remedy = (
            "Remove the living person's name from the staged file, or record a confirmed "
            "false positive with: stemma living allow <path> <snippet_hash> <masked_match> <reason>"
        )
        for match in living.scan_path_names(scannable, living_entries, allowlist=allowlist):
            errors.append(
                {
                    "code": "living_person_match",
                    "message": f"Staged path name matches a living person ({match['masked_match']})",
                    "path": match["path"],
                    "masked_match": match["masked_match"],
                    "snippet_hash": match["snippet_hash"],
                    "remedy": remedy,
                }
            )
        for raw in scannable:
            data = contents.get(raw)
            if data is None or b"\x00" in data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for match in living.scan_content(raw, text, living_entries, allowlist=allowlist):
                errors.append(
                    {
                        "code": "living_person_match",
                        "message": f"Staged content matches a living person ({match['masked_match']})",
                        "path": raw,
                        "masked_match": match["masked_match"],
                        "snippet_hash": match["snippet_hash"],
                        "remedy": remedy,
                    }
                )

    if any(Path(path).suffix.lower() in {".ged", ".gedcom"} for path in clean_paths):
        journal = _relative(cfg.journal_path, cfg.root)
        if journal not in clean_paths:
            warnings.append(
                {
                    "code": "journal_missing",
                    "message": "GEDCOM changed without JOURNAL.md in the staged paths",
                }
            )
    return {
        "valid": not blocked and not errors,
        "staged": clean_paths,
        "blocked": blocked,
        "errors": errors,
        "warnings": warnings,
        "gedcom": gedcom_reports,
        "index": index_reports,
    }


__all__ = ["Phase2Error", "apply_phase2", "audit_staged", "compact_phase2_plan", "plan_phase2", "scrub_host_paths"]
