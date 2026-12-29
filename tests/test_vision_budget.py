from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from stemma.vision_budget import BudgetExceeded, VisionBudget, extend_budget, init_budget


def test_preflight_is_free_and_reserve_tracks_attempts_and_billable(config) -> None:
    tool = VisionBudget(config)
    init_budget(config, ceilings={"screen": 1, "transcribe": 2, "carbon": 1}, force=True)
    tool.record_preflight_rejection("screen", "bad_image")
    status = tool.status()
    assert status["attempts"]["screen"] == 0
    assert status["billable_calls"]["screen"] == 0
    reservation = tool.reserve("screen")
    assert reservation["status"] == "reserved"
    status = tool.status()
    assert status["attempts"]["screen"] == 1
    assert status["billable_calls"]["screen"] == 1
    with pytest.raises(BudgetExceeded):
        tool.reserve("screen")
    finalized = tool.finalize(reservation, "failed", error="timeout")
    assert finalized["refunded"] is False
    status = tool.status()
    assert status["attempts"]["screen"] == 1
    assert status["billable_calls"]["screen"] == 1
    assert status["ledger"][-1]["status"] == "failed"
    assert status["ledger"][-1]["refunded"] is False


def test_block_caps_and_human_extension(config) -> None:
    tool = VisionBudget(config)
    init_budget(
        config,
        ceilings={"screen": 5, "transcribe": 5, "carbon": 1},
        block_caps={"wave-1": 1},
        force=True,
    )
    tool.reserve("transcribe", block="wave-1")
    with pytest.raises(BudgetExceeded):
        tool.reserve("transcribe", block="wave-1")
    with pytest.raises(ValueError):
        extend_budget(config, "", increments={"screen": 1})
    extended = extend_budget(config, "human approved synthetic wave", increments={"screen": 2})
    assert extended["ceilings"]["screen"] == 7
    assert extended["extensions"][-1]["reason"] == "human approved synthetic wave"


def test_budget_never_lives_in_staging(config) -> None:
    with pytest.raises(Exception):
        VisionBudget(config, state_dir=config.staging_path / "budget")


def test_short_locks_allow_multiple_process_like_writers(config) -> None:
    init_budget(config, ceilings={"screen": 8, "transcribe": 0, "carbon": 0}, force=True)

    def reserve_one(_: int) -> dict:
        return VisionBudget(config).reserve("screen")

    with ThreadPoolExecutor(max_workers=4) as pool:
        reservations = list(pool.map(reserve_one, range(8)))
    assert len({item["reservation_id"] for item in reservations}) == 8
    status = VisionBudget(config).status()
    assert status["attempts"]["screen"] == 8
    assert status["billable_calls"]["screen"] == 8
    # Every state transition is represented in the append-only ledger.
    assert sum(item.get("status") == "reserved" for item in status["ledger"]) == 8
    assert json.loads(Path(status["ledger_path"]).read_text(encoding="utf-8").splitlines()[0])["status"] == "reserved"
