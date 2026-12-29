"""Durable two-phase vision budget and append-only call ledger."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .config import StemmaConfig
from .state_io import append_jsonl, atomic_write_json, file_lock, now_iso, read_jsonl

MODES = ("screen", "transcribe", "carbon")
DEFAULT_CEILINGS = {"screen": 10, "transcribe": 10, "carbon": 2}


class BudgetError(RuntimeError):
    """Base class for budget failures."""


class BudgetExceeded(BudgetError):
    """Raised when a ceiling or block cap would be exceeded."""


class BudgetNotInitialized(BudgetError):
    """Raised when a reservation is attempted before initialization."""


def _state_directory(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        directory = Path(state_dir).expanduser().resolve()
    elif isinstance(config, StemmaConfig):
        directory = config.state_path.resolve()
    elif config is not None:
        # A positional path is a repository root, while an explicit
        # ``state_dir`` keyword is available for tests and embedded callers.
        directory = Path(config).expanduser().resolve() / "state"
    else:
        directory = StemmaConfig.load().state_path.resolve()
    try:
        if isinstance(config, StemmaConfig):
            staging = config.staging_path.resolve()
        else:
            staging = StemmaConfig.load().staging_path.resolve()
    except Exception:
        staging = directory.parent / "staging"
    if directory == staging or directory.is_relative_to(staging):
        raise BudgetError("Vision budget state must never be inside staging/")
    return directory


def _new_budget(ceilings: Mapping[str, int] | None, block_caps: Mapping[str, Any] | None) -> dict[str, Any]:
    selected = dict(DEFAULT_CEILINGS)
    selected.update({key: int(value) for key, value in (ceilings or {}).items()})
    return {
        "version": 1,
        "ceilings": selected,
        "attempts": {mode: 0 for mode in MODES},
        "billable_calls": {mode: 0 for mode in MODES},
        "block_caps": dict(block_caps or {}),
        "blocks": {},
        "finalized": {mode: 0 for mode in MODES},
        "extensions": [],
        "created_at": now_iso(),
    }


def _normalize_budget(value: Mapping[str, Any]) -> dict[str, Any]:
    budget = dict(value)
    budget["ceilings"] = {**DEFAULT_CEILINGS, **{key: int(v) for key, v in budget.get("ceilings", {}).items()}}
    for key in ("attempts", "billable_calls", "finalized"):
        budget[key] = {mode: int(budget.get(key, {}).get(mode, 0)) for mode in MODES}
    budget.setdefault("block_caps", {})
    budget.setdefault("blocks", {})
    budget.setdefault("extensions", [])
    return budget


def _append_locked(path: Path, record: Mapping[str, Any]) -> None:
    """Append while the caller holds the budget lock."""

    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())


class VisionBudget:
    """A small state-machine around ``vision_budget.json`` and its JSONL ledger."""

    def __init__(self, config: Any = None, *, state_dir: str | Path | None = None):
        self.state_dir = _state_directory(config, state_dir)
        self.budget_path = self.state_dir / "vision_budget.json"
        self.ledger_path = self.state_dir / "vision_ledger.jsonl"
        self.lock_path = self.state_dir / "vision_budget.lock"

    def _read(self) -> dict[str, Any]:
        if not self.budget_path.is_file():
            raise BudgetNotInitialized(f"Vision budget is not initialized: {self.budget_path}")
        try:
            value = json.loads(self.budget_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BudgetError(f"Cannot read vision budget: {exc}") from exc
        if not isinstance(value, dict):
            raise BudgetError("Vision budget must contain a JSON object")
        return _normalize_budget(value)

    def initialize(
        self,
        *,
        ceilings: Mapping[str, int] | None = None,
        block_caps: Mapping[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        with file_lock(self.lock_path):
            if self.budget_path.exists() and not force:
                return self._read()
            budget = _new_budget(ceilings, block_caps)
            atomic_write_json(self.budget_path, budget)
            return budget

    def _cap_for_block(self, budget: Mapping[str, Any], mode: str, block: str | None) -> int | None:
        if block is None:
            return None
        caps = budget.get("block_caps", {})
        value = caps.get(block)
        if isinstance(value, Mapping):
            value = value.get(mode, value.get("cap"))
        if value is None and isinstance(caps.get(mode), Mapping):
            value = caps[mode].get(block)
        return int(value) if value is not None else None

    def reserve(
        self,
        mode: str,
        *,
        block: str | None = None,
        block_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reserve one dispatched call, incrementing both counters atomically."""

        if mode not in MODES:
            raise ValueError(f"Unknown vision budget mode: {mode}")
        block = block if block is not None else block_id
        with file_lock(self.lock_path):
            budget = self._read()
            attempts = budget["attempts"]
            billable = budget["billable_calls"]
            ceiling = int(budget["ceilings"].get(mode, 0))
            if attempts.get(mode, 0) >= ceiling or billable.get(mode, 0) >= ceiling:
                record = {
                    "event": "reservation_rejected",
                    "status": "rejected",
                    "mode": mode,
                    "block": block,
                    "reason": "ceiling_exceeded",
                    "created_at": now_iso(),
                }
                _append_locked(self.ledger_path, record)
                raise BudgetExceeded(f"Vision {mode} ceiling ({ceiling}) exceeded")
            cap = self._cap_for_block(budget, mode, block)
            block_state = budget["blocks"].get(block, {}) if block else {}
            block_attempts = int(block_state.get("attempts", 0))
            if cap is not None and block_attempts >= cap:
                _append_locked(
                    self.ledger_path,
                    {
                        "event": "reservation_rejected",
                        "status": "rejected",
                        "mode": mode,
                        "block": block,
                        "reason": "block_cap_exceeded",
                        "created_at": now_iso(),
                    },
                )
                raise BudgetExceeded(f"Vision block cap ({cap}) exceeded for {block}")
            reservation_id = uuid.uuid4().hex
            attempts[mode] = attempts.get(mode, 0) + 1
            billable[mode] = billable.get(mode, 0) + 1
            if block:
                budget["blocks"][block] = {
                    **block_state,
                    "attempts": block_attempts + 1,
                    "billable_calls": int(block_state.get("billable_calls", 0)) + 1,
                    "mode": mode,
                }
            atomic_write_json(self.budget_path, budget)
            record = {
                "event": "reservation",
                "status": "reserved",
                "reservation_id": reservation_id,
                "mode": mode,
                "block": block,
                "attempt": attempts[mode],
                "billable_call": billable[mode],
                "metadata": dict(metadata or {}),
                "created_at": now_iso(),
            }
            _append_locked(self.ledger_path, record)
            return dict(record)

    def record_preflight_rejection(
        self,
        mode: str,
        reason: str,
        *,
        stage: str = "preflight",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Log a rejection without incrementing attempts or billable calls."""

        if mode not in MODES:
            raise ValueError(f"Unknown vision budget mode: {mode}")
        record = {
            "event": "preflight_rejection",
            "status": "preflight_rejected",
            "mode": mode,
            "stage": stage,
            "reason": reason,
            "metadata": dict(metadata or {}),
            "created_at": now_iso(),
        }
        # The ledger has its own append lock; no budget snapshot is changed.
        append_jsonl(self.ledger_path, record)
        return dict(record)

    def finalize(
        self,
        reservation: str | Mapping[str, Any],
        status: str = "ok",
        *,
        result: Any = None,
        error: str | None = None,
        refunded: bool = False,
    ) -> dict[str, Any]:
        """Finalize a reservation without changing either consumption counter."""

        del refunded  # Timeout, 429, and unknown remote outcomes never auto-refund.
        if status not in {"ok", "failed"}:
            raise ValueError("status must be 'ok' or 'failed'")
        reservation_id = reservation.get("reservation_id") if isinstance(reservation, Mapping) else reservation
        mode = reservation.get("mode") if isinstance(reservation, Mapping) else None
        if not reservation_id:
            raise ValueError("A reservation_id is required")
        with file_lock(self.lock_path):
            budget = self._read()
            if mode is None:
                for entry in read_jsonl(self.ledger_path):
                    if entry.get("reservation_id") == reservation_id and entry.get("status") == "reserved":
                        mode = entry.get("mode")
                        break
            if mode not in MODES:
                raise BudgetError(f"Unknown reservation: {reservation_id}")
            budget["finalized"][mode] = budget["finalized"].get(mode, 0) + 1
            atomic_write_json(self.budget_path, budget)
            record = {
                "event": "finalize",
                "status": status,
                "reservation_id": reservation_id,
                "mode": mode,
                "refunded": False,
                "result": result,
                "error": error,
                "created_at": now_iso(),
            }
            _append_locked(self.ledger_path, record)
            return dict(record)

    def status(self) -> dict[str, Any]:
        budget = self._read()
        ledger = read_jsonl(self.ledger_path)
        return {**budget, "state_dir": str(self.state_dir), "ledger_path": str(self.ledger_path), "ledger": ledger}


def compute_quota_delta(before: float | int, after: float | int) -> dict[str, Any]:
    """Return the signed delta between two quota snapshots.

    Mid-session quota resets can produce ``after > before`` (a positive delta)
    and values above ``1.0``; neither is treated as an error here.  Callers
    decide what a non-monotonic reading means for their portal.
    """

    before_value = float(before)
    after_value = float(after)
    delta = after_value - before_value
    return {
        "before": before_value,
        "after": after_value,
        "delta": delta,
        "non_monotonic": delta > 0,
    }


def record_quota_snapshot(
    config: Any = None,
    *,
    source: str,
    value: float,
    estimated_local: bool = False,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append one portal quota snapshot to the state ledger.

    The snapshot is recorded verbatim: no ``value <= 1.0`` or monotonicity
    assertion is made, because mid-session quota resets are legitimate.
    ``estimated_local=True`` marks locally estimated portal quotas.
    """

    directory = _state_directory(config, state_dir)
    record = {
        "event": "quota_snapshot",
        "source": str(source),
        "value": float(value),
        "estimated_local": bool(estimated_local),
        "created_at": now_iso(),
    }
    append_jsonl(directory / "quota_snapshots.jsonl", record)
    return dict(record)


def init_budget(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    ceilings: Mapping[str, int] | None = None,
    block_caps: Mapping[str, Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Human/CLI helper to initialize a budget snapshot."""

    return VisionBudget(config, state_dir=state_dir).initialize(ceilings=ceilings, block_caps=block_caps, force=force)


def extend_budget(
    config: Any = None,
    reason: str = "",
    *,
    increments: Mapping[str, int] | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Extend ceilings with an explicit human reason, never silently."""

    if not reason.strip():
        raise ValueError("A non-empty reason is required to extend the vision budget")
    budget_tool = VisionBudget(config, state_dir=state_dir)
    increments = dict(increments or {"screen": 1, "transcribe": 1, "carbon": 0})
    with file_lock(budget_tool.lock_path):
        budget = budget_tool._read()
        for mode, amount in increments.items():
            if mode not in MODES or int(amount) < 0:
                raise ValueError(f"Invalid budget extension: {mode}={amount}")
            budget["ceilings"][mode] = int(budget["ceilings"].get(mode, 0)) + int(amount)
        extension = {"reason": reason, "increments": dict(increments), "created_at": now_iso()}
        budget["extensions"].append(extension)
        atomic_write_json(budget_tool.budget_path, budget)
        _append_locked(
            budget_tool.ledger_path,
            {"event": "budget_extended", "status": "extended", **extension},
        )
        return budget


def budget_status(config: Any = None, *, state_dir: str | Path | None = None) -> dict[str, Any]:
    return VisionBudget(config, state_dir=state_dir).status()


def reserve(
    mode: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    block: str | None = None,
    block_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return VisionBudget(config, state_dir=state_dir).reserve(
        mode,
        block=block,
        block_id=block_id,
        metadata=metadata,
    )


def finalize(
    reservation: str | Mapping[str, Any],
    status: str = "ok",
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    result: Any = None,
    error: str | None = None,
) -> dict[str, Any]:
    return VisionBudget(config, state_dir=state_dir).finalize(reservation, status, result=result, error=error)


def record_preflight_rejection(
    mode: str,
    reason: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    stage: str = "preflight",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return VisionBudget(config, state_dir=state_dir).record_preflight_rejection(
        mode,
        reason,
        stage=stage,
        metadata=metadata,
    )


__all__ = [
    "BudgetError",
    "BudgetExceeded",
    "BudgetNotInitialized",
    "DEFAULT_CEILINGS",
    "MODES",
    "VisionBudget",
    "budget_status",
    "compute_quota_delta",
    "extend_budget",
    "finalize",
    "init_budget",
    "record_preflight_rejection",
    "record_quota_snapshot",
    "reserve",
]
