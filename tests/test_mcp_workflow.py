"""MCP workflow tests: claims_record, claims_summary items, phase2_plan/apply.

Synthetic fixtures only (Jean Dupont, Commune-Test, example.test).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from stemma import living, server
from stemma.claims import ClaimError, project_claims
from stemma.config import RepoGuardError
from stemma.phase2 import compact_phase2_plan
from stemma.state_io import read_jsonl

TRANSCRIPT = "Acte de naissance : Jean Dupont, né le 1 janvier 1900 à Commune-Test (example.test)."


@pytest.fixture()
def transcript(config) -> Path:
    path = config.sources_path / "transcript.txt"
    path.write_text(TRANSCRIPT, encoding="utf-8")
    return path


def _create(server_mod, config, transcript: Path, statement: str, source_id: str = "S1") -> dict:
    return server_mod.claims_record(
        "create",
        statement=statement,
        kind="birth",
        source_id=source_id,
        quotes=["Jean Dupont"],
        text_path=str(transcript),
        origin="registre-communal",
    )


# ---------------------------------------------------------------------------
# claims_record: create / add_source / add_review
# ---------------------------------------------------------------------------


def test_claims_record_create(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    result = _create(server, config, transcript, "Jean Dupont né à Commune-Test")
    assert result["claim"]["id"] == "K001"
    assert result["claim"]["status"] == "open"
    assert result["source"]["source_id"] == "S1"
    events = read_jsonl(config.state_path / "claims.jsonl")
    assert [event["event"] for event in events] == ["claim_created", "source_added"]


def test_claims_record_add_source(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    _create(server, config, transcript, "Jean Dupont né à Commune-Test")
    result = server.claims_record(
        "add_source",
        claim_id="K001",
        source_id="S2",
        quotes=["Commune-Test"],
        text_path=str(transcript),
        origin="registre-paroissial",
    )
    assert result["source"]["source_id"] == "S2"
    claim = project_claims(read_jsonl(config.state_path / "claims.jsonl"))["K001"]
    assert [source["source_id"] for source in claim["sources"]] == ["S1", "S2"]


def test_claims_record_add_review_forces_kind_ai(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    _create(server, config, transcript, "Jean Dupont né à Commune-Test")
    result = server.claims_record("add_review", claim_id="K001", reviewer="agent-1", verdict="confirmed")
    assert result["review"]["kind"] == "ai"
    events = read_jsonl(config.state_path / "claims.jsonl")
    review_event = [event for event in events if event["event"] == "review_added"][-1]
    assert review_event["payload"]["kind"] == "ai"
    assert review_event["payload"]["reviewer"] == "agent-1"


def test_claims_record_rejects_set_status(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record("set_status", claim_id="K001", verdict="proved")
    assert excinfo.value.code == "unexpected_parameters"
    wrapped = server._wrap_tool(server.claims_record)
    result = wrapped("set_status", claim_id="K001")
    assert result["code"] == "unexpected_parameters"
    assert "create" in result["error"] and "add_review" in result["error"]


def test_claims_record_rejects_kind_on_add_review(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    _create(server, config, transcript, "Jean Dupont né à Commune-Test")
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record("add_review", claim_id="K001", reviewer="r", verdict="v", kind="human")
    assert excinfo.value.code == "unexpected_parameters"
    assert "kind" in str(excinfo.value)


def test_claims_record_rejects_disallowed_params_per_action(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    # statement/kind are not allowed on add_source; reviewer is not allowed on create.
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record(
            "add_source",
            claim_id="K001",
            source_id="S2",
            quotes=["Jean Dupont"],
            text_path=str(transcript),
            origin="x",
            statement="nope",
        )
    assert excinfo.value.code == "unexpected_parameters"
    assert "statement" in str(excinfo.value)
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record(
            "create",
            statement="s",
            kind="birth",
            source_id="S1",
            quotes=["Jean Dupont"],
            text_path=str(transcript),
            origin="x",
            reviewer="r",
        )
    assert excinfo.value.code == "unexpected_parameters"
    assert "reviewer" in str(excinfo.value)
    # Missing required parameters are rejected too.
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record("create", statement="s")
    assert excinfo.value.code == "unexpected_parameters"


def test_claims_record_rejects_unknown_action(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    with pytest.raises(ClaimError) as excinfo:
        server.claims_record("merge_claims")
    assert excinfo.value.code == "unexpected_parameters"


# ---------------------------------------------------------------------------
# claims_record: strict text_path confinement (sources/ + staging/ only)
# ---------------------------------------------------------------------------


def test_claims_record_text_path_confinement(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    root = config.root
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (config.state_path / "desk-runtime.json").write_text("{}", encoding="utf-8")
    living.add_living_person("Marie Martin", config=config)
    bad_paths = [
        root / ".env",
        config.state_path / "desk-runtime.json",
        config.state_path / living.LIVING_FILE,
        config.gedcom_path,
    ]
    for bad in bad_paths:
        with pytest.raises(RepoGuardError):
            server.claims_record(
                "create",
                statement="s",
                kind="birth",
                source_id="S1",
                quotes=["Jean Dupont"],
                text_path=str(bad),
                origin="x",
            )
        wrapped = server._wrap_tool(server.claims_record)
        result = wrapped(
            "create",
            statement="s",
            kind="birth",
            source_id="S1",
            quotes=["Jean Dupont"],
            text_path=str(bad),
            origin="x",
        )
        assert result["code"] == "path_refused", bad


def test_claims_record_text_path_symlink_refused(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    link = config.sources_path / "link.txt"
    link.symlink_to(transcript)
    with pytest.raises(RepoGuardError):
        server.claims_record(
            "create",
            statement="s",
            kind="birth",
            source_id="S1",
            quotes=["Jean Dupont"],
            text_path=str(link),
            origin="x",
        )
    escape = config.sources_path / "escape.txt"
    escape.symlink_to(config.root / ".env")
    with pytest.raises(RepoGuardError):
        server.claims_record(
            "create",
            statement="s",
            kind="birth",
            source_id="S1",
            quotes=["Jean Dupont"],
            text_path=str(escape),
            origin="x",
        )


def test_claims_record_text_path_staging_allowed(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    staged = config.staging_path / "transcript.txt"
    staged.write_text(TRANSCRIPT, encoding="utf-8")
    result = server.claims_record(
        "create",
        statement="Jean Dupont né à Commune-Test",
        kind="birth",
        source_id="S1",
        quotes=["Jean Dupont"],
        text_path=str(staged),
        origin="x",
    )
    assert result["claim"]["id"] == "K001"


# ---------------------------------------------------------------------------
# claims_summary(include_items=True): redaction + pagination
# ---------------------------------------------------------------------------


def test_claims_summary_backwards_compatible_without_items(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    result = server.claims_summary()
    assert "items" not in result
    assert result["total"] == 0


def test_claims_summary_items_redacted_and_paginated(config, monkeypatch, transcript) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    living.add_living_person("Jean Dupont", config=config)
    for index in range(3):
        _create(server, config, transcript, f"Jean Dupont né à Commune-Test ({index})", source_id=f"S{index}")
    page = server.claims_summary(include_items=True, limit=2, offset=0)
    assert page["total_count"] == 3
    assert page["has_more"] is True
    assert page["limit"] == 2 and page["offset"] == 0
    assert len(page["items"]) == 2
    for item in page["items"]:
        assert "Jean Dupont" not in item["statement"]
        assert "J... D..." in item["statement"]
        assert set(item) == {"id", "statement", "kind", "status", "generation", "source_ids"}
    second = server.claims_summary(include_items=True, limit=2, offset=2)
    assert second["has_more"] is False
    assert len(second["items"]) == 1
    assert second["items"][0]["source_ids"] == ["S2"]
    # Status filter + clamping.
    open_page = server.claims_summary(include_items=True, status="open")
    assert open_page["total_count"] == 3
    proved_page = server.claims_summary(include_items=True, status="proved")
    assert proved_page["total_count"] == 0 and proved_page["items"] == []
    clamped = server.claims_summary(include_items=True, limit=999, offset=-5)
    assert clamped["limit"] == 200 and clamped["offset"] == 0
    with pytest.raises(ClaimError):
        server.claims_summary(include_items=True, status="bogus")


# ---------------------------------------------------------------------------
# phase2_plan / phase2_apply
# ---------------------------------------------------------------------------


def test_compact_phase2_plan_scrubs_host_paths(config) -> None:
    root = str(config.root)
    plan = {
        "root": root,
        "staging_root": str(config.staging_path),
        "files": [
            {
                "source": str(config.staging_path / "x.txt"),
                "staged_path": "x.txt",
                "destination": "x.txt",
                "sha256": "abc123",
                "size_bytes": 1,
                "allowed": True,
                "destination_existed": False,
                "destination_sha256": None,
            }
        ],
        "warnings": [f"Blocked destination: {root}/state/evil.json"],
        "arbitration": [{"id": "V01"}],
    }
    compact = compact_phase2_plan(plan)
    serialized = json.dumps(compact)
    assert root not in serialized
    assert str(config.staging_path) not in serialized
    assert "source" not in compact["files"][0]
    assert "root" not in compact and "staging_root" not in compact
    assert compact["ready_count"] == 1 and compact["blocked_count"] == 0
    assert compact["arbitration_count"] == 1
    assert len(compact["plan_sha256"]) == 64
    # Deterministic: same input -> same digest.
    assert compact_phase2_plan(plan)["plan_sha256"] == compact["plan_sha256"]


def test_phase2_plan_zero_host_paths(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    staged = config.staging_path / "data" / "tree.ged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(config.gedcom_path.read_text(encoding="utf-8"), encoding="utf-8")
    blocked = config.staging_path / "state" / "evil.json"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("{}", encoding="utf-8")
    plan = server.phase2_plan()
    serialized = json.dumps(plan)
    assert str(config.root) not in serialized
    assert plan["ready_count"] == 1
    assert plan["blocked_count"] == 1
    assert any("state/evil.json" in warning for warning in plan["warnings"])


def test_phase2_apply_disabled_by_default(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    result = server.phase2_apply("whatever")
    assert result["code"] == "mcp_apply_disabled"
    assert "allow_mcp_apply" in result["remedy"]


def test_phase2_apply_with_opt_in_and_matching_sha(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    config.phase2["allow_mcp_apply"] = True
    staged = config.staging_path / "notes.txt"
    staged.write_text("hello\n", encoding="utf-8")
    plan = server.phase2_plan()
    assert plan["ready_count"] == 1 and plan["blocked_count"] == 0
    # Dry-run first: nothing written.
    preview = server.phase2_apply(plan["plan_sha256"], dry_run=True)
    assert preview["dry_run"] is True
    assert preview["applied"] == []
    assert preview["files_count"] == 1
    assert not (config.root / "notes.txt").exists()
    # Real apply with the matching digest.
    result = server.phase2_apply(plan["plan_sha256"], dry_run=False)
    assert result["dry_run"] is False
    assert result["applied"] == ["notes.txt"]
    assert result["files_count"] == 1
    assert (config.root / "notes.txt").read_text(encoding="utf-8") == "hello\n"
    assert str(config.root) not in json.dumps(result)


def test_phase2_apply_rejects_stale_sha(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    config.phase2["allow_mcp_apply"] = True
    (config.staging_path / "a.txt").write_text("a\n", encoding="utf-8")
    plan = server.phase2_plan()
    # Staging changes after the plan was read.
    (config.staging_path / "b.txt").write_text("b\n", encoding="utf-8")
    result = server.phase2_apply(plan["plan_sha256"], dry_run=False)
    assert result["code"] == "plan_mismatch"
    assert not (config.root / "a.txt").exists()


def test_phase2_apply_rejects_blocked_files(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    config.phase2["allow_mcp_apply"] = True
    blocked = config.staging_path / "state" / "evil.json"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("{}", encoding="utf-8")
    plan = server.phase2_plan()
    assert plan["blocked_count"] == 1
    result = server.phase2_apply(plan["plan_sha256"], dry_run=False)
    assert result["code"] == "blocked_files"
