"""Configuration loading and filesystem safety guards."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

USER_AGENT = "stemma-genealogy/0.1"
DEFAULT_PATHS: dict[str, str] = {
    "gedcom": "data/tree.ged",
    "sources": "sources",
    "index": "sources/INDEX.yaml",
    "individuals": "individuals",
    "research": "research",
    "staging": "staging",
    "state": "state",
    "exports": "data/exports",
    "journal": "JOURNAL.md",
    "crops": "/tmp/stemma_crops",
}
_PATH_ALIASES = {
    "tree": "gedcom",
    "gedcom_file": "gedcom",
    "source_index": "index",
    "index_path": "index",
    "export": "exports",
    "crop": "crops",
    "crop_root": "crops",
    "registry": "registry_legacy_readonly",
}


class PathMap(dict):
    """Mapping with read-only aliases for hand-written configuration keys."""

    def __getitem__(self, key: str) -> Any:
        return super().__getitem__(_PATH_ALIASES.get(key, key))

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(_PATH_ALIASES.get(key, key), default)

    def __contains__(self, key: object) -> bool:
        return super().__contains__(_PATH_ALIASES.get(str(key), str(key)))


class ConfigError(ValueError):
    """Raised when configuration is invalid or cannot be found."""


class RepoGuardError(PermissionError):
    """Raised when a write would escape its authorized directory."""


def _merge(base: dict[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def _read_env_file(path: Path) -> None:
    """Load simple dotenv assignments without replacing existing variables."""

    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        os.environ[key] = value


def _find_root(start: Path, required: bool) -> tuple[Path, Path | None]:
    env_root = os.environ.get("STEMMA_REPO_ROOT")
    if env_root:
        root = Path(env_root).expanduser().resolve()
        candidate = root / "stemma.yaml"
        if candidate.is_file() or not required:
            return root, candidate if candidate.is_file() else None
        raise ConfigError(f"No stemma.yaml found under STEMMA_REPO_ROOT: {root}")
    current = start.expanduser().resolve()
    if current.is_file():
        current = current.parent
    for candidate_root in (current, *current.parents):
        candidate = candidate_root / "stemma.yaml"
        if candidate.is_file():
            return candidate_root, candidate
    if required:
        raise ConfigError(f"No stemma.yaml found from {current}; set STEMMA_REPO_ROOT or run stemma init")
    return current, None


@dataclass
class StemmaConfig:
    """Resolved configuration for one genealogy repository."""

    root: Path
    paths: dict[str, Path | None] = field(default_factory=dict)
    vision: dict[str, Any] = field(default_factory=dict)
    connectors: dict[str, Any] = field(default_factory=dict)
    gedcom: dict[str, Any] = field(default_factory=dict)
    registry: dict[str, Any] = field(default_factory=dict)
    desk: dict[str, Any] = field(default_factory=dict)
    phase2: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    config_file: Path | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root).expanduser().resolve()
        raw_paths = dict(self.paths)
        for alias, canonical in _PATH_ALIASES.items():
            if alias in raw_paths and canonical not in raw_paths:
                raw_paths[canonical] = raw_paths[alias]
        raw_paths = {key: value for key, value in raw_paths.items() if value is not None}
        merged_paths: dict[str, Any] = dict(DEFAULT_PATHS)
        merged_paths.update(raw_paths)
        resolved_paths: dict[str, Path | None] = {}
        for key, value in merged_paths.items():
            if value is None:
                resolved_paths[key] = None
                continue
            path = Path(os.path.expanduser(str(value)))
            resolved_paths[key] = path if path.is_absolute() else self.root / path
        self.paths = PathMap(resolved_paths)
        self.vision = _merge({"backend": "openai", "effort_locked": "low"}, self.vision)
        self.connectors = _merge(
            {
                "cdp_url": None,
                "cdp_probe_urls": [],
                "min_delay_s": 1.5,
                "user_agent": USER_AGENT,
                "portals": {},
                "policy_overrides": {},
                "custom_search_sites": {},
            },
            self.connectors,
        )
        self.desk = _merge(
            {
                "port": 8865,
                "lang": "fr",
                "max_upload_mb": 25,
                "keep_files_days": 30,
                "host": "127.0.0.1",
                "auth": "ticket",
                "allowed_hosts": [],
            },
            self.desk,
        )
        self.registry = _merge({"require_positive_control": False}, self.registry)
        self.phase2 = _merge({"allow_mcp_apply": False}, self.phase2)
        gedcom_input = dict(self.gedcom)
        biological = gedcom_input.pop("biological", {})
        if not isinstance(biological, Mapping):
            biological = {}
        merged = _merge(
            {
                "enforce_lf": True,
                "forbid_bom": True,
                "max_age": 120,
                "min_parent_age": 12,
                "min_marriage_age": 12,
                "posthumous_days": 300,
                "living_cutoff_years": 110,
                "phonetic_variants": {},
            },
            gedcom_input,
        )
        merged = _merge(merged, biological)
        # Sex-aware thresholds.  A legacy ``posthumous_days`` passed explicitly
        # by the caller drives the father allowance; the mother allowance
        # defaults to 0 so a death in childbirth (same day) is never flagged.
        merged.setdefault("posthumous_days_mother", 0)
        merged.setdefault("posthumous_days_father", 300)
        merged.setdefault("max_mother_age", 55)
        merged.setdefault("max_father_age", 85)
        if (
            "posthumous_days_father" not in gedcom_input
            and "posthumous_days_father" not in biological
            and ("posthumous_days" in gedcom_input or "posthumous_days" in biological)
        ):
            merged["posthumous_days_father"] = merged["posthumous_days"]
        self.gedcom = merged

    @classmethod
    def load(cls, start: str | Path | None = None, *, required: bool = False) -> StemmaConfig:
        """Load YAML and optional dotenv values from the nearest repository."""

        initial = Path(start) if start is not None else Path.cwd()
        root, config_file = _find_root(initial, required)
        _read_env_file(root / ".env")
        raw: dict[str, Any] = {}
        if config_file is not None:
            loaded = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ConfigError("stemma.yaml must contain a mapping")
            raw = loaded
        paths = raw.get("paths", {}) or {}
        if not isinstance(paths, Mapping):
            raise ConfigError("paths must be a mapping")
        # Accept the descriptive aliases in hand-written configuration files.
        normalized_paths = dict(paths)
        for alias, canonical in _PATH_ALIASES.items():
            if alias in normalized_paths and canonical not in normalized_paths:
                normalized_paths[canonical] = normalized_paths[alias]
        return cls(
            root=root,
            paths=normalized_paths,
            vision=raw.get("vision", {}) or {},
            connectors=raw.get("connectors", {}) or {},
            gedcom=raw.get("gedcom", {}) or {},
            registry=raw.get("registry", {}) or {},
            desk=raw.get("desk", {}) or {},
            phase2=raw.get("phase2", {}) or {},
            raw=raw,
            config_file=config_file,
        )

    @classmethod
    def from_file(cls, path: str | Path) -> StemmaConfig:
        """Load a specific YAML file, with paths relative to its directory."""

        config_path = Path(path).expanduser().resolve()
        if not config_path.is_file():
            raise ConfigError(f"Configuration file not found: {config_path}")
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ConfigError("stemma.yaml must contain a mapping")
        _read_env_file(config_path.parent / ".env")
        return cls(
            root=config_path.parent,
            paths=loaded.get("paths", {}) or {},
            vision=loaded.get("vision", {}) or {},
            connectors=loaded.get("connectors", {}) or {},
            gedcom=loaded.get("gedcom", {}) or {},
            registry=loaded.get("registry", {}) or {},
            desk=loaded.get("desk", {}) or {},
            phase2=loaded.get("phase2", {}) or {},
            raw=loaded,
            config_file=config_path,
        )

    def path(self, name: str) -> Path:
        """Return a configured path, accepting a few documented aliases."""

        canonical = _PATH_ALIASES.get(name, name)
        value = self.paths.get(canonical)
        if value is None:
            raise ConfigError(f"Path '{name}' is not configured")
        return Path(value)

    get_path = path

    @property
    def gedcom_path(self) -> Path:
        return self.path("gedcom")

    @property
    def sources_path(self) -> Path:
        return self.path("sources")

    @property
    def index_path(self) -> Path:
        return self.path("index")

    @property
    def staging_path(self) -> Path:
        return self.path("staging")

    @property
    def state_path(self) -> Path:
        return self.path("state")

    @property
    def crops_path(self) -> Path:
        return self.path("crops")

    @property
    def journal_path(self) -> Path:
        return self.path("journal")

    @property
    def registry_legacy_path(self) -> Path | None:
        value = self.paths.get("registry_legacy_readonly")
        return Path(value) if value is not None else None

    def crop_dir(self, slug: str) -> Path:
        """Return a traversal-safe crop directory for *slug*."""

        clean_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", slug).strip(".-")
        if not clean_slug:
            raise ConfigError("Crop slug must contain at least one safe character")
        return self.crops_path / clean_slug


class RepoGuard:
    """Resolve paths before authorizing writes beneath repository roots."""

    def __init__(self, config: StemmaConfig | str | Path | None = None, *, root: str | Path | None = None):
        if config is not None and root is not None:
            raise ConfigError("Pass either config or root, not both")
        selected = config if config is not None else root if root is not None else Path.cwd()
        self.config = selected if isinstance(selected, StemmaConfig) else None
        self.root = self.config.root if self.config else Path(selected).expanduser().resolve()

    @staticmethod
    def active_phase() -> int:
        """Return the strictly validated phase selector (1 or 2)."""

        value = os.environ.get("STEMMA_PHASE", "1")
        if value not in {"1", "2"}:
            raise ConfigError("STEMMA_PHASE must be exactly '1' or '2'")
        return int(value)

    def assert_under(self, path: str | Path, root: str | Path) -> Path:
        candidate = Path(path).expanduser().resolve()
        boundary = Path(root).expanduser().resolve()
        if not candidate.is_relative_to(boundary):
            raise RepoGuardError(f"Path escapes authorized root: {candidate} is not under {boundary}")
        return candidate

    def assert_staging_write(self, path: str | Path) -> Path:
        if self.config is None:
            raise RepoGuardError("A StemmaConfig is required for staging writes")
        staging = self.config.staging_path.resolve()
        candidate = self.assert_under(path, staging)
        if candidate.is_relative_to(self.config.state_path.resolve()):
            raise RepoGuardError(f"State files are not staging writes: {candidate}")
        if candidate == staging:
            raise RepoGuardError("A directory itself is not a writable file")
        return candidate

    def assert_crop_write(self, path: str | Path) -> Path:
        if self.config is None:
            raise RepoGuardError("A StemmaConfig is required for crop writes")
        crops = self.config.crops_path.resolve()
        candidate = self.assert_under(path, crops)
        if candidate == crops:
            raise RepoGuardError("A directory itself is not a writable file")
        return candidate

    def assert_writable(self, path: str | Path, allowed_root: str | Path | None = None) -> Path:
        """Allow a file write only beneath the selected repository root."""

        boundary = Path(allowed_root).resolve() if allowed_root is not None else self.root
        candidate = self.assert_under(path, boundary)
        relative = candidate.relative_to(boundary)
        if not relative.parts or ".git" in relative.parts:
            raise RepoGuardError(f"Write target is not an authorized file: {candidate}")
        return candidate


__all__ = [
    "ConfigError",
    "DEFAULT_PATHS",
    "PathMap",
    "RepoGuard",
    "RepoGuardError",
    "StemmaConfig",
    "USER_AGENT",
]
