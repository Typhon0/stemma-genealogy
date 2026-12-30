"""Human desk store: pure-stdlib SQLite (WAL) queue for human/agent handoff.

Lot 1 unified core.  ``state/desk.db`` holds desk *items* (searches,
outreach, decisions, human leads), their *messages*, *attachments* and an
append-only *events* sequence.  HITL pauses (``hitl_pauses.jsonl``) and
arbitrations (``arbitration.jsonl``) are NEVER duplicated here: read
bridges (:func:`get_board_snapshot`, :func:`get_inbox_view`) aggregate
them live from their own append-only logs.

Concurrency rules (critical):

- one short-lived connection per operation, never shared across threads;
- ``journal_mode=WAL``, ``busy_timeout=5000``, ``foreign_keys=ON``,
  ``isolation_level=None`` (autocommit);
- every write runs inside an explicit ``BEGIN IMMEDIATE`` ... ``COMMIT``
  (``ROLLBACK`` on exception), which also makes prefixed sequential IDs
  (``S001``, ``O002``, ``D003``, ``L004``) atomic;
- connections are always closed in ``finally``.

External text safety: human-submitted text is audited with
:func:`stemma.connectors._sanitize.inspect_text` ONLY (no regex
prompt-injection scanner).  Flags are stored in ``safety_flags_json`` and
the message is marked ``source="human_note"``; the text itself is never
discarded or blocked — it is stored as untrusted data.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import StemmaConfig
from .connectors._sanitize import inspect_text
from .search_links import build_query, list_sites
from .source_integrity import detect_mime_magic
from .state_io import now_iso, read_jsonl

SCHEMA_VERSION = 3
MAX_WHY = 320
MAX_OPTIONS = 8
MIN_OPTIONS = 2
DEFAULT_MAX_UPLOAD_MB = 25
DEFAULT_KEEP_FILES_DAYS = 30
MAX_PINS = 12
MAX_PIN_BYTES = 512 * 1024
MAX_PIN_LABEL = 60
FOLLOWUP_TAGS = ("same_officer", "same_witness", "more_tc", "sharper_scan")

_KINDS = ("search", "outreach", "decision", "lead")
_STATUSES = ("open", "answered", "parked", "closed")
_TASKS = ("search", "letter", "visit")
_VERDICTS = ("found", "not-found", "blocked", "skipped")
_PREFIXES = {"search": "S", "outreach": "O", "decision": "D", "lead": "L", "attachment": "A"}
_SNAPSHOT_FIELDS = ("status", "answer_json", "taken_by", "taken_at", "parked_reason", "parked_until")

_IMPORTED_KEYS_DDL = """
    CREATE TABLE IF NOT EXISTS imported_keys (
        key TEXT PRIMARY KEY,
        item_id TEXT,
        applied_at TEXT NOT NULL
    )
    """

_ARB_FOLLOWUPS_DDL = """
    CREATE TABLE IF NOT EXISTS arb_followups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]',
        text TEXT NOT NULL DEFAULT '',
        who TEXT NOT NULL DEFAULT 'human',
        flags_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL,
        acked_at TEXT
    )
    """

_ARB_PINS_DDL = """
    CREATE TABLE IF NOT EXISTS arb_pins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL DEFAULT '',
        label TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """

_SCHEMA_STATEMENTS = (
    _IMPORTED_KEYS_DDL,
    """
    CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('search','outreach','decision','lead')),
        status TEXT NOT NULL CHECK(status IN ('open','answered','parked','closed')),
        site TEXT,
        task TEXT,
        title TEXT NOT NULL,
        why TEXT NOT NULL DEFAULT '',
        more TEXT NOT NULL DEFAULT '',
        branch TEXT NOT NULL DEFAULT '',
        priority INTEGER NOT NULL DEFAULT 2 CHECK(priority IN (1,2,3)),
        who TEXT NOT NULL DEFAULT 'agent',
        human_because TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        answer_json TEXT,
        previous_state_json TEXT,
        taken_by TEXT,
        taken_at TEXT,
        parked_reason TEXT,
        parked_until TEXT,
        canonical_key TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK(role IN ('agent','human')),
        who TEXT NOT NULL,
        kind TEXT NOT NULL,
        body TEXT NOT NULL,
        source TEXT NOT NULL,
        safety_flags_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attachments (
        id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        stored_name TEXT NOT NULL UNIQUE,
        orig_name TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        mime TEXT NOT NULL,
        size INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        item_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_items_status_kind ON items(status, kind)",
    "CREATE INDEX IF NOT EXISTS idx_items_canonical_key ON items(canonical_key)",
    "CREATE INDEX IF NOT EXISTS idx_messages_item_id ON messages(item_id)",
    "CREATE INDEX IF NOT EXISTS idx_attachments_item_id ON attachments(item_id)",
    "CREATE INDEX IF NOT EXISTS idx_attachments_sha256 ON attachments(sha256)",
)


class DeskError(ValueError):
    """Raised for invalid desk operations, with an actionable message."""


# ---------------------------------------------------------------------------
# Connection & schema management
# ---------------------------------------------------------------------------


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _db_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "desk.db"


def _files_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "desk-files"


def _pins_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _files_dir(config, state_dir) / "pins"


def _desk_setting(config: Any, key: str, default: Any) -> Any:
    """Read one ``desk:`` setting, falling back to the zero-config default."""

    if config is None:
        return default
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    desk = cfg.desk if isinstance(cfg.desk, Mapping) else {}
    value = desk.get(key, default)
    return default if value is None else value


