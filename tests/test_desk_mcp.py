from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from stemma import cli, server
from stemma.config import RepoGuardError, StemmaConfig

PRIVILEGED = {"model", "crop_acte", "budget_file", "phase", "effort", "tombstones_path", "living_list", "show"}


@pytest.fixture
def desk_config(config, monkeypatch: pytest.MonkeyPatch) -> StemmaConfig:
    monkeypatch.setattr(server, "_config", lambda: config)
    return config


def test_desk_tools_have_no_privileged_params() -> None:
    for function in (server.desk_enqueue, server.desk_inbox, server.desk_update):
        assert PRIVILEGED.isdisjoint(inspect.signature(function).parameters)
    assert len(server.TOOL_FUNCTIONS) == 21


def test_desk_enqueue_search_outreach_decision(desk_config) -> None:
    search = server.desk_enqueue("search", site="geneanet", surname="Dupont", given="Jean", why="test")
    assert search["id"] == "S001" and search["kind"] == "search"
    outreach = server.desk_enqueue("outreach", site="geneanet", task="letter", surname="Martin")
    assert outreach["id"] == "O001" and outreach["kind"] == "outreach"
    bad_task = server.desk_enqueue("outreach", site="geneanet", surname="Martin")
    assert bad_task["code"] == "invalid_task"
    decision = server.desk_enqueue(
        "decision", title="Pick a date", options=["1900", {"label": "1901", "detail": "act B"}]
    )
    assert decision["id"] == "D001"
    no_options = server.desk_enqueue("decision", title="Pick a date")
    assert no_options["code"] == "invalid_options"


def test_desk_enqueue_rejects_lead_and_verdict_kinds(desk_config) -> None:
    lead = server.desk_enqueue("lead", title="human only")
    assert lead["code"] == "lead_refused" and lead["remedy"]
    for kind in ("answer", "choose", "sent", "resolve", "resolve_entry", "resolve_pause", "desk_open"):
        result = server.desk_enqueue(kind, site="geneanet", surname="Dupont")
        assert result["code"] == "invalid_kind", kind


