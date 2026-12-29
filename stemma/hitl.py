"""Human-in-the-loop pauses for challenges and interactive portal walls."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .config import StemmaConfig
from .state_io import append_jsonl, now_iso, read_jsonl


class HitlPauseError(RuntimeError):
    """Raised instead of clicking, solving, or bypassing a HITL challenge."""

    def __init__(self, pause: dict[str, Any] | str):
        self.pause = pause if isinstance(pause, dict) else {"message": str(pause)}
        self.pause_id = self.pause.get("pause_id")
        self.portal = self.pause.get("portal")
        self.target = self.pause.get("target")
        message = self.pause.get("message") or self.pause.get("reason") or "Human intervention required"
        super().__init__(f"{message} (pause_id={self.pause_id or 'unknown'})")


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _log_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "hitl_pauses.jsonl"


def record_pause(
    portal: str,
    target: str | None,
    tab_url: str | None,
    reason: str,
    message: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    refusal_kind: str | None = None,
    suggested_links: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Append an active pause and return its stable identifier.

    ``refusal_kind`` and ``suggested_links`` are optional C1 additions:
    they are persisted on the JSONL record only when provided, so existing
    history and callers keep their exact record shape.
    """

    if not portal.strip() or not reason.strip():
        raise ValueError("portal and reason are required for a HITL pause")
    record = {
        "event": "pause",
        "pause_id": uuid.uuid4().hex,
        "portal": portal,
        "target": target,
        "tab_url": tab_url,
        "reason": reason,
        "message": message,
        "status": "active",
        "created_at": now_iso(),
    }
    if refusal_kind is not None:
        record["refusal_kind"] = refusal_kind
    if suggested_links is not None:
        record["suggested_links"] = suggested_links
    append_jsonl(_log_path(config, state_dir), record)
    return dict(record)


def _pause_history(config: Any = None, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    return read_jsonl(_log_path(config, state_dir))


def get_active_pauses(
    portal: str | None = None,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Reconstruct active pauses while retaining the complete append-only log."""

    active: dict[str, dict[str, Any]] = {}
    for record in _pause_history(config, state_dir):
        if record.get("event") == "pause" or record.get("status") == "active":
            pause_id = str(record.get("pause_id", ""))
            if pause_id:
                active[pause_id] = dict(record)
        elif record.get("event") in {"resolve", "resolution"} or record.get("status") == "resolved":
            pause_id = str(record.get("pause_id", ""))
            if pause_id:
                active.pop(pause_id, None)
            elif record.get("portal"):
                for key, value in list(active.items()):
                    if value.get("portal") == record["portal"]:
                        active.pop(key, None)
    return [pause for pause in active.values() if portal is None or pause.get("portal") == portal]


def has_active_pause(
    portal: str,
    target: str | None = None,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> bool:
    return any(
        pause.get("portal") == portal and (target is None or pause.get("target") == target)
        for pause in get_active_pauses(portal, config=config, state_dir=state_dir)
    )


def resolve_pause(
    pause_id_or_portal: str,
    allowed_continuation: str,
    note: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Human-only CLI operation: append a resolution, never delete history."""

    if not allowed_continuation.strip():
        raise ValueError("allowed_continuation must describe the permitted next step")
    active = get_active_pauses(config=config, state_dir=state_dir)
    matches = [
        pause
        for pause in active
        if pause.get("pause_id") == pause_id_or_portal or pause.get("portal") == pause_id_or_portal
    ]
    if not matches:
        raise ValueError(f"No active HITL pause matches {pause_id_or_portal}")
    if len(matches) > 1 and not any(pause.get("pause_id") == pause_id_or_portal for pause in matches):
        raise ValueError("Several pauses match this portal; use a pause_id")
    pause = next((item for item in matches if item.get("pause_id") == pause_id_or_portal), matches[0])
    record = {
        "event": "resolution",
        "pause_id": pause["pause_id"],
        "portal": pause.get("portal"),
        "target": pause.get("target"),
        "allowed_continuation": allowed_continuation,
        "note": note,
        "status": "resolved",
        "resolved_at": now_iso(),
    }
    append_jsonl(_log_path(config, state_dir), record)
    return dict(record)


def hitl_status(config: Any = None, *, state_dir: str | Path | None = None) -> dict[str, Any]:
    active = get_active_pauses(config=config, state_dir=state_dir)
    return {
        "active_count": len(active),
        "active": active,
        "pauses": active,
        "history": _pause_history(config, state_dir),
    }


__all__ = [
    "HitlPauseError",
    "get_active_pauses",
    "has_active_pause",
    "hitl_status",
    "record_pause",
    "resolve_pause",
]
