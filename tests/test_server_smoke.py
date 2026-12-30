from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from stemma import server

PRIVILEGED = {"model", "crop_acte", "budget_file", "phase", "effort", "tombstones_path", "living_list", "show"}
EXPECTED_TOOLS = {
    "gedcom_query",
    "gedcom_audit",
    "gedcom_check",
    "index_check",
    "convert_republican_date",
    "enhance_crop",
    "vision_screen",
    "vision_transcribe",
    "budget_status",
    "registry_log",
    "hitl_status",
    "matchid_search",
    "archive_policy",
    "claims_summary",
    "claims_record",
    "search_links",
    "desk_enqueue",
    "desk_inbox",
    "desk_update",
    "phase2_plan",
    "phase2_apply",
}

# name -> (readOnlyHint, destructiveHint, idempotentHint, openWorldHint)
EXPECTED_ANNOTATIONS = {
    "gedcom_query": (True, False, True, False),
    "gedcom_audit": (True, False, True, False),
    "gedcom_check": (True, False, True, False),
    "index_check": (True, False, True, False),
    "convert_republican_date": (True, False, True, False),
    "budget_status": (True, False, True, False),
    "hitl_status": (True, False, True, False),
    "matchid_search": (True, False, True, True),
    "enhance_crop": (False, False, False, False),
    "registry_log": (False, False, False, False),
    "vision_screen": (False, False, False, True),
    "vision_transcribe": (False, False, False, True),
    "archive_policy": (True, False, True, False),
    "claims_summary": (True, False, True, False),
    "claims_record": (False, False, False, False),
    "search_links": (True, False, True, False),
    "desk_enqueue": (False, False, False, False),
    "desk_inbox": (True, False, True, False),
    "desk_update": (False, False, False, False),
    "phase2_plan": (True, False, True, False),
    "phase2_apply": (False, True, False, False),
}