def test_desk_enqueue_word_crop_and_symlink_refusal(desk_config, tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    from PIL import Image

    scan = desk_config.staging_path / "scan.png"
    Image.new("RGB", (200, 100), "white").save(scan)
    entry = server.desk_enqueue(
        "word_crop",
        entry_id="V01-C01",
        field="word",
        question="Which word?",
        readings=[{"text": "Dupont"}, {"text": "Dupond"}],
        image_path=str(scan),
        bbox=[0.1, 0.2, 0.3, 0.1],
        iiif_service_url="https://example.test/iiif/image1",
        line_text="le [?Dupont] mot",
    )
    assert entry["kind"] == "word_crop"
    assert entry["image_sha256"]
    assert entry["iiif_region"].startswith("https://example.test/iiif/image1/pct:")
    assert entry["tokens"] == ["[?Dupont]"]
    missing = server.desk_enqueue("word_crop", entry_id="V01-C02", field="f", question="q?")  # no readings
    assert missing["code"] == "invalid_word_crop"
    # Symlinked image path is refused before resolution.
    link = desk_config.staging_path / "link.png"
    link.symlink_to(scan)
    with pytest.raises(RepoGuardError):
        server.desk_enqueue(
            "word_crop", entry_id="V01-C03", field="f", question="q?", readings=["x"], image_path=str(link)
        )
    # Paths outside staging/, sources/ and crops/ are refused.
    with pytest.raises(RepoGuardError):
        server.desk_enqueue(
            "word_crop", entry_id="V01-C04", field="f", question="q?", readings=["x"], image_path="/etc/passwd"
        )
    # Invalid word_crop input becomes a structured error, not a crash.
    bad = server.desk_enqueue(
        "word_crop", entry_id="V01-C05", field="f", question="q?", readings=["x"], line_text="no markup"
    )
    assert bad["code"] == "arbitration_error"


def test_desk_enqueue_word_crop_with_examples(desk_config, tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    from PIL import Image

    scan = desk_config.staging_path / "scan.png"
    Image.new("RGB", (200, 100), "white").save(scan)
    example_img = desk_config.staging_path / "example.png"
    Image.new("RGB", (80, 40), "white").save(example_img)
    entry = server.desk_enqueue(
        "word_crop",
        entry_id="V01-C01",
        field="word",
        question="Which word?",
        readings=["Dupont"],
        image_path=str(scan),
        examples=[
            {"label": "Graphie A", "image_path": str(example_img), "bbox": [0.1, 0.1, 0.2, 0.2], "note": "net"},
            {"label": "Graphie B", "image_path": str(example_img)},
        ],
    )
    assert [e["label"] for e in entry["examples"]] == ["Graphie A", "Graphie B"]
    assert entry["examples"][0]["image_sha256"]
    # Every example image_path is confined to the image roots like image_path.
    with pytest.raises(RepoGuardError):
        server.desk_enqueue(
            "word_crop",
            entry_id="V01-C02",
            field="f",
            question="q?",
            readings=["x"],
            examples=[{"label": "L", "image_path": "/etc/passwd"}],
        )
    link = desk_config.staging_path / "ex-link.png"
    link.symlink_to(example_img)
    with pytest.raises(RepoGuardError):
        server.desk_enqueue(
            "word_crop",
            entry_id="V01-C03",
            field="f",
            question="q?",
            readings=["x"],
            examples=[{"label": "L", "image_path": str(link)}],
        )
    # An example without image_path is a structured error, not a crash.
    bad = server.desk_enqueue(
        "word_crop", entry_id="V01-C04", field="f", question="q?", readings=["x"], examples=[{"label": "L"}]
    )
    assert bad["code"] == "invalid_examples"
    # Too many examples -> structured arbitration error.
    many = server.desk_enqueue(
        "word_crop",
        entry_id="V01-C05",
        field="f",
        question="q?",
        readings=["x"],
        examples=[{"label": f"L{i}", "image_path": str(example_img)} for i in range(13)],
    )
    assert many["code"] == "arbitration_error"


def test_desk_update_ack_followup(desk_config) -> None:
    from stemma import desk_store

    desk_store.add_arb_followup("V01-C01", tags=["more_tc"], text="encore", config=desk_config)
    followup = desk_store.list_arb_followups(config=desk_config)[0]
    acked = server.desk_update(str(followup["id"]), "ack_followup", who="agent")
    assert acked["status"] == "acked" and acked["acked_at"]
    assert desk_store.list_arb_followups(config=desk_config) == []
    # Non-integer item_id -> structured error; unknown id -> desk_error.
    bad_id = server.desk_update("not-an-int", "ack_followup")
    assert bad_id["code"] == "invalid_followup_id"
    unknown = server.desk_update("999", "ack_followup")
    assert unknown["code"] == "desk_error"
    # ack_followup is NOT a verdict: the refusal list is unchanged otherwise.
    for action in ("answer", "choose", "sent", "resolve", "resolve_entry", "resolve_pause", "park", "undo", "lead"):
        result = server.desk_update("S001", action, text="x")
        assert result["code"] == "action_refused", action


def test_desk_inbox_views_and_since(desk_config) -> None:
    server.desk_enqueue("search", site="geneanet", surname="Dupont")
    summary = server.desk_inbox("summary")
    assert summary["view"] == "summary" and summary["open_searches"] == 1
    open_view = server.desk_inbox("open")
    assert [item["id"] for item in open_view["items"]] == ["S001"]
    inbox = server.desk_inbox("inbox")
    assert inbox["view"] == "inbox" and inbox["items"] == []
    handoff = server.desk_inbox("handoff")
    assert "Stemma desk handoff" in handoff["text"]
    since = server.desk_inbox("inbox", since="2999-01-01T00:00:00+00:00")
    assert since["resolved_pauses"] == []
    bad_view = server.desk_inbox("bogus")
    assert bad_view["code"] == "desk_error"
    bad_since = server.desk_inbox("inbox", since="not-a-date")
    assert bad_since["code"] == "desk_error"


def test_desk_inbox_handoff_lists_answered_awaiting_claim(desk_config) -> None:
    """The MCP handoff view gives agents visibility into ready human answers."""

    from stemma import desk_store

    server.desk_enqueue("search", site="geneanet", surname="Dupont", title="Recherche Dupont")
    # The human answers via the CLI/store (MCP deliberately has no verdict tool).
    desk_store.answer_search("S001", "found", note="trouvé", config=desk_config)
    handoff = server.desk_inbox("handoff")
    assert "S001" in handoff["text"]
    assert "Answered awaiting claim" in handoff["text"]
    assert "Recherche Dupont" in handoff["text"]
    # Once a human claims the item, it leaves the answered-awaiting-claim list.
    server.desk_update("S001", "take", who="marie")
    handoff = server.desk_inbox("handoff")
    assert "S001" not in handoff["text"]


def test_desk_update_take_reply_close_and_verdict_refusal(desk_config) -> None:
    server.desk_enqueue("search", site="geneanet", surname="Dupont")
    taken = server.desk_update("S001", "take", who="agent")
    assert taken["taken_by"] == "agent"
    reply = server.desk_update("S001", "reply", text="je vérifie", ask_again=True)
    assert reply["status"] == "open" and reply["taken_by"] is None
    assert reply["messages"][-1]["source"] == "agent_note"
    closed = server.desk_update("S001", "close", text="terminé")
    assert closed["status"] == "closed"
    # MCP close records an agent note: role='agent', source='agent_note'.
    close_message = closed["messages"][-1]
    assert close_message["kind"] == "close"
    assert close_message["role"] == "agent"
    assert close_message["source"] == "agent_note"
    assert close_message["safety_flags_json"] == []  # agent text is not inspect_text-audited
    for action in ("answer", "choose", "sent", "resolve", "resolve_entry", "resolve_pause", "park", "undo", "lead"):
        result = server.desk_update("S001", action, text="x")
        assert result["code"] == "action_refused", action
        assert "human-only" in result["remedy"] or "CLI" in result["remedy"]
    unknown = server.desk_update("S999", "take")
    assert unknown["code"] == "desk_error"


def test_search_links_tool_passes_config(desk_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    links = server.search_links("Dupont")
    assert len(links) == 11  # default selection unchanged without custom sites
    # With custom sites configured, they apply transparently (no schema change).
    root = tmp_path / "custom-repo"
    (root / "state").mkdir(parents=True)
    (root / "stemma.yaml").write_text(
        "connectors:\n  custom_search_sites:\n    mono: https://archives.example.test/search\n", encoding="utf-8"
    )
    custom_cfg = StemmaConfig.load(root)
    monkeypatch.setattr(server, "_config", lambda: custom_cfg)
    links = server.search_links("Dupont")
    assert {link["site"] for link in links} >= {"mono"}
    assert len(links) == 12


def test_no_verdict_tools_exposed() -> None:
    names = {function.__name__ for function in server.TOOL_FUNCTIONS}
    assert not names.intersection(
        {"answer", "choose", "sent", "resolve_pause", "resolve_entry", "desk_open", "add_lead", "undo_item"}
    )


# ---------------------------------------------------------------------------
# CLI: stemma desk
# ---------------------------------------------------------------------------


def _run_cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    status = cli.main(argv)
    return status, capsys.readouterr().out


def _desk_argv(root: str, *args: str) -> list[str]:
    return ["desk", *args, "--root", root]


def test_cli_desk_ask_build_sites(config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    root = str(config.root)
    ask = _desk_argv(root, "ask", "--site", "geneanet", "--surname", "Dupont", "--given", "Jean")
    status, out = _run_cli(capsys, ask)
    assert status == 0
    assert json.loads(out)["id"] == "S001"
    status, out = _run_cli(capsys, ask)
    assert status == 0 and json.loads(out)["deduplicated"] is True
    status, out = _run_cli(capsys, _desk_argv(root, "build", "--site", "familysearch", "--surname", "Dupont"))
    assert status == 0 and json.loads(out)["in_link"] == ["surname"]
    status, out = _run_cli(capsys, _desk_argv(root, "sites"))
    assert status == 0 and len(json.loads(out)) == 20
    # human_because enforced through the CLI too (exit 2 + actionable error).
    status = cli.main(_desk_argv(root, "ask", "--site", "agatha", "--surname", "Dupont"))
    assert status == 2
    assert "human_because" in capsys.readouterr().err


def test_cli_desk_decide_list_take_reply_close(
    config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    root = str(config.root)
    status, out = _run_cli(
        capsys,
        _desk_argv(root, "decide", "--title", "Pick a date", "--option", "1900|act A", "--option", "1901"),
    )
    assert status == 0 and json.loads(out)["id"] == "D001"
    status, out = _run_cli(capsys, _desk_argv(root, "list", "--kind", "decision"))
    assert status == 0 and [item["id"] for item in json.loads(out)] == ["D001"]
    status, out = _run_cli(capsys, _desk_argv(root, "take", "D001", "--who", "marie"))
    assert status == 0 and json.loads(out)["taken_by"] == "marie"
    status, out = _run_cli(capsys, _desk_argv(root, "reply", "D001", "Je vérifie", "--ask"))
    assert status == 0
    replied = json.loads(out)
    assert replied["status"] == "open" and replied["messages"][-1]["source"] == "human_note"
    status, out = _run_cli(capsys, _desk_argv(root, "close", "D001", "terminé"))
    assert status == 0 and json.loads(out)["status"] == "closed"


def test_cli_desk_park_unpark_inbox_clean(
    config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STEMMA_REPO_ROOT", raising=False)
    root = str(config.root)
    _run_cli(capsys, _desk_argv(root, "ask", "--site", "geneanet", "--surname", "Dupont"))
    status, out = _run_cli(capsys, _desk_argv(root, "park", "S001", "--reason", "attente"))
    assert status == 0 and json.loads(out)["status"] == "parked"
    status, out = _run_cli(capsys, _desk_argv(root, "unpark", "S001"))
    assert status == 0 and json.loads(out)["status"] == "open"
    status, out = _run_cli(capsys, _desk_argv(root, "inbox", "--view", "summary"))
    assert status == 0 and json.loads(out)["open_searches"] == 1
    status, out = _run_cli(capsys, _desk_argv(root, "inbox", "--view", "handoff"))
    assert status == 0 and "Stemma desk handoff" in out  # plain text, not JSON
    status, out = _run_cli(capsys, _desk_argv(root, "inbox", "--view", "open", "--since", "2999-01-01T00:00:00+00:00"))
    assert status == 0
    status, out = _run_cli(capsys, _desk_argv(root, "clean"))
    assert status == 0 and json.loads(out)["dry_run"] is True  # safe default
    status, out = _run_cli(capsys, _desk_argv(root, "clean", "--older-than", "7", "--no-dry-run"))
    assert status == 0 and json.loads(out)["dry_run"] is False
    status, out = _run_cli(capsys, _desk_argv(root, "list", "--status", "open", "--limit", "5"))
    assert status == 0 and len(json.loads(out)) == 1