def _open(db_path: Path) -> sqlite3.Connection:
    """Open one short-lived connection with the WAL/pragma contract."""

    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _check_version(conn: sqlite3.Connection) -> int:
    version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise DeskError(f"desk.db schema version {version} is newer than this build supports ({SCHEMA_VERSION})")
    return version


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create or migrate the schema inside the caller's write transaction (idempotent).

    v0 -> v3 creates every table fresh.  v1 -> v3 and v2 -> v3 are strictly
    additive: the ``imported_keys`` idempotency table (v2) and the
    ``arb_followups`` / ``arb_pins`` tables (v3) are created when missing and
    ``user_version`` bumped, with zero data loss on existing rows.
    """

    version = _check_version(conn)
    if version == SCHEMA_VERSION:
        return
    if version == 0:
        for statement in _SCHEMA_STATEMENTS:
            conn.execute(statement)
    elif version == 1:
        conn.execute(_IMPORTED_KEYS_DDL)
    if version < 3:
        conn.execute(_ARB_FOLLOWUPS_DDL)
        conn.execute(_ARB_PINS_DDL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")


@contextlib.contextmanager
def _reading(config: Any = None, state_dir: str | Path | None = None) -> Iterator[sqlite3.Connection | None]:
    """Short-lived read connection; yields None when no schema exists yet."""

    db_path = _db_path(config, state_dir)
    if not db_path.is_file():
        yield None
        return
    conn = _open(db_path)
    try:
        version = _check_version(conn)
        yield conn if version > 0 else None
    finally:
        conn.close()


@contextlib.contextmanager
def _writing(config: Any = None, state_dir: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Short-lived write connection wrapped in BEGIN IMMEDIATE ... COMMIT."""

    db_path = _db_path(config, state_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _open(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            _ensure_schema(conn)
            yield conn
        except BaseException:
            conn.execute("ROLLBACK;")
            raise
        else:
            conn.execute("COMMIT;")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _row_to_item(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["payload_json"] = _parse_json(item.get("payload_json"), {})
    item["answer_json"] = _parse_json(item.get("answer_json"), None)
    item["previous_state_json"] = _parse_json(item.get("previous_state_json"), None)
    return item


def _row_to_message(row: Mapping[str, Any]) -> dict[str, Any]:
    message = dict(row)
    message["safety_flags_json"] = _parse_json(message.get("safety_flags_json"), [])
    return message


def _require_item(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM items WHERE id = ?", (str(item_id),)).fetchone()
    if row is None:
        raise DeskError(f"Unknown desk item: {item_id}")
    return row


def _next_id(conn: sqlite3.Connection, kind: str) -> str:
    """Prefixed sequential ID, computed atomically inside BEGIN IMMEDIATE."""

    prefix = _PREFIXES[kind]
    if kind == "attachment":
        row = conn.execute("SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) FROM attachments").fetchone()
    else:
        row = conn.execute(
            "SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) FROM items WHERE kind = ?", (kind,)
        ).fetchone()
    return f"{prefix}{int(row[0] or 0) + 1:03d}"


def _log_event(conn: sqlite3.Connection, event_type: str, item_id: str | None) -> None:
    conn.execute(
        "INSERT INTO events (event_type, item_id, created_at) VALUES (?, ?, ?)",
        (event_type, item_id, now_iso()),
    )


def _add_message(
    conn: sqlite3.Connection,
    item_id: str,
    *,
    role: str,
    who: str,
    kind: str,
    body: str,
    source: str,
    flags: Sequence[str] = (),
) -> None:
    conn.execute(
        "INSERT INTO messages (item_id, role, who, kind, body, source, safety_flags_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, role, who, kind, body, source, json.dumps(list(flags)), now_iso()),
    )


def _add_human_message(conn: sqlite3.Connection, item_id: str, *, who: str, kind: str, text: str) -> list[str]:
    """Store human text as untrusted data: inspect_text flags, never blocked."""

    flags = inspect_text(text)["flags"]
    _add_message(conn, item_id, role="human", who=who, kind=kind, body=text, source="human_note", flags=flags)
    return flags


def _snapshot(row: Mapping[str, Any]) -> str:
    return json.dumps({field: row[field] for field in _SNAPSHOT_FIELDS}, ensure_ascii=False, sort_keys=True)


def _enrich(conn: sqlite3.Connection, row: Mapping[str, Any]) -> dict[str, Any]:
    item = _row_to_item(row)
    item["messages"] = [
        _row_to_message(message)
        for message in conn.execute("SELECT * FROM messages WHERE item_id = ? ORDER BY id", (item["id"],)).fetchall()
    ]
    item["attachments"] = [
        dict(attachment)
        for attachment in conn.execute(
            "SELECT * FROM attachments WHERE item_id = ? ORDER BY created_at, id", (item["id"],)
        ).fetchall()
    ]
    return item


def _validate_priority(priority: Any) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int) or priority not in (1, 2, 3):
        raise DeskError(f"priority must be 1, 2 or 3, got {priority!r}")
    return priority


def _validate_why(why: Any) -> str:
    text = str(why or "").strip()
    if len(text) > MAX_WHY:
        raise DeskError(f"why must be at most {MAX_WHY} characters, got {len(text)}")
    return text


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


# ---------------------------------------------------------------------------
# Enqueue operations
# ---------------------------------------------------------------------------


def enqueue_search(
    *,
    site: str,
    task: str = "search",
    surname: str = "",
    given: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    place: str = "",
    words: str = "",
    url: str = "",
    title: str = "",
    why: str = "",
    more: str = "",
    branch: str = "",
    priority: int = 2,
    human_because: str = "",
    again: bool = False,
    who: str = "agent",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Enqueue a human search (``S###``) or outreach letter/visit (``O###``).

    The query is built with :func:`stemma.search_links.build_query` (honest
    ``in_link``/``left_out``).  A deterministic ``canonical_key`` over
    ``(site, task, url, query_text, facts)`` deduplicates strictly within
    ``desk.db`` unless ``again=True``.  ``human_because`` is required when
    the host policy is ``allow``, when ``site == "other"``, or when a custom
    host classifies ``allow``/``unknown`` — escalating to a human needs a
    stated reason exactly when the agent could have done it itself.
    """

    site_key = str(site or "").strip()
    if not site_key:
        raise DeskError("site is required")
    task_value = str(task or "search").strip()
    if task_value not in _TASKS:
        raise DeskError(f"task must be one of {_TASKS}, got {task!r}")
    kind = "search" if task_value == "search" else "outreach"
    why_text = _validate_why(why)
    priority_value = _validate_priority(priority)
    facts = {
        "surname": str(surname or "").strip(),
        "given": str(given or "").strip(),
        "year_from": year_from,
        "year_to": year_to,
        "place": str(place or "").strip(),
        "words": str(words or "").strip(),
    }
    if url:
        facts["url"] = str(url).strip()
    facts = {key: value for key, value in facts.items() if value not in (None, "")}
    try:
        query = build_query(site_key, facts, config=config)
    except ValueError as exc:
        raise DeskError(f"Invalid search query: {exc}") from exc
    if not query["query_text"] and not facts.get("url"):
        raise DeskError("Provide at least one search field (surname, given, years, place or words)")
    policy_status = str(query["policy_status"])
    is_custom = any(
        entry["site"] == site_key and entry["source_origin"] == "custom" for entry in list_sites(config=config)
    )
    needs_because = policy_status == "allow" or site_key == "other" or (is_custom and policy_status == "unknown")
    if needs_because and not str(human_because or "").strip():
        raise DeskError(
            "human_because is required: "
            f"site {site_key!r} has policy_status {policy_status!r}, so escalating to a human needs a stated reason"
        )
    canonical_payload = json.dumps(
        {
            "site": site_key,
            "task": task_value,
            "url": query["url"],
            "query_text": query["query_text"],
            "facts": {key: str(value) for key, value in sorted(facts.items())},
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    canonical_key = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    title_text = str(title or "").strip() or query["query_text"] or f"{query['name']} ({site_key})"
    payload = {"query": query, "facts": facts, "task": task_value}
    with _writing(config, state_dir) as conn:
        if not again:
            existing = conn.execute("SELECT * FROM items WHERE canonical_key = ?", (canonical_key,)).fetchone()
            if existing is not None:
                item = _enrich(conn, existing)
                item["deduplicated"] = True
                return item
        item_id = _next_id(conn, kind)
        now = now_iso()
        conn.execute(
            "INSERT INTO items (id, kind, status, site, task, title, why, more, branch, priority, who,"
            " human_because, payload_json, canonical_key, created_at, updated_at)"
            " VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_id,
                kind,
                site_key,
                task_value,
                title_text,
                why_text,
                str(more or "").strip(),
                str(branch or "").strip(),
                priority_value,
                str(who or "agent").strip() or "agent",
                str(human_because or "").strip(),
                json.dumps(payload, ensure_ascii=False),
                canonical_key,
                now,
                now,
            ),
        )
        _log_event(conn, "enqueue", item_id)
        row = _require_item(conn, item_id)
        return _enrich(conn, row)


def _normalize_options(options: Any) -> list[dict[str, str]]:
    if isinstance(options, (str, bytes)) or not isinstance(options, Sequence):
        raise DeskError("options must be a sequence of 2..8 labels or {label, detail} mappings")
    normalized: list[dict[str, str]] = []
    for option in options:
        if isinstance(option, str):
            label, detail = option.strip(), ""
        elif isinstance(option, Mapping):
            label = str(option.get("label", "") or "").strip()
            detail = str(option.get("detail", "") or "").strip()
        else:
            raise DeskError(f"each option must be a label string or a mapping, got {type(option).__name__}")
        if not label:
            raise DeskError("each option needs a non-empty label")
        normalized.append({"label": label, "detail": detail})
    if not MIN_OPTIONS <= len(normalized) <= MAX_OPTIONS:
        raise DeskError(f"a decision needs {MIN_OPTIONS}..{MAX_OPTIONS} options, got {len(normalized)}")
    labels = [option["label"] for option in normalized]
    if len(set(labels)) != len(labels):
        raise DeskError("option labels must be distinct")
    return normalized


def enqueue_decision(
    *,
    title: str,
    options: Sequence[Any],
    allow_other: bool = True,
    why: str = "",
    more: str = "",
    branch: str = "",
    priority: int = 2,
    who: str = "agent",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Enqueue a human decision (``D###``) with 2..8 labelled options."""

    title_text = str(title or "").strip()
    if not title_text:
        raise DeskError("title is required for a decision")
    normalized = _normalize_options(options)
    why_text = _validate_why(why)
    priority_value = _validate_priority(priority)
    payload = {"options": normalized, "allow_other": bool(allow_other)}
    with _writing(config, state_dir) as conn:
        item_id = _next_id(conn, "decision")
        now = now_iso()
        conn.execute(
            "INSERT INTO items (id, kind, status, title, why, more, branch, priority, who, payload_json,"
            " created_at, updated_at) VALUES (?, 'decision', 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_id,
                title_text,
                why_text,
                str(more or "").strip(),
                str(branch or "").strip(),
                priority_value,
                str(who or "agent").strip() or "agent",
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
            ),
        )
        _log_event(conn, "enqueue", item_id)
        return _enrich(conn, _require_item(conn, item_id))


def add_lead(
    text: str,
    *,
    who: str = "human",
    title: str = "",
    branch: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a human lead note (``L###``), answered immediately so it shows in the inbox.

    Human-only: this function is never exposed through the MCP server.
    The text is audited with ``inspect_text`` and stored untrusted.
    """

    if not isinstance(text, str) or not text.strip():
        raise DeskError("lead text must be a non-empty string")
    title_text = str(title or "").strip() or text.strip()[:80]
    with _writing(config, state_dir) as conn:
        item_id = _next_id(conn, "lead")
        now = now_iso()
        conn.execute(
            "INSERT INTO items (id, kind, status, title, branch, who, created_at, updated_at)"
            " VALUES (?, 'lead', 'answered', ?, ?, ?, ?, ?)",
            (item_id, title_text, str(branch or "").strip(), str(who or "human").strip() or "human", now, now),
        )
        _add_human_message(conn, item_id, who=str(who or "human").strip() or "human", kind="lead", text=text)
        _log_event(conn, "lead", item_id)
        return _enrich(conn, _require_item(conn, item_id))


# ---------------------------------------------------------------------------
# Human verdict operations (CLI/human only — never exposed via MCP)
# ---------------------------------------------------------------------------


def answer_search(
    item_id: str,
    verdict: str,
    *,
    note: str = "",
    control: str = "",
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a human verdict on a search/outreach item; saves undo state.

    ``verdict`` ∈ ``found``/``not-found``/``blocked``/``skipped``.  A
    non-letter ``not-found`` requires a non-empty ``control`` (positive
    control proving the search was actually capable of finding something).
    """

    verdict_value = str(verdict or "").strip()
    if verdict_value not in _VERDICTS:
        raise DeskError(f"verdict must be one of {_VERDICTS}, got {verdict!r}")
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["kind"] not in ("search", "outreach"):
            raise DeskError(f"answer_search applies to search/outreach items, not {row['kind']!r}")
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        if verdict_value == "not-found" and row["task"] != "letter" and not str(control or "").strip():
            raise DeskError("A positive control is required for a non-letter 'not-found' verdict")
        previous = _snapshot(row)
        now = now_iso()
        answer = {
            "verdict": verdict_value,
            "note": str(note or "").strip(),
            "control": str(control or "").strip(),
            "who": str(who or "human").strip() or "human",
            "answered_at": now,
        }
        conn.execute(
            "UPDATE items SET status = 'answered', answer_json = ?, previous_state_json = ?, updated_at = ?"
            " WHERE id = ?",
            (json.dumps(answer, ensure_ascii=False), previous, now, row["id"]),
        )
        if answer["note"] or answer["control"]:
            _add_human_message(
                conn, row["id"], who=answer["who"], kind="answer", text=answer["note"] or answer["control"]
            )
        _log_event(conn, "answer", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def choose_decision(
    item_id: str,
    choice: str,
    *,
    note: str = "",
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a human choice on a decision item; saves undo state."""

    choice_value = str(choice or "").strip()
    if not choice_value:
        raise DeskError("choice is required")
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["kind"] != "decision":
            raise DeskError(f"choose_decision applies to decision items, not {row['kind']!r}")
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        payload = _parse_json(row["payload_json"], {})
        options = payload.get("options") if isinstance(payload, Mapping) else None
        labels = [str(option.get("label", "")) for option in options or [] if isinstance(option, Mapping)]
        allow_other = bool(payload.get("allow_other", True)) if isinstance(payload, Mapping) else True
        if choice_value not in labels:
            if choice_value != "other" or not allow_other:
                expected = f"expected one of {labels}" + (" or 'other'" if allow_other else "")
                raise DeskError(f"Unknown choice {choice_value!r}; {expected}")
        previous = _snapshot(row)
        now = now_iso()
        answer = {
            "choice": choice_value,
            "note": str(note or "").strip(),
            "who": str(who or "human").strip() or "human",
            "answered_at": now,
        }
        conn.execute(
            "UPDATE items SET status = 'answered', answer_json = ?, previous_state_json = ?, updated_at = ?"
            " WHERE id = ?",
            (json.dumps(answer, ensure_ascii=False), previous, now, row["id"]),
        )
        if answer["note"]:
            _add_human_message(conn, row["id"], who=answer["who"], kind="choose", text=answer["note"])
        _log_event(conn, "choose", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def mark_sent(
    item_id: str,
    *,
    note: str = "",
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Mark an outreach letter as sent; saves undo state."""

    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["kind"] != "outreach" or row["task"] != "letter":
            raise DeskError("mark_sent applies to outreach letters only")
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        previous = _snapshot(row)
        now = now_iso()
        answer = {
            "sent": True,
            "note": str(note or "").strip(),
            "who": str(who or "human").strip() or "human",
            "sent_at": now,
        }
        conn.execute(
            "UPDATE items SET status = 'answered', answer_json = ?, previous_state_json = ?, updated_at = ?"
            " WHERE id = ?",
            (json.dumps(answer, ensure_ascii=False), previous, now, row["id"]),
        )
        if answer["note"]:
            _add_human_message(conn, row["id"], who=answer["who"], kind="sent", text=answer["note"])
        _log_event(conn, "sent", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def park_item(
    item_id: str,
    *,
    reason: str = "",
    until: str | None = None,
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Park an item; saves undo state."""

    until_text = str(until or "").strip()
    if until_text and _parse_iso(until_text) is None:
        raise DeskError(f"parked_until must be an ISO timestamp, got {until!r}")
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        previous = _snapshot(row)
        now = now_iso()
        conn.execute(
            "UPDATE items SET status = 'parked', parked_reason = ?, parked_until = ?,"
            " previous_state_json = ?, updated_at = ? WHERE id = ?",
            (str(reason or "").strip(), until_text or None, previous, now, row["id"]),
        )
        _log_event(conn, "park", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def unpark_item(
    item_id: str,
    *,
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return a parked item to the open queue."""

    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["status"] != "parked":
            raise DeskError(f"Item {item_id} is not parked (status={row['status']!r})")
        conn.execute(
            "UPDATE items SET status = 'open', parked_reason = NULL, parked_until = NULL, updated_at = ?"
            " WHERE id = ?",
            (now_iso(), row["id"]),
        )
        _log_event(conn, "unpark", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def undo_item(
    item_id: str,
    *,
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Undo the last answer/choose/sent/park — strictly within ``desk.db``.

    Refuses when the item is taken, closed, or has no saved previous state.
    Never touches ``hitl_pauses.jsonl`` or ``arbitration.jsonl``.
    """

    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["taken_by"]:
            raise DeskError(f"Cannot undo {item_id}: item is taken by {row['taken_by']!r}")
        if row["status"] == "closed":
            raise DeskError(f"Cannot undo {item_id}: item is closed")
        if row["previous_state_json"] is None:
            raise DeskError(f"Cannot undo {item_id}: no previous state saved (nothing to undo)")
        try:
            snapshot = json.loads(row["previous_state_json"])
        except ValueError as exc:
            raise DeskError(f"Cannot undo {item_id}: saved previous state is corrupt") from exc
        if not isinstance(snapshot, Mapping):
            raise DeskError(f"Cannot undo {item_id}: saved previous state is corrupt")
        conn.execute(
            "UPDATE items SET status = ?, answer_json = ?, taken_by = ?, taken_at = ?, parked_reason = ?,"
            " parked_until = ?, previous_state_json = NULL, updated_at = ? WHERE id = ?",
            (
                snapshot.get("status", "open"),
                snapshot.get("answer_json"),
                snapshot.get("taken_by"),
                snapshot.get("taken_at"),
                snapshot.get("parked_reason"),
                snapshot.get("parked_until"),
                now_iso(),
                row["id"],
            ),
        )
        _log_event(conn, "undo", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def take_item(
    item_id: str,
    who: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Claim an item for a human; clears any saved undo state."""

    who_text = str(who or "").strip()
    if not who_text:
        raise DeskError("who is required to take an item")
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        now = now_iso()
        conn.execute(
            "UPDATE items SET taken_by = ?, taken_at = ?, previous_state_json = NULL, updated_at = ? WHERE id = ?",
            (who_text, now, now, row["id"]),
        )
        _log_event(conn, "take", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def reply_item(
    item_id: str,
    text: str,
    who: str,
    *,
    role: str = "agent",
    ask_again: bool = False,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a reply message; ``ask_again=True`` reopens the item.

    Human replies (``role="human"``) are audited with ``inspect_text`` and
    stored as ``source="human_note"`` untrusted data; agent replies are
    stored as ``source="agent_note"``.
    """

    if not isinstance(text, str) or not text.strip():
        raise DeskError("reply text must be a non-empty string")
    role_value = str(role or "agent").strip()
    if role_value not in ("agent", "human"):
        raise DeskError("role must be 'agent' or 'human'")
    who_text = str(who or "").strip() or role_value
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is closed")
        if role_value == "human":
            _add_human_message(conn, row["id"], who=who_text, kind="reply", text=text)
        else:
            _add_message(conn, row["id"], role="agent", who=who_text, kind="reply", body=text, source="agent_note")
        if ask_again:
            conn.execute(
                "UPDATE items SET status = 'open', taken_by = NULL, taken_at = NULL, parked_reason = NULL,"
                " parked_until = NULL, updated_at = ? WHERE id = ?",
                (now_iso(), row["id"]),
            )
        _log_event(conn, "reply", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


def close_item(
    item_id: str,
    note: str,
    who: str,
    *,
    role: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Close an item with a mandatory note; clears any saved undo state.

    ``role="human"`` audits the note with ``inspect_text`` and stores it as
    ``source="human_note"`` (untrusted data, never blocked); ``role="agent"``
    stores it as ``source="agent_note"`` without inspection.
    """

    if not isinstance(note, str) or not note.strip():
        raise DeskError("a non-empty closing note is required")
    role_value = str(role or "human").strip()
    if role_value not in ("agent", "human"):
        raise DeskError(f"role must be 'agent' or 'human', got {role!r}")
    who_text = str(who or "").strip() or role_value
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        if row["status"] == "closed":
            raise DeskError(f"Item {item_id} is already closed")
        conn.execute(
            "UPDATE items SET status = 'closed', previous_state_json = NULL, updated_at = ? WHERE id = ?",
            (now_iso(), row["id"]),
        )
        if role_value == "human":
            _add_human_message(conn, row["id"], who=who_text, kind="close", text=note)
        else:
            _add_message(conn, row["id"], role="agent", who=who_text, kind="close", body=note, source="agent_note")
        _log_event(conn, "close", row["id"])
        return _enrich(conn, _require_item(conn, row["id"]))


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def _read_upload(path: str | Path, max_bytes: int) -> bytes:
    """Read an upload file refusing every symlink component plus O_NOFOLLOW."""

    raw = Path(path).expanduser()
    current = raw if raw.is_absolute() else Path.cwd() / raw
    walk = current
    while True:
        if walk.is_symlink():
            raise DeskError(f"Refusing a symlinked upload path component: {walk}")
        parent = walk.parent
        if parent == walk:
            break
        walk = parent
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(current, flags)
    except OSError as exc:
        raise DeskError(f"Cannot read upload file {current}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise DeskError(f"Upload is not a regular file: {current}")
        if info.st_size > max_bytes:
            raise DeskError(f"Upload exceeds the {max_bytes} byte limit: {current}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise DeskError(f"Upload exceeds the {max_bytes} byte limit: {current}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _upload_bytes(raw: Any, max_bytes: int) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if len(data) > max_bytes:
            raise DeskError(f"Upload exceeds the {max_bytes} byte limit ({len(data)} bytes)")
        return data
    if isinstance(raw, (str, Path)):
        return _read_upload(raw, max_bytes)
    raise DeskError("attachment data must be bytes or a file path")


def _sniff_mime(data: bytes) -> str:
    """Magic-byte MIME; unrecognized binary is refused, UTF-8 text is allowed."""

    mime = detect_mime_magic(data)
    if mime != "application/octet-stream":
        return mime
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeskError("Unrecognized binary file type: magic bytes match nothing known") from exc
    return "text/plain"


def add_attachment(
    item_id: str,
    orig_name: str,
    raw_bytes_or_path: Any,
    *,
    max_bytes: int | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Attach a file to an item: magic-byte MIME, SHA-256, dedupe, no symlinks.

    Size is capped by ``max_bytes`` or ``desk.max_upload_mb`` (25 MiB
    default).  Deduplicates by ``(item_id, sha256)``.  Files are stored
    under ``state/desk-files/`` with a sanitized, ID-prefixed name.
    """

    if max_bytes is None:
        max_bytes = int(_desk_setting(config, "max_upload_mb", DEFAULT_MAX_UPLOAD_MB)) * 1024 * 1024
    if max_bytes <= 0:
        raise DeskError(f"max_bytes must be positive, got {max_bytes}")
    data = _upload_bytes(raw_bytes_or_path, max_bytes)
    if not data:
        raise DeskError("empty attachments are refused")
    mime = _sniff_mime(data)
    digest = hashlib.sha256(data).hexdigest()
    origin_name = Path(str(orig_name or "file")).name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", origin_name).strip(".-")[:80] or "file"
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        existing = conn.execute(
            "SELECT * FROM attachments WHERE item_id = ? AND sha256 = ?", (row["id"], digest)
        ).fetchone()
        if existing is not None:
            attachment = dict(existing)
            attachment["deduplicated"] = True
            return attachment
        attachment_id = _next_id(conn, "attachment")
        stored_name = f"{attachment_id}-{safe_name}"
        files_dir = _files_dir(config, state_dir)
        if files_dir.is_symlink():
            raise DeskError(f"Refusing a symlinked attachments directory: {files_dir}")
        files_dir.mkdir(parents=True, exist_ok=True)
        destination = files_dir / stored_name
        temporary = files_dir / f".{stored_name}.part"
        created = False
        try:
            # O_EXCL|O_NOFOLLOW: the temporary file can never follow a symlink
            # or clobber a pre-existing path, on write too.
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            created = True
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            created = False
        finally:
            if created and os.path.lexists(temporary):
                temporary.unlink()
        conn.execute(
            "INSERT INTO attachments (id, item_id, stored_name, orig_name, sha256, mime, size, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (attachment_id, row["id"], stored_name, str(orig_name or "file"), digest, mime, len(data), now_iso()),
        )
        _log_event(conn, "attachment_add", row["id"])
        created = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        return dict(created)


def register_streamed_attachment(
    item_id: str,
    orig_name: str,
    temp_path: str | Path,
    *,
    sha256_hex: str,
    size: int,
    max_bytes: int | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Register an attachment from an already-streamed temp file.

    The HTTP layer streams the request body to *temp_path* (inside
    ``desk-files/``) while computing SHA-256 incrementally, then calls this
    helper.  MIME is sniffed from the first 4096 bytes only — the full file
    is never loaded into RAM.  On success the temp file is atomically moved
    to its final ``<id>-<name>`` name and the DB row is inserted inside one
    ``BEGIN IMMEDIATE`` transaction; on failure the temp file is left in
    place for the caller to remove.  Dedupe by ``(item_id, sha256)`` matches
    :func:`add_attachment`.
    """

    if max_bytes is None:
        max_bytes = int(_desk_setting(config, "max_upload_mb", DEFAULT_MAX_UPLOAD_MB)) * 1024 * 1024
    if max_bytes <= 0:
        raise DeskError(f"max_bytes must be positive, got {max_bytes}")
    if size <= 0:
        raise DeskError("empty attachments are refused")
    if size > max_bytes:
        raise DeskError(f"Upload exceeds the {max_bytes} byte limit ({size} bytes)")
    temp = Path(temp_path)
    if not temp.is_file() or temp.is_symlink():
        raise DeskError(f"Streamed temp file is missing or a symlink: {temp}")
    # Magic-byte MIME from the header slice only (never the full file).
    with temp.open("rb") as handle:
        head = handle.read(4096)
    mime = detect_mime_magic(head)
    if mime == "application/octet-stream":
        if size <= 65536:
            try:
                temp.read_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DeskError("Unrecognized binary file type: magic bytes match nothing known") from exc
            mime = "text/plain"
        else:
            raise DeskError("Unrecognized binary file type: magic bytes match nothing known")
    digest = str(sha256_hex or "").strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise DeskError("sha256_hex must be a lowercase 64-char hex digest")
    origin_name = Path(str(orig_name or "file")).name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", origin_name).strip(".-")[:80] or "file"
    with _writing(config, state_dir) as conn:
        row = _require_item(conn, item_id)
        existing = conn.execute(
            "SELECT * FROM attachments WHERE item_id = ? AND sha256 = ?", (row["id"], digest)
        ).fetchone()
        if existing is not None:
            attachment = dict(existing)
            attachment["deduplicated"] = True
            return attachment
        attachment_id = _next_id(conn, "attachment")
        stored_name = f"{attachment_id}-{safe_name}"
        files_dir = _files_dir(config, state_dir)
        if files_dir.is_symlink():
            raise DeskError(f"Refusing a symlinked attachments directory: {files_dir}")
        files_dir.mkdir(parents=True, exist_ok=True)
        destination = files_dir / stored_name
        os.replace(temp, destination)
        conn.execute(
            "INSERT INTO attachments (id, item_id, stored_name, orig_name, sha256, mime, size, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (attachment_id, row["id"], stored_name, str(orig_name or "file"), digest, mime, size, now_iso()),
        )
        _log_event(conn, "attachment_add", row["id"])
        created = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        return dict(created)


def list_attachments(
    item_id: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List an item's attachments (metadata only)."""

    with _reading(config, state_dir) as conn:
        if conn is None:
            raise DeskError(f"Unknown desk item: {item_id}")
        _require_item(conn, item_id)
        rows = conn.execute(
            "SELECT * FROM attachments WHERE item_id = ? ORDER BY created_at, id", (str(item_id),)
        ).fetchall()
        return [dict(row) for row in rows]


def delete_attachment(
    attachment_id: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Delete one attachment row and its stored file."""

    with _writing(config, state_dir) as conn:
        row = conn.execute("SELECT * FROM attachments WHERE id = ?", (str(attachment_id),)).fetchone()
        if row is None:
            raise DeskError(f"Unknown attachment: {attachment_id}")
        conn.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
        _log_event(conn, "attachment_delete", row["item_id"])
        stored = _files_dir(config, state_dir) / str(row["stored_name"])
        deleted_file = False
        if stored.is_file() and not stored.is_symlink():
            stored.unlink()
            deleted_file = True
        return {
            "deleted": row["id"],
            "item_id": row["item_id"],
            "stored_name": row["stored_name"],
            "file_deleted": deleted_file,
        }


def clean_attachments(
    *,
    older_than_days: int | None = None,
    dry_run: bool = True,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Manually clean attachment files — NEVER runs any git command.

    Only deletes files belonging to CLOSED items older than
    ``older_than_days`` (default ``desk.keep_files_days`` = 30), plus
    orphan files in ``desk-files/`` not referenced in the DB and older than
    the cutoff.  ``dry_run=True`` (the default) reports without deleting.
    """

    if older_than_days is not None:
        days = older_than_days
    else:
        days = int(_desk_setting(config, "keep_files_days", DEFAULT_KEEP_FILES_DAYS))
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise DeskError(f"older_than_days must be a non-negative integer, got {days!r}")
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    sd = _state_dir(config, state_dir)
    files_dir = sd / "desk-files"

    def _collect(conn: sqlite3.Connection | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
        candidates: list[dict[str, Any]] = []
        referenced: set[str] = set()
        if conn is not None:
            rows = conn.execute(
                "SELECT a.id, a.stored_name, a.item_id, a.created_at, i.status, i.updated_at"
                " FROM attachments a JOIN items i ON i.id = a.item_id"
            ).fetchall()
            for row in rows:
                referenced.add(str(row["stored_name"]))
                if row["status"] != "closed":
                    continue
                closed_at = _parse_iso(row["updated_at"])
                if closed_at is not None and closed_at < cutoff:
                    candidates.append(
                        {
                            "id": row["id"],
                            "item_id": row["item_id"],
                            "stored_name": row["stored_name"],
                            "closed_at": row["updated_at"],
                        }
                    )
        orphans: list[dict[str, Any]] = []
        if files_dir.is_dir() and not files_dir.is_symlink():
            for entry in sorted(files_dir.iterdir()):
                if not entry.is_file() or entry.is_symlink() or entry.name in referenced:
                    continue
                modified = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                if modified < cutoff:
                    orphans.append({"stored_name": entry.name, "modified_at": modified.isoformat()})
        return candidates, orphans, referenced

    if dry_run:
        with _reading(config, state_dir) as conn:
            candidates, orphans, _ = _collect(conn)
        return {
            "dry_run": True,
            "older_than_days": days,
            "cutoff": cutoff.isoformat(),
            "candidates": candidates,
            "orphans": orphans,
            "deleted": [],
        }
    with _writing(config, state_dir) as conn:
        candidates, orphans, _ = _collect(conn)
        deleted: list[str] = []
        for candidate in candidates:
            conn.execute("DELETE FROM attachments WHERE id = ?", (candidate["id"],))
            stored = files_dir / str(candidate["stored_name"])
            if stored.is_file() and not stored.is_symlink():
                stored.unlink()
            deleted.append(str(candidate["stored_name"]))
        for orphan in orphans:
            stored = files_dir / str(orphan["stored_name"])
            if stored.is_file() and not stored.is_symlink():
                stored.unlink()
                deleted.append(str(orphan["stored_name"]))
        if deleted:
            _log_event(conn, "clean", None)
        return {
            "dry_run": False,
            "older_than_days": days,
            "cutoff": cutoff.isoformat(),
            "candidates": candidates,
            "orphans": orphans,
            "deleted": deleted,
        }


# ---------------------------------------------------------------------------
# Offline-import idempotency keys (schema v2)
# ---------------------------------------------------------------------------


def has_imported_key(
    key: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> bool:
    """True when this offline-import idempotency key was already applied.

    A v1 database (not yet migrated by any write) cannot hold imported keys,
    so a missing table reads as ``False`` rather than raising.
    """

    key_text = str(key or "").strip()
    if not key_text:
        return False
    with _reading(config, state_dir) as conn:
        if conn is None:
            return False
        try:
            row = conn.execute("SELECT 1 FROM imported_keys WHERE key = ?", (key_text,)).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None


def record_imported_key(
    key: str,
    item_id: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> bool:
    """Record an offline-import key inside ``BEGIN IMMEDIATE``.

    Returns ``True`` when the key was newly recorded, ``False`` when it was
    already present (duplicate import — the caller must not re-apply).
    """

    key_text = str(key or "").strip()
    if not key_text:
        raise DeskError("imported key must be a non-empty string")
    with _writing(config, state_dir) as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO imported_keys (key, item_id, applied_at) VALUES (?, ?, ?)",
            (key_text, str(item_id or "").strip() or None, now_iso()),
        )
        return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# Arbitration followups (schema v3): human asks the agent for more examples
# ---------------------------------------------------------------------------


def _row_to_followup(row: Mapping[str, Any]) -> dict[str, Any]:
    followup = dict(row)
    followup["tags"] = _parse_json(followup.pop("tags_json", None), [])
    followup["flags"] = _parse_json(followup.pop("flags_json", None), [])
    return followup


def add_arb_followup(
    entry_id: str,
    *,
    tags: Sequence[str] = (),
    text: str = "",
    who: str = "human",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a human request for more examples on an arbitration entry.

    Requires a non-empty ``entry_id`` and at least one valid tag (deduped,
    order preserved) OR a non-empty ``text``.  The text is audited with
    ``inspect_text`` (flags stored, never blocked).  The row insert and its
    ``events`` record share one ``BEGIN IMMEDIATE`` transaction so SSE
    clients wake up atomically.
    """

    entry_text = str(entry_id or "").strip()
    if not entry_text:
        raise DeskError("entry_id is required")
    seen: set[str] = set()
    valid_tags: list[str] = []
    for tag in tags or ():
        tag_text = str(tag).strip()
        if tag_text not in FOLLOWUP_TAGS:
            raise DeskError(f"unknown followup tag {tag!r}; expected one of {FOLLOWUP_TAGS}")
        if tag_text not in seen:
            seen.add(tag_text)
            valid_tags.append(tag_text)
    note_text = str(text or "").strip()
    if not valid_tags and not note_text:
        raise DeskError("at least one valid tag or a non-empty text is required")
    flags = inspect_text(note_text)["flags"] if note_text else []
    who_text = str(who or "human").strip() or "human"
    with _writing(config, state_dir) as conn:
        cursor = conn.execute(
            "INSERT INTO arb_followups (entry_id, tags_json, text, who, flags_json, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'open', ?)",
            (entry_text, json.dumps(valid_tags), note_text, who_text, json.dumps(list(flags)), now_iso()),
        )
        followup_id = int(cursor.lastrowid)
        _log_event(conn, "arb_followup_add", entry_text)
        row = conn.execute("SELECT * FROM arb_followups WHERE id = ?", (followup_id,)).fetchone()
        return _row_to_followup(row)


def list_arb_followups(
    *,
    status: str | None = "open",
    entry_id: str | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List arbitration followups, optionally filtered by status/entry."""

    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(str(status))
    if entry_id:
        clauses.append("entry_id = ?")
        params.append(str(entry_id))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with _reading(config, state_dir) as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute(f"SELECT * FROM arb_followups{where} ORDER BY id", params).fetchall()
        except sqlite3.OperationalError:
            return []  # pre-v3 database, never migrated by a write yet
        return [_row_to_followup(row) for row in rows]


def ack_arb_followup(
    followup_id: int,
    *,
    who: str = "agent",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Mark a followup as acked (agent saw it); records an event for SSE."""

    with _writing(config, state_dir) as conn:
        row = conn.execute("SELECT * FROM arb_followups WHERE id = ?", (int(followup_id),)).fetchone()
        if row is None:
            raise DeskError(f"Unknown arb followup: {followup_id}")
        conn.execute(
            "UPDATE arb_followups SET status = 'acked', acked_at = ? WHERE id = ?",
            (now_iso(), row["id"]),
        )
        _log_event(conn, "arb_followup_ack", str(row["entry_id"]))
        updated = conn.execute("SELECT * FROM arb_followups WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_followup(updated)


# ---------------------------------------------------------------------------
# Global server-side pins (schema v3): PNG snippets shared across devices
# ---------------------------------------------------------------------------

_PIN_FILENAME_RE = re.compile(r"[0-9a-f]{32}\.png")


def _row_to_pin(row: Mapping[str, Any]) -> dict[str, Any]:
    """Pin metadata for API responses — NEVER includes the host filename."""

    return {
        "id": int(row["id"]),
        "entry_id": str(row["entry_id"] or ""),
        "label": str(row["label"] or ""),
        "sha256": str(row["sha256"]),
        "size_bytes": int(row["size_bytes"]),
        "created_at": str(row["created_at"]),
    }


def add_pin_bytes(
    data: bytes,
    *,
    entry_id: str = "",
    label: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Store one PNG pin atomically: file under ``desk-files/pins/`` + DB row.

    The PNG magic bytes are verified, the size is capped at
    ``MAX_PIN_BYTES`` and the pin count at ``MAX_PINS`` (checked inside
    ``BEGIN IMMEDIATE``).  The file is written with
    ``O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW`` (0o600) under a random uuid4
    name; if the DB insert fails the file is removed again.  The returned
    metadata never contains absolute host paths.
    """

    if not data:
        raise DeskError("empty pins are refused")
    if len(data) > MAX_PIN_BYTES:
        raise DeskError(f"Pin exceeds the {MAX_PIN_BYTES} byte limit ({len(data)} bytes)")
    if detect_mime_magic(data) != "image/png":
        raise DeskError("Pins must be PNG images (magic bytes check failed)")
    digest = hashlib.sha256(data).hexdigest()
    entry_text = str(entry_id or "").strip()
    label_text = str(label or "").strip()[:MAX_PIN_LABEL]
    pins_dir = _pins_dir(config, state_dir)
    if pins_dir.is_symlink():
        raise DeskError(f"Refusing a symlinked pins directory: {pins_dir}")
    pins_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(pins_dir, 0o700)
    filename = f"{uuid.uuid4().hex}.png"
    destination = pins_dir / filename
    with _writing(config, state_dir) as conn:
        count = int(conn.execute("SELECT COUNT(*) FROM arb_pins").fetchone()[0])
        if count >= MAX_PINS:
            raise DeskError(f"Pin limit reached ({MAX_PINS})")
        created = False
        try:
            fd = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            created = True
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            cursor = conn.execute(
                "INSERT INTO arb_pins (entry_id, label, filename, sha256, size_bytes, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (entry_text, label_text, filename, digest, len(data), now_iso()),
            )
            pin_id = int(cursor.lastrowid)
            _log_event(conn, "pin_add", entry_text or None)
        except BaseException:
            if created and os.path.lexists(destination):
                destination.unlink()
            raise
        row = conn.execute("SELECT * FROM arb_pins WHERE id = ?", (pin_id,)).fetchone()
        return _row_to_pin(row)


def list_pins(*, config: Any = None, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """List all pins (metadata only, zero host paths)."""

    with _reading(config, state_dir) as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute("SELECT * FROM arb_pins ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return []  # pre-v3 database, never migrated by a write yet
        return [_row_to_pin(row) for row in rows]


def get_pin(
    pin_id: int,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> tuple[dict[str, Any], Path] | None:
    """Return ``(metadata, file_path)`` for one pin, or None when missing.

    The stored filename is server-generated (uuid4 hex + ``.png``); anything
    else is refused so a corrupted row can never become a path traversal.
    """

    with _reading(config, state_dir) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT * FROM arb_pins WHERE id = ?", (int(pin_id),)).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        meta = _row_to_pin(row)
        filename = str(row["filename"])
    if not _PIN_FILENAME_RE.fullmatch(filename):
        return None
    return meta, _pins_dir(config, state_dir) / filename


def update_pin_label(
    pin_id: int,
    label: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Rename a pin (stripped, max 60 chars); records an event for SSE."""

    label_text = str(label or "").strip()
    if len(label_text) > MAX_PIN_LABEL:
        raise DeskError(f"pin label must be at most {MAX_PIN_LABEL} characters, got {len(label_text)}")
    with _writing(config, state_dir) as conn:
        row = conn.execute("SELECT * FROM arb_pins WHERE id = ?", (int(pin_id),)).fetchone()
        if row is None:
            raise DeskError(f"Unknown pin: {pin_id}")
        conn.execute("UPDATE arb_pins SET label = ? WHERE id = ?", (label_text, row["id"]))
        _log_event(conn, "pin_update", str(row["entry_id"] or "") or None)
        updated = conn.execute("SELECT * FROM arb_pins WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_pin(updated)


def delete_pin(
    pin_id: int,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Delete a pin row and its PNG file (safe unlink: no symlink follow)."""

    with _writing(config, state_dir) as conn:
        row = conn.execute("SELECT * FROM arb_pins WHERE id = ?", (int(pin_id),)).fetchone()
        if row is None:
            raise DeskError(f"Unknown pin: {pin_id}")
        conn.execute("DELETE FROM arb_pins WHERE id = ?", (row["id"],))
        _log_event(conn, "pin_delete", str(row["entry_id"] or "") or None)
        meta = _row_to_pin(row)
        filename = str(row["filename"])
    file_deleted = False
    if _PIN_FILENAME_RE.fullmatch(filename):
        stored = _pins_dir(config, state_dir) / filename
        if stored.is_file() and not stored.is_symlink():
            stored.unlink()
            file_deleted = True
    return {**meta, "deleted": True, "file_deleted": file_deleted}


# ---------------------------------------------------------------------------
# Read bridges
# ---------------------------------------------------------------------------


def get_item(
    item_id: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return one item enriched with its messages and attachments."""

    with _reading(config, state_dir) as conn:
        if conn is None:
            raise DeskError(f"Unknown desk item: {item_id}")
        return _enrich(conn, _require_item(conn, item_id))


def list_items(
    *,
    status: str | None = None,
    kind: str | None = None,
    branch: str | None = None,
    limit: int = 100,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List desk items, newest first, with optional status/kind/branch filters."""

    if status is not None and status not in _STATUSES:
        raise DeskError(f"status must be one of {_STATUSES}, got {status!r}")
    if kind is not None and kind not in _KINDS:
        raise DeskError(f"kind must be one of {_KINDS}, got {kind!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise DeskError(f"limit must be an integer between 1 and 1000, got {limit!r}")
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if branch:
        clauses.append("branch = ?")
        params.append(str(branch))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with _reading(config, state_dir) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            f"SELECT * FROM items{where} ORDER BY created_at DESC, id DESC LIMIT ?", (*params, limit)
        ).fetchall()
        return [_row_to_item(row) for row in rows]


def latest_event_seq(*, config: Any = None, state_dir: str | Path | None = None) -> int:
    """Return the max event seq (0 when the database does not exist yet)."""

    with _reading(config, state_dir) as conn:
        if conn is None:
            return 0
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])


def _resolved_hitl_pauses(state_dir: Path) -> list[dict[str, Any]]:
    """Reconstruct resolved HITL pauses from the append-only JSONL log."""

    records = read_jsonl(state_dir / "hitl_pauses.jsonl")
    pauses: dict[str, dict[str, Any]] = {}
    resolved: dict[str, dict[str, Any]] = {}
    for record in records:
        pause_id = str(record.get("pause_id", ""))
        if not pause_id:
            continue
        if record.get("event") == "pause" or record.get("status") == "active":
            pauses[pause_id] = dict(record)
        elif record.get("event") in {"resolve", "resolution"} or record.get("status") == "resolved":
            merged = {**pauses.get(pause_id, {}), **record}
            merged["pause_id"] = pause_id
            resolved[pause_id] = merged
    return list(resolved.values())


def _since_filter(
    entries: Sequence[Mapping[str, Any]], since: datetime | None, keys: Sequence[str]
) -> list[dict[str, Any]]:
    """Keep entries whose first parseable timestamp among *keys* is >= since."""

    if since is None:
        return [dict(entry) for entry in entries]
    kept: list[dict[str, Any]] = []
    for entry in entries:
        stamp: datetime | None = None
        for key in keys:
            stamp = _parse_iso(entry.get(key))
            if stamp is not None:
                break
        if stamp is not None and stamp >= since:
            kept.append(dict(entry))
    return kept


def get_board_snapshot(
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    include_closed: bool = False,
) -> dict[str, Any]:
    """Unified read bridge: desk.db items + live HITL pauses + live arbitrations.

    ``hitl_pauses.jsonl`` and ``arbitration.jsonl`` are read directly from
    their own append-only logs — never duplicated into SQLite.  Includes a
    zero-PII ``living_status`` summary (``exists``/``stale``/``count``/
    ``reason`` only); the read path never writes.
    """

    from . import arbitration, hitl, living

    sd = _state_dir(config, state_dir)
    with _reading(config, state_dir) as conn:
        if conn is None:
            items: list[dict[str, Any]] = []
            event_seq = 0
        else:
            where = "" if include_closed else " WHERE status != 'closed'"
            rows = conn.execute(f"SELECT * FROM items{where} ORDER BY created_at DESC, id DESC").fetchall()
            items = [_enrich(conn, row) for row in rows]
            event_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
    living_summary = living.living_status(config=config, state_dir=sd)
    return {
        "items": items,
        "hitl_pauses": hitl.get_active_pauses(config=None, state_dir=sd),
        "arbitrations": arbitration.list_entries(config=None, state_dir=sd),
        "arb_followups": list_arb_followups(status="open", config=config, state_dir=state_dir),
        "pins": list_pins(config=config, state_dir=state_dir),
        "event_seq": event_seq,
        "living_status": {key: living_summary.get(key) for key in ("exists", "stale", "count", "reason")},
    }


def get_inbox_view(
    view: str = "inbox",
    *,
    who: str = "",
    since: str | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Human inbox views over desk.db + live JSONL logs (read-only).

    - ``summary``: counts of open searches/outreach/decisions, parked,
      answered-awaiting-claim, active HITL pauses, open arbitrations, event_seq.
    - ``inbox``: answered-and-not-taken desk items + resolved HITL pauses /
      resolved arbitrations, optionally filtered by an ISO ``since``
      timestamp.  No hidden "read" flag is ever written to the JSONL files.
    - ``open``: open desk items + active HITL pauses + open arbitrations.
    - ``handoff``: a concise plain-text summary ready to paste to an agent.

    ``who`` filters desk items to those created by or claimed by that person.
    """

    from . import arbitration, hitl, living

    view_value = str(view or "inbox").strip()
    if view_value not in ("summary", "inbox", "open", "handoff"):
        raise DeskError("view must be one of ('summary', 'inbox', 'open', 'handoff')")
    since_dt: datetime | None = None
    if since:
        since_dt = _parse_iso(since)
        if since_dt is None:
            raise DeskError(f"since must be an ISO timestamp, got {since!r}")
    who_text = str(who or "").strip()
    sd = _state_dir(config, state_dir)

    with _reading(config, state_dir) as conn:
        if conn is None:
            items: list[dict[str, Any]] = []
            answered_items: list[dict[str, Any]] = []
            event_seq = 0
            counts = {"open_searches": 0, "open_outreach": 0, "open_decisions": 0, "parked": 0, "answered": 0}
        else:
            event_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
            counts = {
                "open_searches": _count(conn, "kind = 'search' AND status = 'open'"),
                "open_outreach": _count(conn, "kind = 'outreach' AND status = 'open'"),
                "open_decisions": _count(conn, "kind = 'decision' AND status = 'open'"),
                "parked": _count(conn, "status = 'parked'"),
                "answered": _count(conn, "status = 'answered' AND taken_by IS NULL"),
            }
            items = _view_items(conn, view_value, who_text) if view_value != "summary" else []
            answered_items = _view_items(conn, "inbox", who_text) if view_value == "handoff" else []

    active_pauses = hitl.get_active_pauses(config=None, state_dir=sd)
    open_arbitrations = arbitration.list_entries(config=None, state_dir=sd, status="open")
    open_followups = list_arb_followups(status="open", config=config, state_dir=state_dir)

    if view_value == "summary":
        living_summary = living.living_status(config=config, state_dir=sd)
        return {
            "view": "summary",
            **counts,
            "active_hitl_pauses": len(active_pauses),
            "open_arbitrations": len(open_arbitrations),
            "open_arb_followups": len(open_followups),
            "event_seq": event_seq,
            "living_status": {key: living_summary.get(key) for key in ("exists", "stale", "count", "reason")},
        }
    if view_value == "open":
        return {
            "view": "open",
            "items": items,
            "hitl_pauses": active_pauses,
            "arbitrations": open_arbitrations,
            "event_seq": event_seq,
        }
    if view_value == "inbox":
        resolved_pauses = _since_filter(_resolved_hitl_pauses(sd), since_dt, ("resolved_at", "created_at"))
        resolved_arbitrations = _since_filter(
            arbitration.resolved_entries(config=None, state_dir=sd), since_dt, ("resolved_at", "created_at")
        )
        return {
            "view": "inbox",
            "items": items,
            "resolved_pauses": resolved_pauses,
            "resolved_arbitrations": resolved_arbitrations,
            "arb_followups": open_followups,
            "since": since,
            "event_seq": event_seq,
        }
    # handoff: concise plain text, ready to paste (open queue + ready answers).
    lines = [
        f"Stemma desk handoff — {now_iso()}",
        (
            f"Open: {counts['open_searches']} search(es), {counts['open_outreach']} outreach, "
            f"{counts['open_decisions']} decision(s) | parked: {counts['parked']} | "
            f"answered awaiting claim: {counts['answered']}"
        ),
        (
            f"Active HITL pauses: {len(active_pauses)} | open arbitrations: {len(open_arbitrations)}"
            f" | event_seq: {event_seq}"
        ),
    ]
    for item in items[:10]:
        line = f"- {item['id']} [{item['kind']}] p{item['priority']} {item['title']}"
        if item.get("why"):
            line += f" — {item['why']}"
        lines.append(line)
    if answered_items:
        lines.append("Answered awaiting claim (ready human answers):")
        for item in answered_items[:10]:
            lines.append(f"- {item['id']} [{item['kind']}] {item['title']}")
    if open_followups:
        lines.append("Open arb followups (agent action requested):")
        for followup in open_followups[:10]:
            line = f"- #{followup['id']} {followup['entry_id']}"
            tags = followup.get("tags") or []
            if tags:
                line += f" [{', '.join(str(tag) for tag in tags)}]"
            if followup.get("text"):
                line += f" — {followup['text']}"
            lines.append(line)
    return {"view": "handoff", "text": "\n".join(lines), "event_seq": event_seq}


def _count(conn: sqlite3.Connection, where: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM items WHERE {where}").fetchone()[0])


def _view_items(conn: sqlite3.Connection, view: str, who: str) -> list[dict[str, Any]]:
    """Desk items for the inbox/open/handoff views (answered-unclaimed, or open)."""

    where = "status = 'answered' AND taken_by IS NULL" if view == "inbox" else "status = 'open'"
    params: list[Any] = []
    if who:
        where += " AND (who = ? OR taken_by = ?)"
        params = [who, who]
    rows = conn.execute(
        f"SELECT * FROM items WHERE {where} ORDER BY created_at DESC, id DESC LIMIT 200", params
    ).fetchall()
    return [_enrich(conn, row) for row in rows]


__all__ = [
    "DEFAULT_KEEP_FILES_DAYS",
    "DEFAULT_MAX_UPLOAD_MB",
    "FOLLOWUP_TAGS",
    "MAX_PIN_BYTES",
    "MAX_PINS",
    "MAX_WHY",
    "SCHEMA_VERSION",
    "DeskError",
    "ack_arb_followup",
    "add_arb_followup",
    "add_attachment",
    "add_lead",
    "add_pin_bytes",
    "answer_search",
    "choose_decision",
    "clean_attachments",
    "close_item",
    "delete_attachment",
    "delete_pin",
    "enqueue_decision",
    "enqueue_search",
    "get_board_snapshot",
    "get_inbox_view",
    "get_item",
    "get_pin",
    "has_imported_key",
    "latest_event_seq",
    "list_arb_followups",
    "list_attachments",
    "list_items",
    "list_pins",
    "mark_sent",
    "park_item",
    "record_imported_key",
    "register_streamed_attachment",
    "reply_item",
    "take_item",
    "undo_item",
    "unpark_item",
    "update_pin_label",
]