def test_real_fastmcp_tool_list_and_schemas_have_no_privileged_params() -> None:
    pytest.importorskip("fastmcp")
    mcp = server.build_server()
    tools = asyncio.run(mcp.list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    for tool in tools:
        properties = tool.parameters.get("properties", {})
        assert PRIVILEGED.isdisjoint(properties), (tool.name, properties)
    for function in server.TOOL_FUNCTIONS:
        assert PRIVILEGED.isdisjoint(inspect.signature(function).parameters)


def test_all_tools_expose_honest_annotations_and_descriptions() -> None:
    pytest.importorskip("fastmcp")
    mcp = server.build_server()
    tools = asyncio.run(mcp.list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    assert set(EXPECTED_ANNOTATIONS) == EXPECTED_TOOLS
    for tool in tools:
        annotations = tool.annotations
        assert annotations is not None, tool.name
        expected = EXPECTED_ANNOTATIONS[tool.name]
        actual = (
            annotations.read_only_hint,
            annotations.destructive_hint,
            annotations.idempotent_hint,
            annotations.open_world_hint,
        )
        assert actual == expected, (tool.name, actual, expected)
        assert tool.description and tool.description.strip(), tool.name
        # The MCP wire format uses the camelCase aliases.
        dumped = annotations.model_dump(by_alias=True, exclude_none=True)
        assert dumped["readOnlyHint"] is expected[0]
        assert dumped["destructiveHint"] is expected[1]
        assert dumped["idempotentHint"] is expected[2]
        assert dumped["openWorldHint"] is expected[3]


def test_paginated_gedcom_query_tool(family_gedcom: str) -> None:
    result = server.gedcom_query("Jean", "exact", 1, 0, gedcom_text=family_gedcom)
    assert result["total"] == 2 and result["count"] == 1
    assert result["has_more"] is True
    second = server.gedcom_query("Jean", "exact", 1, 1, gedcom_text=family_gedcom)
    assert second["has_more"] is False


def test_missing_mcp_extra_has_clean_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "fastmcp", None)
    assert server.main() == 2
    assert "Install stemma[mcp]" in capsys.readouterr().err


def test_index_check_mcp_has_no_tombstones_path_parameter() -> None:
    assert "tombstones_path" not in inspect.signature(server.index_check).parameters
    pytest.importorskip("fastmcp")
    tool = asyncio.run(server.build_server().get_tool("index_check"))
    assert tool is not None
    assert "tombstones_path" not in tool.parameters.get("properties", {})


# ---------------------------------------------------------------------------
# Lot #9: matchid_search MCP bounds
# ---------------------------------------------------------------------------


def test_matchid_search_mcp_rejects_out_of_bounds_max_pages(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    for bad in (0, 6, -1, 99):
        result = server.matchid_search("Jean Dupont", max_pages=bad)
        assert result["code"] == "invalid_max_pages"
        assert result["remedy"] == "Use max_pages between 1 and 5"
        assert result["error"]


def test_matchid_search_mcp_enforces_deadline_and_drops_pages(config, monkeypatch) -> None:
    monkeypatch.setattr(server, "_config", lambda: config)
    captured: dict[str, object] = {}

    def fake_search(*args, **kwargs):
        captured.update(kwargs)
        return {
            "query": "Jean Dupont",
            "pages": [{"raw": "page"}],
            "results": [{"id": "1"}],
            "count": 1,
        }

    monkeypatch.setattr("stemma.connectors.matchid.matchid_search", fake_search)
    result = server.matchid_search("Jean Dupont", max_pages=2)
    assert captured["deadline_s"] == 15.0
    assert captured["fail_fast_retry_after_s"] == 10.0
    assert captured["max_pages"] == 2
    assert "pages" not in result
    assert result["results"] == [{"id": "1"}]


def test_matchid_client_search_keeps_pages_and_honors_deadline(config, monkeypatch) -> None:
    from stemma.connectors.iiif import HTTPResult
    from stemma.connectors.matchid import MatchidClient, MatchidError

    def transport(url, headers=None):
        # A full page each time so pagination continues to the next page.
        return HTTPResult(200, {}, json.dumps({"results": [{"id": "1"}] * 20}).encode(), url)

    client = MatchidClient(config, base_url="https://example.test/search", transport=transport)
    # Without a deadline the client is unchanged and keeps the raw pages.
    result = client.search("Jean Dupont", max_pages=2, size=20)
    assert "pages" in result and len(result["pages"]) == 2
    # With a deadline, the monotonic clock is checked between pages.
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        # started + first page check read ~0s; the second page check reads 100s.
        return 0.0 if calls["n"] <= 2 else 100.0

    monkeypatch.setattr("stemma.connectors.matchid.time.monotonic", fake_monotonic)
    with pytest.raises(MatchidError) as excinfo:
        client.search("Jean Dupont", max_pages=5, size=20, deadline_s=15.0)
    assert excinfo.value.code == "deadline_exceeded"
    assert excinfo.value.remedy


# ---------------------------------------------------------------------------
# Lot #9: structured MCP errors without masking HitlPauseError
# ---------------------------------------------------------------------------


def test_structured_error_helper_shape() -> None:
    error = server._structured_error("boom", "some_code", "fix it", retry_after_s=3.0)
    assert error == {"error": "boom", "code": "some_code", "remedy": "fix it", "retry_after_s": 3.0}


def test_mcp_wrapper_returns_structured_errors(config, monkeypatch) -> None:
    from stemma.config import RepoGuardError
    from stemma.connectors.matchid import MatchidError
    from stemma.imaging import ImagingError

    monkeypatch.setattr(server, "_config", lambda: config)

    def raise_repo_guard(*args, **kwargs):
        raise RepoGuardError("escape attempted")

    def raise_imaging(*args, **kwargs):
        raise ImagingError("bad image")

    def raise_matchid(*args, **kwargs):
        raise MatchidError("http 500", code="http_error", remedy="retry later")

    for function, code in (
        (raise_repo_guard, "path_refused"),
        (raise_imaging, "imaging_error"),
        (raise_matchid, "http_error"),
    ):
        result = server._wrap_tool(function)()
        assert result["code"] == code
        assert result["error"]
        assert result["remedy"]
    # Direct Python calls to the unwrapped functions keep raising.
    with pytest.raises(RepoGuardError):
        raise_repo_guard()


def test_mcp_wrapper_never_masks_hitl_pause() -> None:
    from stemma.hitl import HitlPauseError

    def raise_hitl(*args, **kwargs):
        raise HitlPauseError({"pause_id": "pause-1", "portal": "agatha", "reason": "recaptcha"})

    with pytest.raises(HitlPauseError) as excinfo:
        server._wrap_tool(raise_hitl)()
    assert excinfo.value.pause_id == "pause-1"
    assert excinfo.value.portal == "agatha"


def test_mcp_wrapper_installed_on_registered_tools(config, monkeypatch) -> None:
    pytest.importorskip("fastmcp")
    monkeypatch.setattr(server, "_config", lambda: config)
    mcp = server.build_server()
    tool = asyncio.run(mcp.get_tool("gedcom_query"))
    assert tool is not None
    # A path outside the repository root becomes a structured error payload
    # at the MCP layer while the direct Python call keeps raising.
    result = tool.fn(query="Jean", gedcom_path="/etc/passwd")
    assert result["code"] == "path_refused"
    assert result["remedy"]
    with pytest.raises(PermissionError):
        server.gedcom_query("Jean", gedcom_path="/etc/passwd")


# ---------------------------------------------------------------------------
# Lot #9: real stdio MCP smoke test
# ---------------------------------------------------------------------------


def test_stdio_mcp_smoke_initialize_and_tools_list(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    import select
    import time

    repo_root = Path(__file__).resolve().parent.parent
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "stemma-smoke", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    payload = "".join(json.dumps(message) + "\n" for message in messages).encode()
    env = {**os.environ, "HOME": "/nonexistent", "STEMMA_REPO_ROOT": str(tmp_path)}
    process = subprocess.Popen(
        [sys.executable, "-m", "stemma.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=repo_root,
    )
    assert process.stdin is not None and process.stdout is not None
    responses: dict[int, dict] = {}
    buffer = b""
    try:
        # Keep stdin open until both responses arrived: closing it early races
        # the server's message loop and can drop the tools/list request.
        process.stdin.write(payload)
        process.stdin.flush()
        deadline = time.monotonic() + 15.0
        while len(responses) < 2 and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if line.strip():
                    message = json.loads(line)
                    if "id" in message:
                        responses[message["id"]] = message
    finally:
        process.stdin.close()
        process.wait(timeout=15)
    stderr = process.stderr.read().decode() if process.stderr is not None else ""
    assert process.returncode == 0, stderr[-2000:]
    assert 1 in responses, stderr[-2000:]
    assert responses[1]["result"]["serverInfo"]["name"] == "stemma"
    assert 2 in responses, stderr[-2000:]
    tools = responses[2]["result"]["tools"]
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    assert len(tools) == 21
    for tool in tools:
        properties = tool.get("inputSchema", {}).get("properties", {})
        assert PRIVILEGED.isdisjoint(properties), tool["name"]
        assert tool.get("description", "").strip(), tool["name"]
        annotations = tool.get("annotations") or {}
        expected = EXPECTED_ANNOTATIONS[tool["name"]]
        assert annotations.get("readOnlyHint") is expected[0], tool["name"]
        assert annotations.get("destructiveHint") is expected[1], tool["name"]
        assert annotations.get("idempotentHint") is expected[2], tool["name"]
        assert annotations.get("openWorldHint") is expected[3], tool["name"]
