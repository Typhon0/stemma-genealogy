"""Curated host policy for genealogy portals, with repository overrides.

The curated data lives in ``stemma/data/archives_policy.json`` and was
adapted from the ethical-genealogy-agent-kit project (MIT License,
commit d4785f2).  Each entry maps one or more hosts to a
``policy_status``:

- ``allow``: ordinary public HTTP fetches are acceptable (rate limits
  and terms still apply);
- ``human_only``: a human must use the site interactively; automated
  fetches pause for HITL instead;
- ``locked``: the portal forbids automated access;
- ``unknown``: no curated entry and no override — allowed with a
  non-blocking ``policy_unknown`` warning.

Host matching is exact or subdomain-based, and the LONGEST matching
host pattern wins, so ``api.openarchieven.nl`` (``allow``) is matched
before ``openarchieven.nl`` (``human_only``).

Overrides come from ``connectors.policy_overrides`` (host -> status or
dict) and from ``connectors.portals`` entries that specify
``policy_status``/``policy`` plus optional ``hosts``.  Overrides beat
the curated data; ``policy_overrides`` beats ``portals``-derived
overrides.  An override also classifies a host that has no curated
entry (``known=True, override=True``); a host with neither curated
entry nor matching override ALWAYS returns ``known=False`` and
``policy_status="unknown"``.

``state/hitl_pauses.jsonl`` is read READ-ONLY to compute an informative
``recent_refusals`` list (unresolved active pauses, plus pauses created
within ``recent_window_hours``).  ``recent_refusals`` NEVER mutates
``policy_status``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import StemmaConfig
from .hitl import get_active_pauses
from .state_io import read_jsonl

POLICY_STATUSES = ("allow", "human_only", "locked", "unknown")
_CURATED_STATUSES = ("allow", "human_only", "locked")

_POLICY_PATH = Path(__file__).resolve().parent / "data" / "archives_policy.json"
_POLICY_CACHE: list[tuple[str, dict[str, Any]]] | None = None


def _load_patterns() -> list[tuple[str, dict[str, Any]]]:
    """Load and cache the curated (host pattern, entry) pairs."""

    global _POLICY_CACHE
    if _POLICY_CACHE is None:
        data = json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
        patterns: list[tuple[str, dict[str, Any]]] = []
        for entry in data.get("archives", []):
            if not isinstance(entry, Mapping):
                continue
            if entry.get("policy_status") not in _CURATED_STATUSES:
                continue
            hosts = entry.get("hosts")
            if not isinstance(hosts, (list, tuple)):
                continue
            for raw_host in hosts:
                pattern = _normalize_host(str(raw_host))
                if pattern:
                    patterns.append((pattern, dict(entry)))
        _POLICY_CACHE = patterns
    return _POLICY_CACHE


def _normalize_host(host: str) -> str:
    """Lowercase, strip the trailing dot, and IDNA-encode when possible."""

    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return ""
    try:
        return cleaned.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return cleaned


def _extract_host(url_or_host: str) -> str:
    """Normalize a URL or bare hostname to a comparable host string."""

    text = str(url_or_host).strip()
    if not text:
        return ""
    if "://" in text:
        host = urlsplit(text).hostname or ""
    else:
        # Bare hostname, host:port, or host/path.
        host = urlsplit("//" + text).hostname or ""
    return _normalize_host(host)


def _host_matches(host: str, pattern: str) -> bool:
    return host == pattern or host.endswith("." + pattern)


def _match_curated(host: str) -> dict[str, Any] | None:
    """Return the curated entry with the LONGEST matching host pattern."""

    best: tuple[int, dict[str, Any]] | None = None
    for pattern, entry in _load_patterns():
        if _host_matches(host, pattern):
            if best is None or len(pattern) > best[0]:
                best = (len(pattern), entry)
    return best[1] if best is not None else None


def _resolve_config(config: Any) -> StemmaConfig | None:
    if config is None:
        return None
    if isinstance(config, StemmaConfig):
        return config
    return StemmaConfig.load(config)


def _resolve_state_dir(config: StemmaConfig | None, state_dir: str | Path | None) -> Path | None:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    if config is not None:
        return config.state_path.resolve()
    return None


def _config_overrides(config: StemmaConfig | None) -> list[tuple[str, Any, int]]:
    """Collect ``(pattern, value, priority)`` override triples.

    Priority 2 is ``connectors.policy_overrides``; priority 1 is
    ``connectors.portals`` entries specifying ``policy_status``/``policy``.
    """

    overrides: list[tuple[str, Any, int]] = []
    if config is None:
        return overrides
    connectors = config.connectors if isinstance(config.connectors, Mapping) else {}
    policy_overrides = connectors.get("policy_overrides", {})
    if isinstance(policy_overrides, Mapping):
        for raw_host, value in policy_overrides.items():
            pattern = _normalize_host(str(raw_host))
            if pattern:
                overrides.append((pattern, value, 2))
    portals = connectors.get("portals", {})
    if isinstance(portals, Mapping):
        for portal_key, settings in portals.items():
            if not isinstance(settings, Mapping):
                continue
            status = settings.get("policy_status", settings.get("policy"))
            if status is None:
                continue
            extra = {key: value for key, value in settings.items() if key not in {"hosts", "policy"}}
            value = {"policy_status": status, **extra}
            hosts = settings.get("hosts")
            if isinstance(hosts, (list, tuple)) and hosts:
                for raw_host in hosts:
                    pattern = _normalize_host(str(raw_host))
                    if pattern:
                        overrides.append((pattern, value, 1))
            else:
                # The portal key itself acts as the host pattern when it
                # looks like a hostname (contains a dot).
                pattern = _normalize_host(str(portal_key))
                if pattern and "." in pattern:
                    overrides.append((pattern, value, 1))
    return overrides


def _normalize_override(value: Any) -> tuple[str, dict[str, Any]]:
    """Normalize an override value to ``(status, extra_fields)``."""

    if isinstance(value, str):
        status, extra = value, {}
    elif isinstance(value, Mapping):
        status = value.get("policy_status", value.get("policy"))
        extra = dict(value)
    else:
        raise ValueError(f"Invalid policy override value: {value!r}")
    if not isinstance(status, str):
        raise ValueError(f"Invalid policy override status: {status!r}")
    normalized = status.strip().casefold()
    if normalized not in _CURATED_STATUSES:
        raise ValueError(f"Invalid policy override status: {status!r} (expected one of {_CURATED_STATUSES})")
    return normalized, extra


def _match_override(host: str, overrides: list[tuple[str, Any, int]]) -> tuple[str, dict[str, Any]] | None:
    """Return the best matching override: highest priority, then longest pattern."""

    best: tuple[int, int, Any] | None = None
    for pattern, value, priority in overrides:
        if _host_matches(host, pattern):
            key = (priority, len(pattern))
            if best is None or key > (best[0], best[1]):
                best = (priority, len(pattern), value)
    if best is None:
        return None
    return _normalize_override(best[2])


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _pause_matches_host(pause: Mapping[str, Any], host: str, entry: dict[str, Any] | None) -> bool:
    """True when a HITL pause record is relevant to the classified host."""

    tab_url = pause.get("tab_url")
    if isinstance(tab_url, str) and tab_url.strip():
        pause_host = _extract_host(tab_url)
        if pause_host and host and (_host_matches(pause_host, host) or _host_matches(host, pause_host)):
            return True
    if entry is not None:
        portal = str(pause.get("portal", "")).strip().casefold()
        if portal:
            names = {str(entry.get("name", "")).casefold()}
            hosts = entry.get("hosts")
            if isinstance(hosts, (list, tuple)):
                names.update(str(item).casefold() for item in hosts)
            if portal in names:
                return True
    return False


def _recent_refusals(
    state_dir: Path | None,
    host: str,
    entry: dict[str, Any] | None,
    window_hours: float,
) -> list[dict[str, Any]]:
    """Informative recent refusals for *host*; never mutates policy_status."""

    if state_dir is None:
        return []
    log_path = state_dir / "hitl_pauses.jsonl"
    if not log_path.is_file():
        return []
    try:
        history = read_jsonl(log_path)
        active = get_active_pauses(config=None, state_dir=state_dir)
    except ValueError:
        return []
    active_ids = {str(pause.get("pause_id", "")) for pause in active}
    now = datetime.now(timezone.utc)
    window_seconds = max(float(window_hours), 0.0) * 3600.0
    recent: list[dict[str, Any]] = []
    for record in history:
        if record.get("event") != "pause" and record.get("status") != "active":
            continue
        pause_id = str(record.get("pause_id", ""))
        is_active = pause_id in active_ids
        created = _parse_iso(record.get("created_at"))
        within_window = created is not None and 0.0 <= (now - created).total_seconds() <= window_seconds
        if not (is_active or within_window):
            continue
        if not _pause_matches_host(record, host, entry):
            continue
        recent.append(
            {
                "pause_id": pause_id,
                "portal": record.get("portal"),
                "reason": record.get("reason"),
                "refusal_kind": record.get("refusal_kind"),
                "target": record.get("target"),
                "status": "active" if is_active else "resolved",
                "created_at": record.get("created_at"),
            }
        )
    return recent


def classify_host(
    url_or_host: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    recent_window_hours: float = 24.0,
) -> dict[str, Any]:
    """Classify a URL or hostname against the curated policy and overrides.

    Returns ``{"host", "known", "policy_status", "name", "why", "terms",
    "override", "recent_refusals"}``.  Hosts with no curated entry and no
    matching override ALWAYS return ``known=False`` and
    ``policy_status="unknown"``.  ``recent_refusals`` is informative only
    and never changes ``policy_status``.
    """

    host = _extract_host(url_or_host)
    cfg = _resolve_config(config)
    actual_state_dir = _resolve_state_dir(cfg, state_dir)
    result: dict[str, Any] = {
        "host": host,
        "known": False,
        "policy_status": "unknown",
        "name": None,
        "why": None,
        "terms": None,
        "override": False,
        "recent_refusals": [],
    }
    if not host:
        return result
    entry = _match_curated(host)
    if entry is not None:
        result.update(
            known=True,
            policy_status=entry.get("policy_status", "unknown"),
            name=entry.get("name"),
            why=entry.get("why"),
            terms=entry.get("terms"),
        )
    override = _match_override(host, _config_overrides(cfg))
    if override is not None:
        status, extra = override
        result["policy_status"] = status
        result["override"] = True
        result["known"] = True
        for key in ("name", "why", "terms"):
            if extra.get(key) is not None:
                result[key] = extra[key]
    result["recent_refusals"] = _recent_refusals(actual_state_dir, host, entry, recent_window_hours)
    return result


__all__ = ["POLICY_STATUSES", "classify_host"]
