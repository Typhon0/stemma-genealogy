from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import pytest

from stemma import desk_store
from stemma.arbitration import add_entry as add_arbitration
from stemma.arbitration import resolve_entry as resolve_arbitration
from stemma.desk_store import DeskError
from stemma.hitl import record_pause, resolve_pause


def test_user_version_and_wal_mode(config) -> None:
    desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    conn = sqlite3.connect(str(config.state_path / "desk.db"))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_prefixed_sequential_ids(config) -> None:
    s1 = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    s2 = desk_store.enqueue_search(site="geneanet", surname="Martin", config=config)
    o1 = desk_store.enqueue_search(site="geneanet", task="letter", surname="Dupont", config=config)
    v1 = desk_store.enqueue_search(site="geneanet", task="visit", surname="Moreau", config=config)
    d1 = desk_store.enqueue_decision(title="Pick a date", options=["1900", "1901"], config=config)
    l1 = desk_store.add_lead("Vu dans le registre de Commune-Test", config=config)
    assert (s1["id"], s2["id"]) == ("S001", "S002")
    assert (o1["id"], v1["id"]) == ("O001", "O002")
    assert o1["kind"] == "outreach" and o1["task"] == "letter"
    assert d1["id"] == "D001" and l1["id"] == "L001"
    assert l1["status"] == "answered"  # leads appear immediately in the inbox
    assert l1["messages"][0]["source"] == "human_note"


def test_concurrent_writers_and_simultaneous_readers(config) -> None:
    """Zero SQLITE_BUSY: isolation_level=None + BEGIN IMMEDIATE + busy_timeout."""

    errors: list[str] = []
    ids: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def writer(n: int) -> None:
        try:
            barrier.wait(timeout=15)
            for i in range(10):
                item = desk_store.enqueue_search(
                    site="geneanet", surname=f"Dupont{n}-{i}", config=config, again=True
                )
                with lock:
                    ids.append(item["id"])
                desk_store.list_items(config=config)
                desk_store.get_inbox_view("summary", config=config)
                desk_store.latest_event_seq(config=config)
        except Exception as exc:  # pragma: no cover - failure path
            with lock:
                errors.append(f"writer{n}: {exc!r}")

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(ids) == 80 and len(set(ids)) == 80  # atomic prefixed IDs
    assert desk_store.latest_event_seq(config=config) == 80
    assert len(desk_store.list_items(config=config, limit=1000)) == 80


def test_latest_event_seq_without_database(config) -> None:
    assert desk_store.latest_event_seq(config=config) == 0
    assert desk_store.list_items(config=config) == []
    assert not (config.state_path / "desk.db").exists()  # reads never create the DB


def test_enqueue_dedupe_and_again(config) -> None:
    first = desk_store.enqueue_search(site="geneanet", surname="Dupont", given="Jean", config=config)
    dup = desk_store.enqueue_search(site="geneanet", surname="Dupont", given="Jean", config=config)
    assert dup["id"] == first["id"] and dup["deduplicated"] is True
    again = desk_store.enqueue_search(site="geneanet", surname="Dupont", given="Jean", again=True, config=config)
    assert again["id"] != first["id"]


def test_human_because_enforced_for_allow_other_and_custom(config, tmp_path: Path) -> None:
    # agatha.arch.be is curated "allow": escalating to a human needs a reason.
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="agatha", surname="Dupont", config=config)
    ok = desk_store.enqueue_search(site="agatha", surname="Dupont", human_because="wall", config=config)
    assert ok["id"].startswith("S")
    # site "other" always requires human_because (and a url fact).
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="other", url="https://example.test/record/1", config=config)
    other = desk_store.enqueue_search(
        site="other", url="https://example.test/record/1", human_because="direct page", config=config
    )
    assert other["site"] == "other"
    # A custom host classified "unknown" also requires human_because.
    custom_root = tmp_path / "custom-repo"
    (custom_root / "state").mkdir(parents=True)
    (custom_root / "stemma.yaml").write_text(
        "connectors:\n  custom_search_sites:\n    mono: https://archives.example.test/search\n",
        encoding="utf-8",
    )
    from stemma.config import StemmaConfig

    custom_cfg = StemmaConfig.load(custom_root)
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="mono", surname="Dupont", config=custom_cfg)
    custom_ok = desk_store.enqueue_search(
        site="mono", surname="Dupont", human_because="local portal", config=custom_cfg
    )
    assert custom_ok["site"] == "mono"


