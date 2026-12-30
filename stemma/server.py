"""FastMCP stdio server and compact, schema-safe tool functions."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


def _config() -> Any:
    from .config import StemmaConfig

    return StemmaConfig.load(required=False)


def _assert_symlink_safe(raw_path: str | Path, allowed_roots: tuple[Path, ...]) -> Path:
    """Resolve *raw_path* confined to *allowed_roots*, refusing symlinks.

    The final component and every existing component between the allowed root
    and the target are rejected when they are symlinks (dangling ones
    included), checked *before* resolution can hide them; the resolved path
    must additionally stay inside one of the allowed roots.
    """

    from .config import RepoGuardError

    raw = Path(raw_path).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    roots = tuple(Path(root).expanduser().resolve() for root in allowed_roots)
    candidate = raw.resolve()
    root = next((item for item in roots if candidate.is_relative_to(item)), None)
    if root is None:
        raise RepoGuardError(f"Path escapes authorized roots: {candidate}")
    current = raw
    while current.resolve().is_relative_to(root):
        if current.is_symlink():
            raise RepoGuardError(f"Symlinked path component is refused: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent
    return candidate


def _gedcom_source(gedcom_text: str | None, gedcom_path: str | None) -> Any:
    from .gedcom_model import parse_gedcom

    if gedcom_text is not None:
        return parse_gedcom(gedcom_text)
    cfg = _config()
    path = _assert_symlink_safe(gedcom_path, (cfg.root,)) if gedcom_path else cfg.gedcom_path
    return parse_gedcom(path)


def gedcom_query(
    query: str,
    mode: str = "fuzzy",
    max_results: int = 15,
    offset: int = 0,
    fields: list[str] | None = None,
    gedcom_text: str | None = None,
    gedcom_path: str | None = None,
) -> dict[str, Any]:
    """Search individuals with compact pagination."""

    document = _gedcom_source(gedcom_text, gedcom_path)
    return document.query(query, mode, max_results, offset, fields)


def gedcom_audit(gedcom_text: str | None = None, gedcom_path: str | None = None) -> dict[str, Any]:
    """Run structural and biological GEDCOM checks."""

    document = _gedcom_source(gedcom_text, gedcom_path)
    return dict(document.audit(_config().gedcom))


def gedcom_check(gedcom_text: str | None = None, gedcom_path: str | None = None) -> dict[str, Any]:
    """Run strict structural GEDCOM checks."""

    document = _gedcom_source(gedcom_text, gedcom_path)
    return dict(document.check())


def index_check(index_path: str | None = None) -> dict[str, Any]:
    """Run the strict read-only source index checker."""

    from .index_check import check_index

    cfg = _config()
    path = _assert_symlink_safe(index_path, (cfg.root,)) if index_path else cfg.index_path
    # Tombstones are always selected server-side; callers cannot bypass them.
    tombstones = cfg.state_path / "src_tombstones.jsonl"
    return dict(check_index(path, sources_root=cfg.sources_path, tombstones_path=tombstones))


def convert_republican_date(date_str: str, direction: str = "to_gregorian") -> str:
    """Convert a Republican/Gregorian date through the lazy optional dependency."""

    from .dates import convert_republican_date as convert

    return convert(date_str, direction)


def _image_roots(cfg: Any) -> tuple[Path, ...]:
    """Roots an MCP-supplied image path may live under."""

    return (cfg.staging_path, cfg.sources_path, cfg.crops_path)


def enhance_crop(
    image_path: str,
    box: list[int] | None = None,
    preset: str = "paleo_auto",
    slug: str | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """Create a verified act crop and return its sidecar metadata."""

    from .imaging import enhance_crop as enhance

    cfg = _config()
    safe_image = _assert_symlink_safe(image_path, _image_roots(cfg))
    return enhance(
        safe_image,
        box,
        output_path,
        slug=slug,
        preset=preset,
        config=cfg,
        pad_left=40,
        pad_top=40,
        enforce_crop_root=True,
    )


def vision_screen(
    image_path: str,
    targets: Any = None,
    doc_type: str = "auto",
    preprocess: str = "paleo_auto",
) -> dict[str, Any]:
    """Screen one page without escalation or privileged engine selectors."""

    from .vision import vision_screen as screen

    cfg = _config()
    return screen(_assert_symlink_safe(image_path, _image_roots(cfg)), targets, doc_type, preprocess, config=cfg)


def vision_transcribe(
    image_path: str,
    box: list[int] | None = None,
    doc_type: str = "auto",
    preprocess: str = "paleo_auto",
) -> dict[str, Any]:
    """Transcribe a verified crop with at most one server-side escalation."""

    from .vision import vision_transcribe as transcribe

    cfg = _config()
    return transcribe(_assert_symlink_safe(image_path, _image_roots(cfg)), box, doc_type, preprocess, config=cfg)


def budget_status() -> dict[str, Any]:
    """Return the current human-controlled vision budget."""

    from .vision_budget import budget_status as status

    return status(_config())


def registry_log(
    query: str = "",
    portal: str | None = None,
    status: str | None = None,
    entry: dict[str, Any] | None = None,
) -> Any:
    """Query the registry, or append an explicitly supplied human entry."""

    cfg = _config()
    if entry is not None:
        from .registry import add_registry_entry

        return add_registry_entry(entry, config=cfg)
    from .registry import query_registry

    return query_registry(query, config=cfg, portal=portal, status=status)


def hitl_status(portal: str | None = None) -> dict[str, Any]:
    """Read active HITL pauses; resolution is intentionally human-only."""

    from .hitl import get_active_pauses
    from .hitl import hitl_status as status

    cfg = _config()
    if portal is not None:
        active = get_active_pauses(portal, config=cfg)
        return {"active_count": len(active), "active": active, "pauses": active}
    return status(cfg)


def archive_policy(url_or_host: str) -> dict[str, Any]:
    """Classify a portal URL or host against the curated archive policy (read-only)."""

    from .archive_policy import classify_host

    return classify_host(url_or_host, config=_config())


def claims_summary(
    include_items: bool = False,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return read-only claim status, generation, and proximity statistics.

    With ``include_items=True``, also returns a paginated ``items`` page
    (``total_count`` / ``has_more`` / ``offset`` / ``limit``), optionally
    filtered by ``status`` (``open`` / ``proved`` / ``refuted``); every
    statement is redacted through :func:`stemma.living.redact_living_text`.
    """

    from .claims import CLAIM_STATUSES, ClaimError, project_claims
    from .claims import claims_summary as summary
    from .state_io import read_jsonl

    cfg = _config()
    result = summary(config=cfg)
    if not include_items:
        return result
    status_filter: str | None = None
    if status is not None:
        status_filter = str(status).strip()
        if status_filter not in CLAIM_STATUSES:
            raise ClaimError(f"unknown status filter: {status!r}", code="invalid_status")
    try:
        limit_value = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        limit_value = 50
    try:
        offset_value = max(0, int(offset))
    except (TypeError, ValueError):
        offset_value = 0
    from . import living

    projected = project_claims(read_jsonl(cfg.state_path / "claims.jsonl"))
    selected = [
        (identifier, claim)
        for identifier, claim in sorted(projected.items())
        if status_filter is None or str(claim.get("status", "open")) == status_filter
    ]
    total_count = len(selected)
    items = []
    for identifier, claim in selected[offset_value : offset_value + limit_value]:
        items.append(
            {
                "id": identifier,
                "statement": living.redact_living_text(str(claim.get("statement", "") or ""), config=cfg),
                "kind": claim.get("kind"),
                "status": claim.get("status"),
                "generation": claim.get("generation"),
                "source_ids": [
                    str(source.get("source_id") or source.get("id") or "") for source in claim.get("sources", [])
                ],
            }
        )
    result.update(
        {
            "total_count": total_count,
            "has_more": offset_value + len(items) < total_count,
            "offset": offset_value,
            "limit": limit_value,
            "items": items,
        }
    )
    return result


# Strict per-action parameter allowlist for claims_record.  Any non-None
# parameter outside the action's allowed set is rejected, and status changes
# (set_status) are intentionally NOT exposed over MCP — verdicts stay human.
_CLAIMS_RECORD_PARAMS: dict[str, dict[str, tuple[str, ...]]] = {
    "create": {
        "required": ("statement", "kind", "source_id", "quotes", "text_path", "origin"),
        "optional": ("generation", "independence_group", "one_origin_because", "max_gap_chars"),
    },
    "add_source": {
        "required": ("claim_id", "source_id", "quotes", "text_path", "origin"),
        "optional": ("independence_group", "supersedes_source_id", "max_gap_chars"),
    },
    "add_review": {
        "required": ("claim_id", "reviewer", "verdict"),
        "optional": ("note",),
    },
}


def claims_record(
    action: str,
    statement: str | None = None,
    kind: str | None = None,
    generation: int | None = None,
    claim_id: str | None = None,
    source_id: str | None = None,
    quotes: list[str] | None = None,
    text_path: str | None = None,
    origin: str | None = None,
    independence_group: str | None = None,
    one_origin_because: str | None = None,
    supersedes_source_id: str | None = None,
    max_gap_chars: int | None = None,
    reviewer: str | None = None,
    verdict: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Append claim evidence: create, add_source or add_review ONLY.

    Status changes are never exposed (human-only).  Every action is validated
    against a strict per-action parameter allowlist — unknown actions and
    disallowed non-None parameters raise ``ClaimError(code="unexpected_parameters")``
    listing the expected fields.  ``text_path`` is confined to ``sources/``
    and ``staging/`` (never the repo root) with every symlink component
    refused.  ``add_review`` forces ``kind="ai"`` server-side.
    """

    from .claims import DEFAULT_MAX_GAP_CHARS, ClaimError, add_review, add_source, create_claim

    action_value = str(action or "").strip()
    spec = _CLAIMS_RECORD_PARAMS.get(action_value)
    if spec is None:
        raise ClaimError(
            f"unknown action {action_value!r}; expected one of {sorted(_CLAIMS_RECORD_PARAMS)}",
            code="unexpected_parameters",
        )
    provided = {
        name: value
        for name, value in (
            ("statement", statement),
            ("kind", kind),
            ("generation", generation),
            ("claim_id", claim_id),
            ("source_id", source_id),
            ("quotes", quotes),
            ("text_path", text_path),
            ("origin", origin),
            ("independence_group", independence_group),
            ("one_origin_because", one_origin_because),
            ("supersedes_source_id", supersedes_source_id),
            ("max_gap_chars", max_gap_chars),
            ("reviewer", reviewer),
            ("verdict", verdict),
            ("note", note),
        )
        if value is not None
    }
    allowed = set(spec["required"]) | set(spec["optional"])
    unexpected = sorted(set(provided) - allowed)
    if unexpected:
        raise ClaimError(
            f"unexpected parameters for action {action_value!r}: {unexpected}; "
            f"expected fields: {sorted(allowed)}",
            code="unexpected_parameters",
        )
    missing = [name for name in spec["required"] if name not in provided]
    if missing:
        raise ClaimError(
            f"missing required parameters for action {action_value!r}: {missing}; "
            f"expected fields: {sorted(allowed)}",
            code="unexpected_parameters",
        )
    cfg = _config()
    max_gap = max_gap_chars if max_gap_chars is not None else DEFAULT_MAX_GAP_CHARS
    if action_value == "add_review":
        return add_review(
            str(claim_id),
            reviewer=str(reviewer),
            kind="ai",  # forced server-side; passing kind is rejected above
            verdict=str(verdict),
            note=str(note or ""),
            config=cfg,
        )
    # create / add_source both take a transcript: confine it strictly to
    # sources/ and staging/ — NEVER the repository root.
    safe_text_path = str(_assert_symlink_safe(str(text_path), (cfg.sources_path, cfg.staging_path)))
    if action_value == "create":
        return create_claim(
            str(statement),
            kind=str(kind),
            generation=generation,
            source_id=str(source_id),
            quotes=quotes or [],
            text_path=safe_text_path,
            origin=str(origin),
            independence_group=independence_group,
            one_origin_because=str(one_origin_because or ""),
            max_gap_chars=max_gap,
            config=cfg,
        )
    return add_source(
        str(claim_id),
        source_id=str(source_id),
        quotes=quotes or [],
        text_path=safe_text_path,
        origin=str(origin),
        independence_group=independence_group,
        supersedes_source_id=supersedes_source_id,
        max_gap_chars=max_gap,
        config=cfg,
    )


def phase2_plan() -> dict[str, Any]:
    """Return a compact, host-path-free summary of the current phase-2 plan."""

    from .phase2 import compact_phase2_plan, plan_phase2

    cfg = _config()
    return compact_phase2_plan(plan_phase2(cfg))


def phase2_apply(plan_sha256: str, dry_run: bool = False) -> dict[str, Any]:
    """Apply the current phase-2 plan — only when explicitly opted in.

    Requires ``phase2.allow_mcp_apply: true`` in stemma.yaml.  The caller must
    pass the ``plan_sha256`` from a fresh :func:`phase2_plan` call; any
    staging change between plan and apply is refused (``plan_mismatch``), as
    are blocked files (``blocked_files``).  The result never contains host
    paths.
    """

    from .phase2 import Phase2Error, apply_phase2, compact_phase2_plan, plan_phase2, scrub_host_paths

    cfg = _config()
    if not bool(cfg.phase2.get("allow_mcp_apply", False)):
        return _structured_error(
            "MCP phase2 apply is disabled for this repository",
            "mcp_apply_disabled",
            "Enable phase2.allow_mcp_apply: true in stemma.yaml, or use the Human Desk / CLI stemma phase2 apply",
        )
    plan = plan_phase2(cfg)
    compact = compact_phase2_plan(plan)
    if compact["plan_sha256"] != str(plan_sha256 or ""):
        return _structured_error(
            "Plan changed since it was read; refresh and confirm again",
            "plan_mismatch",
            "Call phase2_plan again and retry with the fresh plan_sha256",
        )
    if compact["blocked_count"] > 0:
        return _structured_error(
            "Blocked files present in staging",
            "blocked_files",
            "Remove or resolve the blocked staging files, then call phase2_plan again",
        )
    try:
        result = apply_phase2(cfg, manifest=plan, dry_run=bool(dry_run), _authorized_by="mcp_opt_in")
    except Phase2Error as exc:
        return _structured_error(
            str(exc),
            "phase2_error",
            "Inspect the plan locally with: stemma phase2 plan && stemma phase2 apply",
        )
    root = str(cfg.root)
    applied = [
        scrub_host_paths(str(path), root + "/", root) for path in result.get("applied", []) or []
    ]
    response: dict[str, Any] = {
        "applied": applied,
        "dry_run": bool(result.get("dry_run")),
        "files_count": int(result.get("file_count", 0) or 0),
        "warnings": scrub_host_paths(result.get("warnings", []) or [], root),
    }
    if "living_refreshed" in result:
        response["living_refreshed"] = bool(result["living_refreshed"])
    if "living_count" in result:
        response["living_count"] = result["living_count"]
    return response


def search_links(
    surname: str,
    given: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    place: str = "",
    sites: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build pre-filled human search links; pure local computation, zero network."""

    from .search_links import build_search_links

    return build_search_links(
        surname,
        given=given,
        year_from=year_from,
        year_to=year_to,
        place=place,
        sites=sites,
        config=_config(),
    )


def desk_enqueue(
    kind: str,
    title: str = "",
    site: str = "",
    task: str = "search",
    surname: str = "",
    given: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    place: str = "",
    words: str = "",
    why: str = "",
    more: str = "",
    branch: str = "",
    priority: int = 2,
    human_because: str = "",
    again: bool = False,
    options: list[Any] | None = None,
    allow_other: bool = True,
    entry_id: str | None = None,
    field: str | None = None,
    question: str | None = None,
    readings: list[Any] | None = None,
    image_path: str | None = None,
    bbox: list[float] | None = None,
    iiif_service_url: str | None = None,
    line_text: str | None = None,
    gedcom_consequence: str = "",
    who: str = "agent",
    examples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enqueue human-desk work: search, outreach, decision, or word_crop arbitration.

    Non-verdict tool: it never answers, chooses, sends, or resolves anything.
    ``kind="lead"`` is refused (human-only CLI).  Word-crop image paths are
    confined to staging/, sources/ and crops/ with every symlink component
    refused before resolution; the same confinement applies to every
    ``examples[]`` image path.
    """

    from . import arbitration, desk_store

    cfg = _config()
    kind_value = str(kind or "").strip()
    if kind_value == "lead":
        return _structured_error(
            "kind 'lead' is human-only",
            "lead_refused",
            "Record human leads with the stemma desk CLI, never via MCP",
        )
    if kind_value not in ("search", "outreach", "decision", "word_crop"):
        return _structured_error(
            f"kind must be one of ('search', 'outreach', 'decision', 'word_crop'), got {kind!r}",
            "invalid_kind",
            "Use kind search, outreach, decision or word_crop",
        )
    if kind_value == "word_crop":
        if not entry_id or not field or not question or not readings:
            return _structured_error(
                "word_crop requires entry_id, field, question and readings",
                "invalid_word_crop",
                "Provide entry_id (V01-C01 style), field, question and competing readings",
            )
        safe_image = str(_assert_symlink_safe(image_path, _image_roots(cfg))) if image_path else None
        safe_examples: list[dict[str, Any]] | None = None
        if examples:
            safe_examples = []
            for raw_example in examples:
                if not isinstance(raw_example, dict) or not str(raw_example.get("image_path") or "").strip():
                    return _structured_error(
                        "each example requires a non-empty image_path",
                        "invalid_examples",
                        "Provide examples as {label, image_path, bbox?, note?} mappings",
                    )
                confined = dict(raw_example)
                confined["image_path"] = str(
                    _assert_symlink_safe(str(raw_example["image_path"]), _image_roots(cfg))
                )
                safe_examples.append(confined)
        try:
            return arbitration.add_entry(
                entry_id,
                field,
                question,
                readings,
                kind="word_crop",
                bbox=bbox,
                image_path=safe_image,
                iiif_service_url=iiif_service_url,
                line_text=line_text,
                gedcom_consequence=gedcom_consequence,
                examples=safe_examples,
                config=cfg,
            )
        except (arbitration.ArbitrationError, ValueError) as exc:
            return _structured_error(
                str(exc), "arbitration_error", "Check the entry id, bbox, image and line_text markup"
            )
    if kind_value == "decision":
        if not options:
            return _structured_error(
                "decision requires options (2..8 labels or {label, detail} mappings)",
                "invalid_options",
                "Provide 2..8 options for the human to choose from",
            )
        try:
            return desk_store.enqueue_decision(
                title=title,
                options=options,
                allow_other=allow_other,
                why=why,
                more=more,
                branch=branch,
                priority=priority,
                who=who,
                config=cfg,
            )
        except desk_store.DeskError as exc:
            return _structured_error(str(exc), "desk_error", "Check the title and the 2..8 options")
    if kind_value == "outreach" and str(task or "").strip() not in ("letter", "visit"):
        return _structured_error(
            f"outreach requires task='letter' or task='visit', got {task!r}",
            "invalid_task",
            "Use task letter or visit for outreach items",
        )
    try:
        return desk_store.enqueue_search(
            site=site,
            task=str(task or "search").strip() if kind_value == "outreach" else "search",
            surname=surname,
            given=given,
            year_from=year_from,
            year_to=year_to,
            place=place,
            words=words,
            title=title,
            why=why,
            more=more,
            branch=branch,
            priority=priority,
            human_because=human_because,
            again=again,
            who=who,
            config=cfg,
        )
    except desk_store.DeskError as exc:
        return _structured_error(str(exc), "desk_error", "Check the site key, search facts and human_because")


def desk_inbox(view: str = "inbox", who: str = "", since: str | None = None) -> dict[str, Any]:
    """Read the human desk inbox (summary/inbox/open/handoff); strictly read-only."""

    from . import desk_store

    try:
        return desk_store.get_inbox_view(view, who=who, since=since, config=_config())
    except desk_store.DeskError as exc:
        return _structured_error(
            str(exc),
            "desk_error",
            "Use view summary|inbox|open|handoff and an ISO-8601 since timestamp",
        )


def desk_update(
    item_id: str, action: str, text: str = "", who: str = "agent", ask_again: bool = False
) -> dict[str, Any]:
    """Update a desk item: take, reply, close or ack_followup ONLY — never a verdict.

    ``ack_followup`` is not a verdict either: it marks an arbitration
    follow-up request as seen, parsing ``item_id`` as the integer followup id.
    """

    from . import desk_store

    cfg = _config()
    action_value = str(action or "").strip()
    if action_value not in ("take", "reply", "close", "ack_followup"):
        return _structured_error(
            f"action must be one of ('take', 'reply', 'close', 'ack_followup'), got {action!r}",
            "action_refused",
            "Verdicts (answer/choose/sent/resolve) are human-only; use the stemma desk CLI",
        )
    try:
        if action_value == "take":
            return desk_store.take_item(item_id, who, config=cfg)
        if action_value == "reply":
            return desk_store.reply_item(item_id, text, who, role="agent", ask_again=ask_again, config=cfg)
        if action_value == "ack_followup":
            try:
                followup_id = int(str(item_id).strip())
            except ValueError:
                return _structured_error(
                    f"ack_followup requires an integer followup id, got {item_id!r}",
                    "invalid_followup_id",
                    "Pass the numeric arb_followups id (from desk_inbox) as item_id",
                )
            return desk_store.ack_arb_followup(followup_id, who=who, config=cfg)
        return desk_store.close_item(item_id, text, who, role="agent", config=cfg)
    except desk_store.DeskError as exc:
        return _structured_error(str(exc), "desk_error", "Check the item id and the required text")


def matchid_search(query: str, page: int = 1, size: int = 20, max_pages: int = 1) -> dict[str, Any]:
    """Search MatchID with bounded pagination and the living-persons notice."""

    from .connectors.matchid import MatchidError
    from .connectors.matchid import matchid_search as search

    if not 1 <= max_pages <= 5:
        return _structured_error(
            f"max_pages must be between 1 and 5, got {max_pages}",
            "invalid_max_pages",
            "Use max_pages between 1 and 5",
        )
    try:
        result = search(
            query,
            page=page,
            size=size,
            max_pages=max_pages,
            config=_config(),
            fail_fast_retry_after_s=10.0,
            deadline_s=15.0,
        )
    except MatchidError as exc:
        if exc.code == "rate_limited":
            return {
                "error": str(exc),
                "code": "rate_limited",
                "retry_after_s": exc.retry_after_s,
                "remedy": exc.remedy,
            }
        raise
    # The MCP surface drops the redundant raw pages payload; Python callers
    # of MatchidClient.search() keep it.
    result.pop("pages", None)
    return result


def _structured_error(error: str, code: str, remedy: str, **extra: Any) -> dict[str, Any]:
    """Compact structured error for MCP clients: what happened, code, and fix."""

    return {"error": str(error), "code": str(code), "remedy": str(remedy), **extra}


def _wrap_tool(function: Any) -> Any:
    """Wrap a tool so expected domain errors become structured MCP results.

    Direct Python calls to the unwrapped functions keep raising; only the MCP
    registration layer converts.  ``HitlPauseError`` always propagates so a
    human-in-the-loop pause is never masked by an error payload.
    """

    import functools

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        from .claims import ClaimError
        from .config import ConfigError, RepoGuardError
        from .connectors.matchid import MatchidError
        from .hitl import HitlPauseError
        from .imaging import ImagingError

        try:
            return function(*args, **kwargs)
        except HitlPauseError:
            raise
        except ClaimError as exc:
            return _structured_error(
                str(exc),
                exc.code or "claim_error",
                "Use action create|add_source|add_review with only its allowed parameters; "
                "text_path must be a file inside sources/ or staging/",
            )
        except RepoGuardError as exc:
            return _structured_error(
                str(exc),
                "path_refused",
                "Use a path inside the repository root (staging/, sources/ or crops/) and avoid symlinks",
            )
        except ConfigError as exc:
            return _structured_error(
                str(exc),
                "config_error",
                "Check stemma.yaml or set STEMMA_REPO_ROOT to a valid repository",
            )
        except ImagingError as exc:
            return _structured_error(
                str(exc),
                "imaging_error",
                "Provide a valid image under staging/, sources/ or crops/ and a writable output path",
            )
        except MatchidError as exc:
            return _structured_error(
                str(exc),
                exc.code or "matchid_error",
                exc.remedy or "Retry later with a narrower query",
                retry_after_s=exc.retry_after_s,
            )

    return wrapper


_READ_ONLY_LOCAL_TOOLS = {
    "gedcom_query",
    "gedcom_audit",
    "gedcom_check",
    "index_check",
    "convert_republican_date",
    "budget_status",
    "hitl_status",
    "archive_policy",
    "claims_summary",
    "search_links",
    "desk_inbox",
    "phase2_plan",
}
_READ_ONLY_NETWORK_TOOLS = {"matchid_search"}
_LOCAL_WRITE_TOOLS = {"enhance_crop", "registry_log", "desk_enqueue", "desk_update", "claims_record"}
_DESTRUCTIVE_LOCAL_TOOLS = {"phase2_apply"}
_EXTERNAL_VISION_TOOLS = {"vision_screen", "vision_transcribe"}


def _tool_annotations(name: str, annotations_cls: Any) -> Any:
    """Honest MCP ToolAnnotations for one tool, built lazily in build_server."""

    if annotations_cls is None:
        return None
    if name in _READ_ONLY_LOCAL_TOOLS:
        return annotations_cls(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    if name in _READ_ONLY_NETWORK_TOOLS:
        return annotations_cls(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    if name in _LOCAL_WRITE_TOOLS:
        return annotations_cls(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    if name in _DESTRUCTIVE_LOCAL_TOOLS:
        return annotations_cls(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
    if name in _EXTERNAL_VISION_TOOLS:
        return annotations_cls(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
    return None


TOOL_FUNCTIONS = (
    gedcom_query,
    gedcom_audit,
    gedcom_check,
    index_check,
    convert_republican_date,
    enhance_crop,
    vision_screen,
    vision_transcribe,
    budget_status,
    registry_log,
    hitl_status,
    matchid_search,
    archive_policy,
    claims_summary,
    claims_record,
    search_links,
    desk_enqueue,
    desk_inbox,
    desk_update,
    phase2_plan,
    phase2_apply,
)


def build_server() -> Any:
    """Build FastMCP lazily, with an actionable missing-extra error."""

    try:
        from fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError("Install stemma[mcp] to run the Stemma MCP server") from exc
    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        ToolAnnotations = None  # type: ignore[assignment]
    try:
        server = FastMCP("stemma", show_banner=False)
    except TypeError:
        server = FastMCP("stemma")
    for function in TOOL_FUNCTIONS:
        annotations = _tool_annotations(function.__name__, ToolAnnotations)
        registered = False
        if annotations is not None:
            try:
                server.tool(annotations=annotations)(_wrap_tool(function))
                registered = True
            except TypeError:
                registered = False
        if not registered:
            server.tool()(_wrap_tool(function))
    return server


def main() -> int:
    """Run stdio MCP, or print a clean installation instruction."""

    try:
        server = build_server()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        server.run(transport="stdio", show_banner=False)
    except TypeError:
        server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "TOOL_FUNCTIONS",
    "_structured_error",
    "_wrap_tool",
    "archive_policy",
    "budget_status",
    "build_server",
    "claims_record",
    "claims_summary",
    "convert_republican_date",
    "desk_enqueue",
    "desk_inbox",
    "desk_update",
    "enhance_crop",
    "gedcom_audit",
    "gedcom_check",
    "gedcom_query",
    "hitl_status",
    "index_check",
    "main",
    "matchid_search",
    "phase2_apply",
    "phase2_plan",
    "registry_log",
    "search_links",
    "vision_screen",
    "vision_transcribe",
]