def test_enqueue_rejects_bad_input(config) -> None:
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="geneanet", config=config)  # no search field
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="unknown-site", surname="Dupont", config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="geneanet", surname="Dupont", task="bogus", config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="geneanet", surname="Dupont", priority=9, config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_search(site="geneanet", surname="Dupont", why="x" * 321, config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_search(
            site="geneanet", surname="Dupont", year_from=1950, year_to=1900, config=config
        )


def test_enqueue_decision_option_bounds(config) -> None:
    with pytest.raises(DeskError):
        desk_store.enqueue_decision(title="T", options=["only"], config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_decision(title="T", options=[str(i) for i in range(9)], config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_decision(title="T", options=["a", "a"], config=config)
    with pytest.raises(DeskError):
        desk_store.enqueue_decision(title="", options=["a", "b"], config=config)
    ok = desk_store.enqueue_decision(
        title="Pick", options=[{"label": "1900", "detail": "act A"}, "1901"], allow_other=False, config=config
    )
    assert ok["payload_json"]["allow_other"] is False
    assert len(ok["payload_json"]["options"]) == 2


def test_answer_search_verdicts_and_positive_control(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    with pytest.raises(DeskError):
        desk_store.answer_search(item["id"], "maybe", config=config)
    with pytest.raises(DeskError):
        desk_store.answer_search(item["id"], "not-found", config=config)  # no positive control
    answered = desk_store.answer_search(
        item["id"], "not-found", control="Jean Dupont 1900 found in the synthetic test tree", config=config
    )
    assert answered["status"] == "answered"
    assert answered["answer_json"]["verdict"] == "not-found"
    assert answered["previous_state_json"] is not None
    # A letter may be answered not-found without a control.
    letter = desk_store.enqueue_search(site="geneanet", task="letter", surname="Martin", config=config)
    assert desk_store.answer_search(letter["id"], "not-found", config=config)["status"] == "answered"
    # Decisions cannot be answered with a search verdict.
    decision = desk_store.enqueue_decision(title="Pick", options=["a", "b"], config=config)
    with pytest.raises(DeskError):
        desk_store.answer_search(decision["id"], "found", config=config)


def test_choose_decision_and_mark_sent(config) -> None:
    decision = desk_store.enqueue_decision(title="Pick", options=["1900", "1901"], config=config)
    with pytest.raises(DeskError):
        desk_store.choose_decision(decision["id"], "1850", config=config)
    chosen = desk_store.choose_decision(decision["id"], "1900", note="act A", config=config)
    assert chosen["answer_json"]["choice"] == "1900"
    no_other = desk_store.enqueue_decision(title="Pick2", options=["a", "b"], allow_other=False, config=config)
    with pytest.raises(DeskError):
        desk_store.choose_decision(no_other["id"], "other", config=config)
    letter = desk_store.enqueue_search(site="geneanet", task="letter", surname="Dupont", config=config)
    with pytest.raises(DeskError):
        desk_store.mark_sent(letter["id"].replace("O", "S"), config=config)
    sent = desk_store.mark_sent(letter["id"], note="posted", config=config)
    assert sent["answer_json"]["sent"] is True and sent["status"] == "answered"


def test_undo_lifecycle(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    with pytest.raises(DeskError):
        desk_store.undo_item(item["id"], config=config)  # nothing to undo yet
    desk_store.answer_search(item["id"], "found", note="trouvé", config=config)
    undone = desk_store.undo_item(item["id"], config=config)
    assert undone["status"] == "open" and undone["answer_json"] is None
    assert undone["previous_state_json"] is None
    with pytest.raises(DeskError):
        desk_store.undo_item(item["id"], config=config)  # already cleared
    # undo works for choose / sent / park too
    decision = desk_store.enqueue_decision(title="Pick", options=["a", "b"], config=config)
    desk_store.choose_decision(decision["id"], "a", config=config)
    assert desk_store.undo_item(decision["id"], config=config)["status"] == "open"
    letter = desk_store.enqueue_search(site="geneanet", task="letter", surname="Dupont", config=config)
    desk_store.mark_sent(letter["id"], config=config)
    assert desk_store.undo_item(letter["id"], config=config)["status"] == "open"
    desk_store.park_item(item["id"], reason="wait", config=config)
    assert desk_store.undo_item(item["id"], config=config)["status"] == "open"
    # take clears the undo state; close refuses undo
    desk_store.answer_search(item["id"], "found", config=config)
    desk_store.take_item(item["id"], "marie", config=config)
    with pytest.raises(DeskError):
        desk_store.undo_item(item["id"], config=config)
    other = desk_store.enqueue_search(site="geneanet", surname="Martin", config=config)
    desk_store.close_item(other["id"], "done", "marie", config=config)
    with pytest.raises(DeskError):
        desk_store.undo_item(other["id"], config=config)


def test_take_reply_close_park_unpark(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    taken = desk_store.take_item(item["id"], "marie", config=config)
    assert taken["taken_by"] == "marie" and taken["taken_at"]
    with pytest.raises(DeskError):
        desk_store.take_item(item["id"], "", config=config)
    reply = desk_store.reply_item(item["id"], "Je vérifie", "marie", role="human", config=config)
    assert reply["messages"][-1]["source"] == "human_note"
    agent_reply = desk_store.reply_item(item["id"], "checking", "agent", config=config)
    assert agent_reply["messages"][-1]["source"] == "agent_note"
    reopened = desk_store.reply_item(item["id"], "encore ?", "marie", role="human", ask_again=True, config=config)
    assert reopened["status"] == "open" and reopened["taken_by"] is None
    parked = desk_store.park_item(item["id"], reason="attente", until="2027-01-01T00:00:00+00:00", config=config)
    assert parked["status"] == "parked" and parked["parked_reason"] == "attente"
    with pytest.raises(DeskError):
        desk_store.park_item(item["id"], until="not-a-date", config=config)
    assert desk_store.unpark_item(item["id"], config=config)["status"] == "open"
    with pytest.raises(DeskError):
        desk_store.unpark_item(item["id"], config=config)  # not parked
    with pytest.raises(DeskError):
        desk_store.close_item(item["id"], "", "marie", config=config)  # note required
    closed = desk_store.close_item(item["id"], "terminé", "marie", config=config)
    assert closed["status"] == "closed" and closed["previous_state_json"] is None
    with pytest.raises(DeskError):
        desk_store.reply_item(item["id"], "trop tard", "marie", role="human", config=config)


def test_close_item_role_human_vs_agent(config) -> None:
    """close_item(role=...) controls the message source and inspect_text audit."""

    human_item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    closed_human = desk_store.close_item(human_item["id"], "terminé", "marie", role="human", config=config)
    human_message = closed_human["messages"][-1]
    assert human_message["kind"] == "close"
    assert human_message["role"] == "human"
    assert human_message["source"] == "human_note"
    # Default role is 'human' (CLI path).
    default_item = desk_store.enqueue_search(site="geneanet", surname="Martin", config=config)
    closed_default = desk_store.close_item(default_item["id"], "terminé", "marie", config=config)
    assert closed_default["messages"][-1]["source"] == "human_note"
    # Human notes are inspect_text-audited; agent notes are not.
    bidi_item = desk_store.enqueue_search(site="geneanet", surname="Moreau", config=config)
    closed_bidi = desk_store.close_item(bidi_item["id"], "note\u202Ecache", "marie", role="human", config=config)
    assert "bidi_override" in closed_bidi["messages"][-1]["safety_flags_json"]
    agent_item = desk_store.enqueue_search(site="geneanet", surname="Pierre", config=config)
    closed_agent = desk_store.close_item(agent_item["id"], "note\u202Ecache", "agent", role="agent", config=config)
    agent_message = closed_agent["messages"][-1]
    assert agent_message["role"] == "agent"
    assert agent_message["source"] == "agent_note"
    assert agent_message["safety_flags_json"] == []
    assert agent_message["body"] == "note\u202Ecache"  # stored verbatim, not blocked
    fresh_item = desk_store.enqueue_search(site="geneanet", surname="Lucas", config=config)
    with pytest.raises(DeskError):
        desk_store.close_item(fresh_item["id"], "x", "agent", role="bogus", config=config)


def test_human_text_inspected_but_never_blocked(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    bidi = "texte\u202Ecache\u2066"
    reply = desk_store.reply_item(item["id"], bidi, "marie", role="human", config=config)
    message = reply["messages"][-1]
    assert message["source"] == "human_note"
    assert message["body"] == bidi  # stored as untrusted data, not discarded
    flags = message["safety_flags_json"]
    assert "bidi_override" in flags
    lead = desk_store.add_lead(f"note{bidi}", config=config)
    assert "bidi_override" in lead["messages"][0]["safety_flags_json"]


def test_attachments_magic_dedupe_symlink_and_size(config, tmp_path: Path) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 64
    att = desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    assert att["id"] == "A001" and att["mime"] == "image/png" and att["sha256"]
    stored = config.state_path / "desk-files" / att["stored_name"]
    assert stored.is_file() and stored.read_bytes() == png
    dup = desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    assert dup["deduplicated"] is True and dup["id"] == att["id"]
    # Magic bytes win over the filename.
    text = desk_store.add_attachment(item["id"], "fake.png", b"plain text evidence", config=config)
    assert text["mime"] == "text/plain"
    # Unrecognized binary is refused.
    with pytest.raises(DeskError):
        desk_store.add_attachment(item["id"], "evil.bin", b"\x00\x01\xff\xfe\x00binary", config=config)
    # Size limit (default 25 MiB from desk.max_upload_mb; explicit override here).
    with pytest.raises(DeskError):
        desk_store.add_attachment(item["id"], "big.png", png, max_bytes=8, config=config)
    # Symlinked upload path is refused (O_NOFOLLOW + lexical walk).
    real = tmp_path / "real.png"
    real.write_bytes(b"\x89PNG\r\n\x1a\n" + b"y" * 64)  # different bytes than att
    link = tmp_path / "link.png"
    link.symlink_to(real)
    with pytest.raises(DeskError):
        desk_store.add_attachment(item["id"], "link.png", link, config=config)
    # Path upload works for a regular file; identical bytes dedupe by sha256.
    from_path = desk_store.add_attachment(item["id"], "real.png", real, config=config)
    assert from_path["mime"] == "image/png"
    same_bytes = desk_store.add_attachment(item["id"], "real.png", real, config=config)
    assert same_bytes["deduplicated"] is True and same_bytes["id"] == from_path["id"]
    attachments = desk_store.list_attachments(item["id"], config=config)
    assert {a["id"] for a in attachments} == {att["id"], text["id"], from_path["id"]}
    deleted = desk_store.delete_attachment(text["id"], config=config)
    assert deleted["file_deleted"] is True
    assert len(desk_store.list_attachments(item["id"], config=config)) == 2
    with pytest.raises(DeskError):
        desk_store.delete_attachment("A999", config=config)


def test_attachment_part_file_cleaned_on_failure(config, monkeypatch: pytest.MonkeyPatch) -> None:
    """The O_EXCL|O_NOFOLLOW .part temporary never survives a failed write."""

    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 64

    def boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    files_dir = config.state_path / "desk-files"
    assert list(files_dir.iterdir()) == []  # no .part left behind
    assert desk_store.list_attachments(item["id"], config=config) == []  # transaction rolled back
    # A pre-existing (stale) .part is never clobbered nor deleted by O_EXCL.
    monkeypatch.undo()
    stale = files_dir / ".A001-scan.png.part"
    stale.write_bytes(b"stale")
    with pytest.raises(FileExistsError):
        desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    assert stale.read_bytes() == b"stale"  # untouched
    stale.unlink()
    ok = desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    assert ok["id"] == "A001" and (files_dir / ok["stored_name"]).is_file()


def test_clean_attachments_dry_run_then_delete(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 64
    att = desk_store.add_attachment(item["id"], "scan.png", png, config=config)
    stored = config.state_path / "desk-files" / att["stored_name"]
    # Open items are never cleaned, even with a zero-day cutoff.
    dry = desk_store.clean_attachments(older_than_days=0, dry_run=True, config=config)
    assert dry["dry_run"] is True and dry["candidates"] == [] and stored.is_file()
    # Orphan files older than the cutoff are reported (dry-run) then deleted.
    orphan = config.state_path / "desk-files" / "A999-orphan.png"
    orphan.write_bytes(png)
    old = 1_000_000_000  # 2001 — far older than any cutoff
    os.utime(orphan, (old, old))
    dry = desk_store.clean_attachments(older_than_days=30, dry_run=True, config=config)
    assert [o["stored_name"] for o in dry["orphans"]] == ["A999-orphan.png"]
    assert orphan.is_file()  # dry-run deletes nothing
    done = desk_store.clean_attachments(older_than_days=30, dry_run=False, config=config)
    assert done["dry_run"] is False and "A999-orphan.png" in done["deleted"]
    assert not orphan.exists()
    # Closed items older than the cutoff are cleaned (file + row).
    desk_store.close_item(item["id"], "done", "marie", config=config)
    old_time = 1_000_000_000
    os.utime(stored, (old_time, old_time))
    # The item's updated_at is recent, so force an old closed_at via the DB.
    conn = sqlite3.connect(str(config.state_path / "desk.db"))
    conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", ("2001-01-01T00:00:00+00:00", item["id"]))
    conn.commit()
    conn.close()
    cleaned = desk_store.clean_attachments(older_than_days=30, dry_run=False, config=config)
    assert att["stored_name"] in cleaned["deleted"]
    assert not stored.exists()
    assert desk_store.list_attachments(item["id"], config=config) == []


def test_get_board_snapshot_aggregates_live_jsonl(config) -> None:
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    pause = record_pause("agatha", "rec-1", "https://example.test/tab", "recaptcha", "Human needed", config=config)
    add_arbitration("V01-C01", "birth_date", "Which date?", [{"text": "1900"}], config=config)
    snapshot = desk_store.get_board_snapshot(config=config)
    assert [i["id"] for i in snapshot["items"]] == [item["id"]]
    assert snapshot["items"][0]["messages"] == [] and snapshot["items"][0]["attachments"] == []
    assert [p["pause_id"] for p in snapshot["hitl_pauses"]] == [pause["pause_id"]]
    assert [a["id"] for a in snapshot["arbitrations"]] == ["V01-C01"]
    # Only desk.db mutations create events; JSONL writes never touch desk.db.
    assert snapshot["event_seq"] == desk_store.latest_event_seq(config=config) == 1
    # Resolved pauses/arbitrations leave the active lists but stay in history.
    resolve_pause(pause["pause_id"], "continue manually", "note", config=config)
    resolve_arbitration("V01-C01", "1900", "ref", config=config)
    snapshot = desk_store.get_board_snapshot(config=config)
    assert snapshot["hitl_pauses"] == []
    assert snapshot["arbitrations"][0]["status"] == "resolved"
    # desk.db never duplicates the JSONL logs.
    assert not (config.state_path / "hitl_pauses.jsonl").read_text(encoding="utf-8").count("desk")


def test_get_inbox_view_summary_inbox_open_handoff(config) -> None:
    search = desk_store.enqueue_search(site="geneanet", surname="Dupont", config=config)
    desk_store.enqueue_decision(title="Pick", options=["a", "b"], config=config)
    pause = record_pause("agatha", "rec-1", None, "recaptcha", "Human needed", config=config)
    add_arbitration("V01-C01", "f", "q?", ["x"], config=config)

    summary = desk_store.get_inbox_view("summary", config=config)
    assert summary["open_searches"] == 1 and summary["open_decisions"] == 1
    assert summary["active_hitl_pauses"] == 1 and summary["open_arbitrations"] == 1
    assert summary["event_seq"] == 2

    open_view = desk_store.get_inbox_view("open", config=config)
    assert {i["id"] for i in open_view["items"]} == {search["id"], "D001"}
    assert len(open_view["hitl_pauses"]) == 1 and len(open_view["arbitrations"]) == 1

    # Answered-and-not-taken items land in the inbox; resolved JSONL entries too.
    desk_store.answer_search(search["id"], "found", note="ok", config=config)
    resolve_pause(pause["pause_id"], "continue", "note", config=config)
    resolve_arbitration("V01-C01", "x", "ref", config=config)
    inbox = desk_store.get_inbox_view("inbox", config=config)
    assert [i["id"] for i in inbox["items"]] == [search["id"]]
    assert [p["pause_id"] for p in inbox["resolved_pauses"]] == [pause["pause_id"]]
    assert [a["id"] for a in inbox["resolved_arbitrations"]] == ["V01-C01"]
    # ISO since filtering keeps only recent resolutions.
    future = desk_store.get_inbox_view("inbox", since="2999-01-01T00:00:00+00:00", config=config)
    assert future["resolved_pauses"] == [] and future["resolved_arbitrations"] == []
    assert [i["id"] for i in future["items"]] == [search["id"]]  # desk items are not since-filtered
    with pytest.raises(DeskError):
        desk_store.get_inbox_view("inbox", since="not-a-date", config=config)
    with pytest.raises(DeskError):
        desk_store.get_inbox_view("bogus", config=config)
    # Taken items leave the inbox.
    desk_store.take_item(search["id"], "marie", config=config)
    assert desk_store.get_inbox_view("inbox", config=config)["items"] == []

    handoff = desk_store.get_inbox_view("handoff", config=config)
    assert handoff["view"] == "handoff"
    assert "Stemma desk handoff" in handoff["text"] and "D001" in handoff["text"]


def test_handoff_lists_answered_awaiting_claim(config) -> None:
    """The handoff text lists ready human answers alongside the open queue."""

    search = desk_store.enqueue_search(site="geneanet", surname="Dupont", title="Recherche Dupont", config=config)
    desk_store.answer_search(search["id"], "found", note="trouvé", config=config)
    handoff = desk_store.get_inbox_view("handoff", config=config)
    assert "Answered awaiting claim" in handoff["text"]
    assert search["id"] in handoff["text"]
    assert "Recherche Dupont" in handoff["text"]
    # Up to 10 answered items are listed; a taken item leaves the list.
    desk_store.take_item(search["id"], "marie", config=config)
    handoff = desk_store.get_inbox_view("handoff", config=config)
    assert search["id"] not in handoff["text"]
    assert "Answered awaiting claim (ready human answers):" not in handoff["text"]


def test_get_item_and_list_items_filters(config) -> None:
    s1 = desk_store.enqueue_search(site="geneanet", surname="Dupont", branch="aisne", config=config)
    desk_store.enqueue_search(site="geneanet", surname="Martin", branch="oise", config=config)
    desk_store.enqueue_decision(title="Pick", options=["a", "b"], config=config)
    item = desk_store.get_item(s1["id"], config=config)
    assert item["id"] == s1["id"] and item["branch"] == "aisne"
    assert item["messages"] == [] and item["attachments"] == []
    with pytest.raises(DeskError):
        desk_store.get_item("S999", config=config)
    assert len(desk_store.list_items(kind="search", config=config)) == 2
    assert len(desk_store.list_items(branch="oise", config=config)) == 1
    assert len(desk_store.list_items(status="open", config=config)) == 3
    assert len(desk_store.list_items(limit=1, config=config)) == 1
    with pytest.raises(DeskError):
        desk_store.list_items(status="bogus", config=config)
    with pytest.raises(DeskError):
        desk_store.list_items(kind="bogus", config=config)
    with pytest.raises(DeskError):
        desk_store.list_items(limit=0, config=config)


def test_desk_defaults_merged_from_config(config) -> None:
    assert config.desk["port"] == 8865
    assert config.desk["lang"] == "fr"
    assert config.desk["max_upload_mb"] == 25
    assert config.desk["keep_files_days"] == 30
    assert config.connectors["custom_search_sites"] == {}


def test_desk_section_loaded_from_yaml(tmp_path: Path) -> None:
    from stemma.config import StemmaConfig

    root = tmp_path / "repo"
    root.mkdir()
    (root / "stemma.yaml").write_text(
        "desk:\n  port: 9999\n  max_upload_mb: 5\nconnectors:\n  custom_search_sites:\n    mono: https://example.test/search\n",
        encoding="utf-8",
    )
    cfg = StemmaConfig.load(root)
    assert cfg.desk["port"] == 9999 and cfg.desk["max_upload_mb"] == 5
    assert cfg.desk["lang"] == "fr" and cfg.desk["keep_files_days"] == 30  # defaults kept
    assert cfg.connectors["custom_search_sites"]["mono"] == "https://example.test/search"
    # from_file keeps desk optional too.
    cfg2 = StemmaConfig.from_file(root / "stemma.yaml")
    assert cfg2.desk["port"] == 9999
