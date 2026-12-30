"""Command-line interface with deliberately lazy optional imports."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any


def _add_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", dest="root_override", default=argparse.SUPPRESS, help="Repository root")


def _add_desk_access_flags(parser: argparse.ArgumentParser) -> None:
    """Opt-in LAN / no-ticket controls for ``desk open`` and ``desk demo``."""

    parser.add_argument("--host", default=None, help="Bind host (default: cfg.desk.host or 127.0.0.1)")
    parser.add_argument("--no-ticket", action="store_true", help="Disable ticket authentication (auth=none)")
    parser.add_argument(
        "--allow-host",
        action="append",
        default=None,
        metavar="HOST",
        help="Extra hostname (no port) allowed in Host/Origin (repeatable)",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Shorthand for --host 0.0.0.0 --no-ticket (warns: no authentication on the LAN)",
    )


def _desk_access_args(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve --lan / --host / --no-ticket / --allow-host into desk_server kwargs.

    ``None`` values mean "not passed" so cfg.desk defaults apply downstream.
    """

    host = args.host or ("0.0.0.0" if args.lan else None)
    auth = "none" if (args.no_ticket or args.lan) else None
    return {"host": host, "auth": auth, "allowed_hosts": args.allow_host}


def _parse_bbox(text: str) -> list[float]:
    """Parse a ``X,Y,W,H`` bbox argument into four floats."""

    parts = [part.strip() for part in str(text).split(",")]
    if len(parts) != 4:
        raise ValueError(f"bbox must be X,Y,W,H (4 comma-separated numbers), got {text!r}")
    try:
        return [float(part) for part in parts]
    except ValueError as exc:
        raise ValueError(f"bbox values must be numbers, got {text!r}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stemma", description="Stemma genealogy research framework")
    parser.add_argument("--root", default=None, help="Repository root (or set STEMMA_REPO_ROOT)")
    parser.add_argument("--version", action="version", version="stemma 0.2.0")
    subcommands = parser.add_subparsers(dest="command", required=True)

    init = subcommands.add_parser("init", help="Create a synthetic-safe repository scaffold")
    init.add_argument("directory", nargs="?", help="Destination directory")
    init.add_argument("--force", action="store_true", help="Overwrite existing template files")
    _add_root(init)

    check = subcommands.add_parser("gedcom-check", help="Validate a GEDCOM file")
    check.add_argument("path", nargs="?")
    check.add_argument("--source-index")
    check.add_argument("--audit", action="store_true", help="Include biological audit")
    _add_root(check)

    diff = subcommands.add_parser("gedcom-diff", help="Semantically diff two GEDCOM files")
    diff.add_argument("before")
    diff.add_argument("after")
    _add_root(diff)

    lint_stale = subcommands.add_parser("lint-stale", help="Find stale uncertainty notes (read-only)")
    lint_stale.add_argument("path", nargs="?")
    _add_root(lint_stale)

    stats = subcommands.add_parser("stats", help="Print read-only tree statistics")
    stats.add_argument("path", nargs="?")
    _add_root(stats)

    index = subcommands.add_parser("index-check", help="Strictly check sources/INDEX.yaml")
    index.add_argument("path", nargs="?")
    index.add_argument("--tombstones")
    index.add_argument("--include-entries", action="store_true", help="Include the full entries array")
    _add_root(index)

    tombstones = subcommands.add_parser("index-init-tombstones", help="Append baseline source tombstones")
    tombstones.add_argument("path", nargs="?")
    tombstones.add_argument("--tombstones")
    _add_root(tombstones)

    registry = subcommands.add_parser("registry", help="Query or append the purged-register registry")
    registry_sub = registry.add_subparsers(dest="registry_command", required=True)
    registry_query = registry_sub.add_parser("query")
    registry_query.add_argument("text", nargs="?", default="")
    registry_query.add_argument("--portal")
    registry_query.add_argument("--status")
    _add_root(registry_query)
    registry_add = registry_sub.add_parser("add")
    registry_add.add_argument("--entry", help="JSON object")
    registry_add.add_argument("--file", help="JSON file containing an object")
    registry_add.add_argument("--id")
    registry_add.add_argument("--portal")
    registry_add.add_argument("--status")
    registry_add.add_argument("--screened-by")
    registry_add.add_argument("--verified-empty", action="store_true")
    registry_add.add_argument("--collection")
    registry_add.add_argument("--reference")
    registry_add.add_argument("--query", help="positive_control.query")
    registry_add.add_argument("--matched", help="positive_control.matched")
    registry_add.add_argument("--positive-control", help="JSON object for the positive_control mapping")
    registry_add.add_argument("--evidence-ref", help="positive_control.evidence_ref")
    registry_add.add_argument("--refusal-kind")
    registry_add.add_argument("--result")
    registry_add.add_argument("--search-capability")
    _add_root(registry_add)

    date = subcommands.add_parser("date", help="Convert a French Republican date")
    date.add_argument("date_str")
    date.add_argument("--direction", choices=("to_gregorian", "to_republican"), default="to_gregorian")
    _add_root(date)

    budget = subcommands.add_parser("budget", help="Manage the human-controlled vision budget")
    budget_sub = budget.add_subparsers(dest="budget_command", required=True)
    budget_init = budget_sub.add_parser("init")
    budget_init.add_argument("--screen", type=int)
    budget_init.add_argument("--transcribe", type=int)
    budget_init.add_argument("--carbon", type=int)
    budget_init.add_argument("--force", action="store_true")
    _add_root(budget_init)
    budget_status = budget_sub.add_parser("status")
    _add_root(budget_status)
    budget_extend = budget_sub.add_parser("extend")
    budget_extend.add_argument("--reason", required=True)
    budget_extend.add_argument("--screen", type=int, default=0)
    budget_extend.add_argument("--transcribe", type=int, default=0)
    budget_extend.add_argument("--carbon", type=int, default=0)
    _add_root(budget_extend)

    hitl = subcommands.add_parser("hitl", help="Inspect or resolve human-in-the-loop pauses")
    hitl_sub = hitl.add_subparsers(dest="hitl_command", required=True)
    hitl_status = hitl_sub.add_parser("status")
    hitl_status.add_argument("--portal")
    _add_root(hitl_status)
    hitl_resolve = hitl_sub.add_parser("resolve")
    hitl_resolve.add_argument("pause_id_or_portal")
    hitl_resolve.add_argument("--allowed-continuation", required=True)
    hitl_resolve.add_argument("--note", default="")
    _add_root(hitl_resolve)

    arbitration = subcommands.add_parser("arbitration", help="Manage append-only reading arbitration")
    arbitration_sub = arbitration.add_subparsers(dest="arbitration_command", required=True)
    arbitration_list = arbitration_sub.add_parser("list")
    arbitration_list.add_argument("--status", choices=("open", "resolved"))
    _add_root(arbitration_list)
    arbitration_add = arbitration_sub.add_parser("add")
    arbitration_add.add_argument("entry_id")
    arbitration_add.add_argument("field")
    arbitration_add.add_argument("question")
    arbitration_add.add_argument("--reading", action="append", required=True)
    arbitration_add.add_argument("--crop", action="append", default=[])
    arbitration_add.add_argument("--gedcom-consequence", default="")
    arbitration_add.add_argument("--reference")
    _add_root(arbitration_add)
    arbitration_resolve = arbitration_sub.add_parser("resolve")
    arbitration_resolve.add_argument("entry_id")
    arbitration_resolve.add_argument("decision")
    arbitration_resolve.add_argument("reference")
    arbitration_resolve.add_argument("--note", default="")
    _add_root(arbitration_resolve)
    arbitration_example = arbitration_sub.add_parser("add-example", help="Append a handwriting example to an entry")
    arbitration_example.add_argument("entry_id")
    arbitration_example.add_argument("--label", required=True)
    arbitration_example.add_argument("--image-path", required=True)
    arbitration_example.add_argument("--bbox", help="X,Y,W,H (normalized 0..1 or pixel)")
    arbitration_example.add_argument("--note", default="")
    _add_root(arbitration_example)

    phase2 = subcommands.add_parser("phase2", help="Plan or apply a guarded phase-2 manifest")
    phase2_sub = phase2.add_subparsers(dest="phase2_command", required=True)
    phase2_plan = phase2_sub.add_parser("plan")
    phase2_plan.add_argument("--output")
    _add_root(phase2_plan)
    phase2_apply = phase2_sub.add_parser("apply")
    phase2_apply.add_argument("--manifest")
    phase2_apply.add_argument("--no-dry-run", action="store_true")
    phase2_apply.add_argument("--no-atomic", action="store_true")
    _add_root(phase2_apply)

    audit = subcommands.add_parser("audit-staged", help="Audit explicit Git staged paths")
    audit.add_argument("--path", action="append", dest="paths")
    _add_root(audit)

    sas = subcommands.add_parser("sas", help="Staging-only storage actions")
    sas_sub = sas.add_subparsers(dest="sas_command", required=True)
    purge = sas_sub.add_parser("purge")
    purge.add_argument("--no-dry-run", action="store_true")
    purge.add_argument("--allow", action="append", dest="allowlist")
    purge.add_argument("--verify-index", action="store_true")
    _add_root(purge)

    mcp = subcommands.add_parser("mcp", help="Run the FastMCP stdio server")
    _add_root(mcp)

    archive_policy = subcommands.add_parser("archive-policy", help="Classify a portal host against the archive policy")
    archive_policy.add_argument("url_or_host")
    _add_root(archive_policy)

    search_links = subcommands.add_parser("search-links", help="Build pre-filled human search links (no network)")
    search_links.add_argument("--surname", required=True)
    search_links.add_argument("--given", default="")
    search_links.add_argument("--year-from", type=int, default=None)
    search_links.add_argument("--year-to", type=int, default=None)
    search_links.add_argument("--place", default="")
    search_links.add_argument("--site", action="append", default=None, help="Restrict to this site key (repeatable)")
    search_links.add_argument(
        "--disable-site", action="append", default=None, help="Exclude this site key (repeatable)"
    )
    _add_root(search_links)

    reading = subcommands.add_parser("reading", help="Reading quality assurance (order, diff, benchmark)")
    reading_sub = reading.add_subparsers(dest="reading_command", required=True)
    reading_order = reading_sub.add_parser("order", help="Check register entry ordering (accepts - for stdin)")
    reading_order.add_argument("file")
    _add_root(reading_order)
    reading_changes = reading_sub.add_parser("changes", help="Diff two readings, flagging protected-token changes")
    reading_changes.add_argument("before")
    reading_changes.add_argument("after")
    reading_changes.add_argument("--lang", choices=("fr", "de", "en", "nl"), default="fr")
    reading_changes.add_argument("--check-capitals", dest="check_capitals", action="store_true", default=None)
    reading_changes.add_argument("--no-capitals", dest="check_capitals", action="store_false")
    _add_root(reading_changes)
    reading_benchmark = reading_sub.add_parser("benchmark", help="Blind-reader paleography benchmark")
    benchmark_sub = reading_benchmark.add_subparsers(dest="benchmark_command", required=True)
    benchmark_build = benchmark_sub.add_parser("build")
    benchmark_build.add_argument("--input", default=None, help="JSON file with benchmark items")
    _add_root(benchmark_build)
    benchmark_sheet = benchmark_sub.add_parser("sheet")
    benchmark_sheet.add_argument("--out", required=True, help="Output directory for the blind sheet")
    _add_root(benchmark_sheet)
    benchmark_score = benchmark_sub.add_parser("score")
    benchmark_score.add_argument("answers")
    benchmark_score.add_argument("--reader", required=True)
    benchmark_score.add_argument("--ignore-accents", action="store_true")
    _add_root(benchmark_score)
    benchmark_qualify = benchmark_sub.add_parser("qualify")
    benchmark_qualify.add_argument("answers")
    benchmark_qualify.add_argument("--reader", required=True)
    benchmark_qualify.add_argument("--ignore-accents", action="store_true")
    _add_root(benchmark_qualify)
    benchmark_runs = benchmark_sub.add_parser("runs")
    _add_root(benchmark_runs)

    iiif_annotate = subcommands.add_parser("iiif-annotate", help="Build a W3C word annotation on a IIIF service")
    iiif_annotate.add_argument("--service", required=True, help="IIIF Image API service URL")
    iiif_annotate.add_argument("--box", required=True, help="Percent box: x,y,w,h (floats 0..100)")
    iiif_annotate.add_argument("--reading", required=True)
    iiif_annotate.add_argument("--status", default="tentative")
    iiif_annotate.add_argument("--source-sha256", default=None)
    iiif_annotate.add_argument("--crop-sha256", default=None)
    iiif_annotate.add_argument("--entry-id", default=None)
    _add_root(iiif_annotate)

    claims = subcommands.add_parser("claims", help="Event-sourced genealogy claims with verifiable evidence")
    claims_sub = claims.add_subparsers(dest="claims_command", required=True)
    claims_add = claims_sub.add_parser("add")
    claims_add.add_argument("statement")
    claims_add.add_argument("--kind", required=True)
    claims_add.add_argument("--generation", type=int, default=None)
    claims_add.add_argument("--source-id", required=True)
    claims_add.add_argument("--quote", action="append", required=True)
    claims_add.add_argument("--text-path", required=True)
    claims_add.add_argument("--origin", required=True)
    claims_add.add_argument("--independence-group", default=None)
    claims_add.add_argument("--one-origin-because", default="")
    claims_add.add_argument("--max-gap-chars", type=int, default=None)
    _add_root(claims_add)
    claims_add_source = claims_sub.add_parser("add-source")
    claims_add_source.add_argument("claim_id")
    claims_add_source.add_argument("--source-id", required=True)
    claims_add_source.add_argument("--quote", action="append", required=True)
    claims_add_source.add_argument("--text-path", required=True)
    claims_add_source.add_argument("--origin", required=True)
    claims_add_source.add_argument("--independence-group", default=None)
    claims_add_source.add_argument("--supersedes-source-id", default=None)
    claims_add_source.add_argument("--max-gap-chars", type=int, default=None)
    _add_root(claims_add_source)
    claims_check = claims_sub.add_parser("check")
    claims_check.add_argument("--claim-id", default=None)
    _add_root(claims_check)
    claims_set = claims_sub.add_parser("set")
    claims_set.add_argument("claim_id")
    claims_set.add_argument("status", choices=("open", "proved", "refuted"))
    claims_set.add_argument("--reason", default="")
    claims_set.add_argument("--one-origin-because", default="")
    _add_root(claims_set)
    claims_review = claims_sub.add_parser("review")
    claims_review.add_argument("claim_id")
    claims_review.add_argument("--reviewer", required=True)
    claims_review.add_argument("--kind", required=True, choices=("human", "ai", "peer"))
    claims_review.add_argument("--verdict", required=True)
    claims_review.add_argument("--note", default="")
    _add_root(claims_review)
    claims_summary = claims_sub.add_parser("summary")
    _add_root(claims_summary)

    identity = subcommands.add_parser("identity", help="Archive-tuned identity resolution scoring")
    identity_sub = identity.add_subparsers(dest="identity_command", required=True)
    identity_score = identity_sub.add_parser("score")
    identity_score.add_argument("record_a")
    identity_score.add_argument("record_b")
    _add_root(identity_score)
    identity_rank = identity_sub.add_parser("rank")
    identity_rank.add_argument("target")
    identity_rank.add_argument("candidates")
    _add_root(identity_rank)

    text_check = subcommands.add_parser("text-check", help="Audit external text for invisible/bidi/encoded chars")
    text_check.add_argument("file", help="File to inspect, or - for stdin")
    text_check.add_argument("--json", action="store_true", help="Print the full JSON report")
    _add_root(text_check)

    gedcom_redact = subcommands.add_parser("gedcom-redact", help="Redact living people from a GEDCOM export")
    gedcom_redact.add_argument("input")
    gedcom_redact.add_argument("--output", required=True)
    gedcom_redact.add_argument("--root-xref", default=None)
    gedcom_redact.add_argument("--direction", choices=("ancestors", "descendants", "both"), default=None)
    gedcom_redact.add_argument("--max-generations", type=int, default=None)
    gedcom_redact.add_argument("--living-cutoff-years", type=int, default=None)
    gedcom_redact.add_argument("--today", default=None, help="Reference date YYYY-MM-DD")
    _add_root(gedcom_redact)

    living = subcommands.add_parser("living", help="Living-person privacy guards (registry, scan, allowlist)")
    living_sub = living.add_subparsers(dest="living_command", required=True)
    living_from_tree = living_sub.add_parser("from-tree")
    living_from_tree.add_argument("gedcom_path", nargs="?", default=None)
    living_from_tree.add_argument("--write", action="store_true")
    living_from_tree.add_argument("--living-cutoff-years", type=int, default=None)
    living_from_tree.add_argument("--today", default=None, help="Reference date YYYY-MM-DD")
    _add_root(living_from_tree)
    living_scan = living_sub.add_parser("scan")
    living_scan.add_argument("paths", nargs="*", default=None)
    living_scan.add_argument("--include-initials", action="store_true")
    living_scan.add_argument("--show", action="store_true")
    _add_root(living_scan)
    living_allow = living_sub.add_parser("allow")
    living_allow.add_argument("path")
    living_allow.add_argument("--snippet-hash", required=True)
    living_allow.add_argument("--masked-match", required=True)
    living_allow.add_argument("--reason", required=True)
    _add_root(living_allow)

    desk = subcommands.add_parser("desk", help="Human desk: unified queue for human/agent handoff")
    desk_sub = desk.add_subparsers(dest="desk_command", required=True)

    desk_ask = desk_sub.add_parser("ask", help="Enqueue a human search or outreach (letter/visit)")
    desk_ask.add_argument("--site", required=True)
    desk_ask.add_argument("--task", choices=("search", "letter", "visit"), default="search")
    desk_ask.add_argument("--surname", default="")
    desk_ask.add_argument("--given", default="")
    desk_ask.add_argument("--year-from", type=int, default=None)
    desk_ask.add_argument("--year-to", type=int, default=None)
    desk_ask.add_argument("--place", default="")
    desk_ask.add_argument("--words", default="")
    desk_ask.add_argument("--title", default="")
    desk_ask.add_argument("--why", default="")
    desk_ask.add_argument("--more", default="")
    desk_ask.add_argument("--branch", default="")
    desk_ask.add_argument("--priority", type=int, choices=(1, 2, 3), default=2)
    desk_ask.add_argument("--human-because", default="")
    desk_ask.add_argument("--again", action="store_true", help="Enqueue even when an identical item exists")
    desk_ask.add_argument("--who", default="agent")
    _add_root(desk_ask)

    desk_decide = desk_sub.add_parser("decide", help="Enqueue a human decision with 2..8 options")
    desk_decide.add_argument("--title", required=True)
    desk_decide.add_argument("--option", action="append", required=True, help="Label|Detail (repeatable, 2..8)")
    desk_decide.add_argument("--why", default="")
    desk_decide.add_argument("--more", default="")
    desk_decide.add_argument("--branch", default="")
    desk_decide.add_argument("--priority", type=int, choices=(1, 2, 3), default=2)
    desk_decide.add_argument("--no-other", action="store_true", help="Forbid the 'other' choice")
    desk_decide.add_argument("--who", default="agent")
    _add_root(desk_decide)

    desk_build = desk_sub.add_parser("build", help="Build one validated search query (no enqueue)")
    desk_build.add_argument("--site", required=True)
    desk_build.add_argument("--surname", default="")
    desk_build.add_argument("--given", default="")
    desk_build.add_argument("--year-from", type=int, default=None)
    desk_build.add_argument("--year-to", type=int, default=None)
    desk_build.add_argument("--place", default="")
    desk_build.add_argument("--words", default="")
    _add_root(desk_build)

    desk_sites = desk_sub.add_parser("sites", help="List built-in + custom search sites")
    _add_root(desk_sites)

    desk_inbox = desk_sub.add_parser("inbox", help="Human inbox views over desk.db + live JSONL logs")
    desk_inbox.add_argument("--view", choices=("summary", "inbox", "open", "handoff"), default="inbox")
    desk_inbox.add_argument("--who", default="")
    desk_inbox.add_argument("--since", default=None, help="ISO timestamp filter for resolved entries")
    _add_root(desk_inbox)

    desk_list = desk_sub.add_parser("list", help="List desk items")
    desk_list.add_argument("--status", choices=("open", "answered", "parked", "closed"), default=None)
    desk_list.add_argument("--kind", choices=("search", "outreach", "decision", "lead"), default=None)
    desk_list.add_argument("--branch", default=None)
    desk_list.add_argument("--limit", type=int, default=100)
    _add_root(desk_list)

    desk_take = desk_sub.add_parser("take", help="Claim an item for a human")
    desk_take.add_argument("item_id")
    desk_take.add_argument("--who", default="human")
    _add_root(desk_take)

    desk_reply = desk_sub.add_parser("reply", help="Append a human reply; --ask reopens the item")
    desk_reply.add_argument("item_id")
    desk_reply.add_argument("text")
    desk_reply.add_argument("--ask", action="store_true", help="Reopen the item (ask again)")
    desk_reply.add_argument("--who", default="human")
    _add_root(desk_reply)

    desk_close = desk_sub.add_parser("close", help="Close an item with a mandatory note")
    desk_close.add_argument("item_id")
    desk_close.add_argument("text")
    desk_close.add_argument("--who", default="human")
    _add_root(desk_close)

    desk_park = desk_sub.add_parser("park", help="Park an item")
    desk_park.add_argument("item_id")
    desk_park.add_argument("--reason", default="")
    desk_park.add_argument("--until", default=None, help="ISO timestamp")
    desk_park.add_argument("--who", default="human")
    _add_root(desk_park)

    desk_unpark = desk_sub.add_parser("unpark", help="Return a parked item to the open queue")
    desk_unpark.add_argument("item_id")
    desk_unpark.add_argument("--who", default="human")
    _add_root(desk_unpark)

    desk_clean = desk_sub.add_parser("clean", help="Manually clean attachment files (dry-run by default)")
    desk_clean.add_argument("--older-than", type=int, default=None, dest="older_than")
    desk_clean.add_argument("--no-dry-run", action="store_true", help="Actually delete (default: dry-run)")
    _add_root(desk_clean)

    desk_open = desk_sub.add_parser("open", help="Open the Human Desk in a browser (loopback HTTP/SSE server)")
    desk_open.add_argument("--port", type=int, default=None, help="Port (default: cfg.desk.port or 8865)")
    desk_open.add_argument("--no-browser", action="store_true", help="Print the URL without opening a browser")
    desk_open.add_argument("--background", action="store_true", help="Detach the server and return immediately")
    _add_desk_access_flags(desk_open)
    _add_root(desk_open)

    desk_stop = desk_sub.add_parser("stop", help="Stop a running Human Desk server")
    _add_root(desk_stop)

    desk_watch = desk_sub.add_parser("watch", help="Watch desk state for changes (JSON lines out)")
    desk_watch.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    desk_watch.add_argument("--interval", type=float, default=1.5, help="Poll interval in seconds (default 1.5)")
    _add_root(desk_watch)

    desk_demo = desk_sub.add_parser("demo", help="Run the Human Desk with synthetic demo data")
    desk_demo.add_argument("--port", type=int, default=None)
    desk_demo.add_argument("--no-browser", action="store_true")
    _add_desk_access_flags(desk_demo)
    _add_root(desk_demo)

    desk_export = desk_sub.add_parser("export", help="Export a self-contained offline HTML answer sheet")
    desk_export.add_argument("--out", required=True, help="Output HTML path")
    _add_root(desk_export)

    desk_import = desk_sub.add_parser("import", help="Import offline answers (reponses.json); '-' reads stdin")
    desk_import.add_argument("file", help="reponses.json path, or '-' for stdin")
    _add_root(desk_import)

    desk_service = desk_sub.add_parser("service", help="Manage a systemd --user service for the Human Desk")
    desk_service_sub = desk_service.add_subparsers(dest="service_command", required=True)
    desk_service_install = desk_service_sub.add_parser("install", help="Install the user unit file")
    desk_service_install.add_argument("--name", default="stemma-desk", help="Unit name (default: stemma-desk)")
    desk_service_install.add_argument("--port", type=int, default=None, help="Port (default: cfg.desk.port or 8865)")
    desk_service_install.add_argument("--enable", action="store_true", help="Run daemon-reload + enable --now")
    desk_service_install.add_argument("--dry-run", action="store_true", help="Print the unit without writing")
    _add_desk_access_flags(desk_service_install)
    _add_root(desk_service_install)
    desk_service_status = desk_service_sub.add_parser("status", help="Show systemctl --user status (read-only)")
    desk_service_status.add_argument("--name", default="stemma-desk", help="Unit name (default: stemma-desk)")
    _add_root(desk_service_status)
    desk_service_uninstall = desk_service_sub.add_parser("uninstall", help="Disable + remove the user unit")
    desk_service_uninstall.add_argument("--name", default="stemma-desk", help="Unit name (default: stemma-desk)")
    desk_service_uninstall.add_argument("--dry-run", action="store_true", help="Report without removing")
    _add_root(desk_service_uninstall)
    return parser


def _root(args: argparse.Namespace) -> str | None:
    return getattr(args, "root_override", None) or getattr(args, "root", None)


def _config(args: argparse.Namespace) -> Any:
    from .config import StemmaConfig

    return StemmaConfig.load(_root(args), required=False)


def _read_text_source(value: str) -> str:
    """Read UTF-8 text from a file path, or from stdin when *value* is ``-``."""

    if value == "-":
        return sys.stdin.read()
    return Path(value).read_text(encoding="utf-8")


def _parse_today(value: str | None) -> Any:
    """Parse a ``YYYY-MM-DD`` reference date; ``None`` keeps the caller default."""

    if value is None:
        return None
    from datetime import date

    return date.fromisoformat(value)


def _living_cutoff(args: argparse.Namespace, cfg: Any) -> int:
    if args.living_cutoff_years is not None:
        return int(args.living_cutoff_years)
    return int(cfg.gedcom.get("living_cutoff_years", 110))


def _load_json_mapping(path: str, label: str) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object: {path}")
    return value


def _parse_box(value: str) -> list[float]:
    """Parse a ``x,y,w,h`` percent box into four floats."""

    try:
        parts = [float(part) for part in str(value).split(",")]
    except ValueError as exc:
        raise ValueError("--box must be four comma-separated numbers: x,y,w,h") from exc
    if len(parts) != 4:
        raise ValueError("--box must be four comma-separated numbers: x,y,w,h")
    return parts


def _parse_desk_option(value: str) -> dict[str, str]:
    """Parse one ``Label|Detail`` decision option."""

    label, separator, detail = str(value).partition("|")
    label = label.strip()
    if not label:
        raise ValueError("--option requires a non-empty label (Label|Detail)")
    return {"label": label, "detail": detail.strip() if separator else ""}


def _default_scan_paths(cfg: Any) -> list[str]:
    """Default `living scan` scope: every repo file except .git and state/."""

    root = cfg.root.resolve()
    state = cfg.state_path.resolve()
    paths: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or resolved.is_relative_to(state):
            continue
        relative = resolved.relative_to(root)
        if ".git" in relative.parts:
            continue
        paths.append(relative.as_posix())
    return paths


def _print(value: Any) -> None:
    def default(item: Any) -> Any:
        if isinstance(item, Path):
            return str(item)
        if hasattr(item, "to_dict"):
            return item.to_dict()
        return str(item)

    print(json.dumps(value, ensure_ascii=False, indent=2, default=default))


def _template_root() -> Path:
    package = Path(__file__).resolve().parent
    candidates = (package / "_template", package.parent / "template", Path.cwd() / "template")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError("Stemma template directory was not found; reinstall the package")


def _init(args: argparse.Namespace) -> dict[str, Any]:
    destination = Path(_root(args) or args.directory or Path.cwd()).expanduser().resolve()
    source = _template_root()
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for item in sorted(source.rglob("*")):
        relative = item.relative_to(source)
        if item.is_dir():
            (destination / relative).mkdir(parents=True, exist_ok=True)
            continue
        name = relative.name[:-5] if relative.name.endswith(".tmpl") else relative.name
        target_relative = relative.with_name(name)
        target = destination / target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not args.force:
            raise FileExistsError(f"Refusing to overwrite existing file: {target}")
        shutil.copyfile(item, target)
        shutil.copymode(item, target)
        if target_relative.as_posix() == "hooks/pre-commit":
            target.chmod(0o755)
        copied.append(target_relative.as_posix())
    return {"root": str(destination), "created": copied, "count": len(copied)}


def _registry_entry(args: argparse.Namespace) -> dict[str, Any]:
    if args.entry and args.file:
        raise ValueError("Use only one of --entry and --file")
    if args.file:
        value = json.loads(Path(args.file).read_text(encoding="utf-8"))
    elif args.entry:
        value = json.loads(args.entry)
    else:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Registry entry must be a JSON object")
    fields = (
        ("id", args.id),
        ("portal", args.portal),
        ("status", args.status),
        ("screened_by", args.screened_by),
        ("collection", args.collection),
        ("reference", args.reference),
        ("refusal_kind", args.refusal_kind),
        ("result", args.result),
        ("search_capability", args.search_capability),
    )
    for key, argument in fields:
        if argument is not None:
            value[key] = argument
    control: dict[str, Any] = {}
    if args.positive_control is not None:
        parsed = json.loads(args.positive_control) if isinstance(args.positive_control, str) else args.positive_control
        if not isinstance(parsed, dict):
            raise ValueError("--positive-control must be a JSON object")
        control.update(parsed)
    for key, argument in (
        ("query", args.query),
        ("matched", args.matched),
        ("evidence_ref", args.evidence_ref),
    ):
        if argument is not None:
            control[key] = argument
    if control:
        value["positive_control"] = control
    if args.verified_empty:
        value["verified_empty"] = True
    return value


def _desk_watch(cfg: Any, *, once: bool, interval: float) -> dict[str, Any]:
    """Poll desk state; print JSON lines whenever event_seq or JSONL stamps advance."""

    import time

    from . import desk_store
    from .desk_server import _file_stamp

    state_dir = cfg.state_path.resolve()

    def snapshot() -> dict[str, Any]:
        return {
            "event_seq": desk_store.latest_event_seq(config=cfg),
            "hitl": _file_stamp(state_dir / "hitl_pauses.jsonl"),
            "arb": _file_stamp(state_dir / "arbitration.jsonl"),
        }

    last = snapshot()
    print(json.dumps(last, ensure_ascii=False))
    if once:
        return last
    try:
        while True:
            time.sleep(max(0.1, interval))
            current = snapshot()
            if current != last:
                last = current
                print(json.dumps(current, ensure_ascii=False), flush=True)
    except KeyboardInterrupt:
        pass
    return last


_PHASE2_CONFIRM_ANSWERS = frozenset({"y", "yes", "o", "oui"})


def _phase2_apply_confirmed(cfg: Any, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Non-dry-run ``phase2 apply``: direct in phase 2, TTY confirmation, else refuse.

    - ``STEMMA_PHASE=2``: run directly (CI/scripts stay 100% compatible).
    - Interactive TTY: print the plan summary and ask for explicit confirmation.
    - Otherwise: refuse with the existing ``apply_phase2`` error message.
    """

    from .config import RepoGuard
    from .phase2 import apply_phase2, plan_phase2

    if RepoGuard.active_phase() == 2:
        return apply_phase2(cfg, args.manifest, dry_run=False, atomic=not args.no_atomic), 0
    if not sys.stdin.isatty():
        # No TTY and not phase 2: apply_phase2 raises the existing Phase2Error.
        return apply_phase2(cfg, args.manifest, dry_run=False, atomic=not args.no_atomic), 0
    if args.manifest:
        plan = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    else:
        plan = plan_phase2(cfg)
    files = plan.get("files", []) if isinstance(plan, dict) else []
    for file in files:
        if isinstance(file, dict):
            print(f"  {file.get('destination', '?')}  {str(file.get('sha256', ''))[:12]}")
    for warning in plan.get("warnings", []) or []:
        print(f"  warning: {warning}")
    try:
        answer = input(f"Apply these {len(files)} changes? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().casefold() not in _PHASE2_CONFIRM_ANSWERS:
        return {"aborted": True, "applied": [], "file_count": 0}, 0
    result = apply_phase2(cfg, args.manifest, dry_run=False, atomic=not args.no_atomic, _authorized_by="cli_tty")
    return result, 0


def _dispatch(args: argparse.Namespace) -> tuple[Any, int]:
    command = args.command
    if command == "init":
        return _init(args), 0
    if command == "gedcom-check":
        from .gedcom_model import parse_gedcom

        cfg = _config(args)
        path = Path(args.path) if args.path else cfg.gedcom_path
        document = parse_gedcom(
            path,
            enforce_lf=bool(cfg.gedcom.get("enforce_lf", True)),
            forbid_bom=bool(cfg.gedcom.get("forbid_bom", True)),
            source_index=args.source_index or (cfg.index_path if cfg.index_path.is_file() else None),
        )
        report = document.audit(cfg.gedcom) if args.audit else document.check()
        return dict(report), 0 if report.valid else 1
    if command == "gedcom-diff":
        from .gedcom_model import semantic_diff

        return semantic_diff(Path(args.before), Path(args.after)), 0
    if command == "lint-stale":
        from .gedcom_model import lint_stale, parse_gedcom

        cfg = _config(args)
        path = Path(args.path) if args.path else cfg.gedcom_path
        issues = lint_stale(parse_gedcom(path))
        return {"stale_count": len(issues), "issues": [issue.to_dict() for issue in issues]}, 0
    if command == "stats":
        from .gedcom_model import parse_gedcom, stats

        cfg = _config(args)
        path = Path(args.path) if args.path else cfg.gedcom_path
        return stats(parse_gedcom(path)), 0
    if command == "index-check":
        from .index_check import check_index

        cfg = _config(args)
        path = Path(args.path) if args.path else cfg.index_path
        tombstones = Path(args.tombstones) if args.tombstones else cfg.state_path / "src_tombstones.jsonl"
        report = check_index(path, sources_root=cfg.sources_path, tombstones_path=tombstones)
        output = dict(report)
        if not args.include_entries:
            output.pop("entries", None)
        return output, 0 if report.valid else 1
    if command == "index-init-tombstones":
        from .index_check import init_tombstones

        cfg = _config(args)
        path = Path(args.path) if args.path else cfg.index_path
        tombstones = Path(args.tombstones) if args.tombstones else cfg.state_path / "src_tombstones.jsonl"
        return init_tombstones(path, tombstones), 0
    if command == "registry":
        if args.registry_command == "query":
            from .registry import query_registry

            return query_registry(args.text, config=_config(args), portal=args.portal, status=args.status), 0
        from .registry import add_registry_entry

        return add_registry_entry(_registry_entry(args), config=_config(args)), 0
    if command == "date":
        from .dates import convert_republican_date

        return convert_republican_date(args.date_str, args.direction), 0
    if command == "budget":
        from .vision_budget import budget_status, extend_budget, init_budget

        cfg = _config(args)
        if args.budget_command == "status":
            return budget_status(cfg), 0
        if args.budget_command == "init":
            requested = (("screen", args.screen), ("transcribe", args.transcribe), ("carbon", args.carbon))
            ceilings = {key: value for key, value in requested if value is not None}
            return init_budget(cfg, ceilings=ceilings, force=args.force), 0
        increments = {"screen": args.screen, "transcribe": args.transcribe, "carbon": args.carbon}
        return extend_budget(cfg, args.reason, increments=increments), 0
    if command == "hitl":
        from .hitl import get_active_pauses, hitl_status, resolve_pause

        cfg = _config(args)
        if args.hitl_command == "status":
            if args.portal:
                return get_active_pauses(args.portal, config=cfg), 0
            return hitl_status(cfg), 0
        return resolve_pause(args.pause_id_or_portal, args.allowed_continuation, args.note, config=cfg), 0
    if command == "arbitration":
        from .arbitration import add_entry, add_example, list_entries, resolve_entry

        cfg = _config(args)
        if args.arbitration_command == "list":
            return list_entries(cfg, status=args.status), 0
        if args.arbitration_command == "add":
            return add_entry(
                args.entry_id,
                args.field,
                args.question,
                args.reading,
                args.crop,
                args.gedcom_consequence,
                config=cfg,
                reference=args.reference,
            ), 0
        if args.arbitration_command == "add-example":
            bbox = _parse_bbox(args.bbox) if args.bbox else None
            return add_example(
                args.entry_id,
                args.label,
                args.image_path,
                bbox=bbox,
                note=args.note,
                config=cfg,
            ), 0
        return resolve_entry(args.entry_id, args.decision, args.reference, note=args.note, config=cfg), 0
    if command == "phase2":
        from .phase2 import apply_phase2, plan_phase2

        cfg = _config(args)
        if args.phase2_command == "plan":
            manifest = plan_phase2(cfg)
            if args.output:
                from .state_io import atomic_write_json

                atomic_write_json(args.output, manifest)
            return manifest, 0
        if args.no_dry_run:
            return _phase2_apply_confirmed(cfg, args)
        return apply_phase2(cfg, args.manifest, dry_run=True, atomic=not args.no_atomic), 0
    if command == "audit-staged":
        from .phase2 import audit_staged

        report = audit_staged(_config(args), args.paths)
        return report, 0 if report["valid"] else 1
    if command == "sas":
        from .sas import purge_staging

        return purge_staging(
            _config(args),
            dry_run=not args.no_dry_run,
            allowlist_globs=args.allowlist,
            verify_index=args.verify_index,
        ), 0
    if command == "mcp":
        from .server import main as server_main

        return None, server_main()
    if command == "archive-policy":
        from .archive_policy import classify_host

        return classify_host(args.url_or_host, config=_config(args)), 0
    if command == "search-links":
        from .search_links import build_search_links

        return (
            build_search_links(
                args.surname,
                given=args.given,
                year_from=args.year_from,
                year_to=args.year_to,
                place=args.place,
                sites=args.site,
                disabled_sites=args.disable_site,
            ),
            0,
        )
    if command == "reading":
        from .reading_qa import (
            build_benchmark_set,
            check_register_order,
            diff_protected_tokens,
            export_benchmark_sheet,
            list_benchmark_runs,
            qualify_blind_reader,
            score_reading_answers,
        )

        cfg = _config(args)
        if args.reading_command == "order":
            return check_register_order(_read_text_source(args.file)), 0
        if args.reading_command == "changes":
            return (
                diff_protected_tokens(
                    _read_text_source(args.before),
                    _read_text_source(args.after),
                    lang=args.lang,
                    check_capitals=args.check_capitals,
                ),
                0,
            )
        if args.benchmark_command == "build":
            return build_benchmark_set(config=cfg, input_path=args.input), 0
        if args.benchmark_command == "sheet":
            return export_benchmark_sheet(args.out, config=cfg), 0
        if args.benchmark_command == "score":
            return (
                score_reading_answers(
                    args.answers,
                    reader=args.reader,
                    ignore_accents=args.ignore_accents,
                    config=cfg,
                ),
                0,
            )
        if args.benchmark_command == "qualify":
            report = qualify_blind_reader(
                args.answers,
                reader=args.reader,
                ignore_accents=args.ignore_accents,
                config=cfg,
            )
            return report, 0 if report["qualified"] else 1
        return list_benchmark_runs(config=cfg), 0
    if command == "iiif-annotate":
        from .connectors.iiif import build_word_annotation

        return (
            build_word_annotation(
                args.service,
                _parse_box(args.box),
                args.reading,
                status=args.status,
                source_sha256=args.source_sha256,
                crop_sha256=args.crop_sha256,
                entry_id=args.entry_id,
            ),
            0,
        )
    if command == "claims":
        from .claims import (
            DEFAULT_MAX_GAP_CHARS,
            add_review,
            add_source,
            check_claims,
            claims_summary,
            create_claim,
            set_claim_status,
        )

        cfg = _config(args)
        if args.claims_command == "add":
            max_gap = args.max_gap_chars if args.max_gap_chars is not None else DEFAULT_MAX_GAP_CHARS
            return (
                create_claim(
                    args.statement,
                    kind=args.kind,
                    generation=args.generation,
                    source_id=args.source_id,
                    quotes=args.quote,
                    text_path=args.text_path,
                    origin=args.origin,
                    independence_group=args.independence_group,
                    one_origin_because=args.one_origin_because,
                    max_gap_chars=max_gap,
                    config=cfg,
                ),
                0,
            )
        if args.claims_command == "add-source":
            max_gap = args.max_gap_chars if args.max_gap_chars is not None else DEFAULT_MAX_GAP_CHARS
            return (
                add_source(
                    args.claim_id,
                    source_id=args.source_id,
                    quotes=args.quote,
                    text_path=args.text_path,
                    origin=args.origin,
                    independence_group=args.independence_group,
                    supersedes_source_id=args.supersedes_source_id,
                    max_gap_chars=max_gap,
                    config=cfg,
                ),
                0,
            )
        if args.claims_command == "check":
            report = check_claims(config=cfg, claim_id=args.claim_id)
            return report, 0 if report["valid"] else 1
        if args.claims_command == "set":
            return (
                set_claim_status(
                    args.claim_id,
                    args.status,
                    reason=args.reason,
                    one_origin_because=args.one_origin_because,
                    config=cfg,
                ),
                0,
            )
        if args.claims_command == "review":
            return (
                add_review(
                    args.claim_id,
                    reviewer=args.reviewer,
                    kind=args.kind,
                    verdict=args.verdict,
                    note=args.note,
                    config=cfg,
                ),
                0,
            )
        return claims_summary(config=cfg), 0
    if command == "identity":
        from .identity import rank_candidates, score_identity

        if args.identity_command == "score":
            return (
                score_identity(
                    _load_json_mapping(args.record_a, "record_a"),
                    _load_json_mapping(args.record_b, "record_b"),
                ),
                0,
            )
        target = _load_json_mapping(args.target, "target")
        candidates = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
        if not isinstance(candidates, (list, dict)):
            raise ValueError(f"candidates must be a JSON list or object: {args.candidates}")
        return rank_candidates(target, candidates), 0
    if command == "text-check":
        from .connectors._sanitize import inspect_text

        report = inspect_text(_read_text_source(args.file))
        status = 0 if report["safe"] else 1
        if args.json:
            return report, status
        lines = [f"safe: {str(report['safe']).lower()}", f"stripped_count: {report['stripped_count']}"]
        if report["flags"]:
            lines.append("flags: " + ", ".join(report["flags"]))
        for finding in report["findings"]:
            lines.append(
                f"finding: {finding['kind']} {finding['token']!r} decodes to "
                f"{', '.join(finding['codepoints'])} ({finding['flag']})"
            )
        return "\n".join(lines), status
    if command == "gedcom-redact":
        from .gedcom_model import parse_gedcom
        from .gedcom_redact import redact_gedcom
        from .state_io import atomic_write_text

        cfg = _config(args)
        document = parse_gedcom(
            Path(args.input),
            enforce_lf=bool(cfg.gedcom.get("enforce_lf", True)),
            forbid_bom=bool(cfg.gedcom.get("forbid_bom", True)),
        )
        text, report = redact_gedcom(
            document,
            living_cutoff_years=_living_cutoff(args, cfg),
            min_parent_age=int(cfg.gedcom.get("min_parent_age", 12)),
            min_marriage_age=int(cfg.gedcom.get("min_marriage_age", 12)),
            today=_parse_today(args.today),
            root_xref=args.root_xref,
            direction=args.direction,
            max_generations=args.max_generations,
        )
        atomic_write_text(args.output, text)
        return report, 0
    if command == "living":
        from .living import add_allowlist_entry, from_tree, scan_paths

        cfg = _config(args)
        if args.living_command == "from-tree":
            return (
                from_tree(
                    args.gedcom_path,
                    write=args.write,
                    config=cfg,
                    living_cutoff_years=_living_cutoff(args, cfg),
                    today=_parse_today(args.today),
                ),
                0,
            )
        if args.living_command == "scan":
            paths = args.paths if args.paths else _default_scan_paths(cfg)
            report = scan_paths(paths, config=cfg, include_initials=args.include_initials, show=args.show)
            return report, 0 if report["valid"] else 1
        return (
            add_allowlist_entry(
                args.path,
                args.snippet_hash,
                args.masked_match,
                args.reason,
                config=cfg,
            ),
            0,
        )
    if command == "desk":
        from . import desk_store

        cfg = _config(args)
        if args.desk_command == "ask":
            return (
                desk_store.enqueue_search(
                    site=args.site,
                    task=args.task,
                    surname=args.surname,
                    given=args.given,
                    year_from=args.year_from,
                    year_to=args.year_to,
                    place=args.place,
                    words=args.words,
                    title=args.title,
                    why=args.why,
                    more=args.more,
                    branch=args.branch,
                    priority=args.priority,
                    human_because=args.human_because,
                    again=args.again,
                    who=args.who,
                    config=cfg,
                ),
                0,
            )
        if args.desk_command == "decide":
            return (
                desk_store.enqueue_decision(
                    title=args.title,
                    options=[_parse_desk_option(value) for value in args.option],
                    allow_other=not args.no_other,
                    why=args.why,
                    more=args.more,
                    branch=args.branch,
                    priority=args.priority,
                    who=args.who,
                    config=cfg,
                ),
                0,
            )
        if args.desk_command == "build":
            from .search_links import build_query

            facts = {
                "surname": args.surname,
                "given": args.given,
                "year_from": args.year_from,
                "year_to": args.year_to,
                "place": args.place,
                "words": args.words,
            }
            provided = {key: value for key, value in facts.items() if value not in (None, "")}
            return build_query(args.site, provided, config=cfg), 0
        if args.desk_command == "sites":
            from .search_links import list_sites

            return list_sites(config=cfg), 0
        if args.desk_command == "inbox":
            view = desk_store.get_inbox_view(args.view, who=args.who, since=args.since, config=cfg)
            if args.view == "handoff":
                return view["text"], 0
            return view, 0
        if args.desk_command == "list":
            return (
                desk_store.list_items(
                    status=args.status,
                    kind=args.kind,
                    branch=args.branch,
                    limit=args.limit,
                    config=cfg,
                ),
                0,
            )
        if args.desk_command == "take":
            return desk_store.take_item(args.item_id, args.who, config=cfg), 0
        if args.desk_command == "reply":
            return (
                desk_store.reply_item(args.item_id, args.text, args.who, role="human", ask_again=args.ask, config=cfg),
                0,
            )
        if args.desk_command == "close":
            return desk_store.close_item(args.item_id, args.text, args.who, config=cfg), 0
        if args.desk_command == "park":
            return (
                desk_store.park_item(args.item_id, reason=args.reason, until=args.until, who=args.who, config=cfg),
                0,
            )
        if args.desk_command == "unpark":
            return desk_store.unpark_item(args.item_id, who=args.who, config=cfg), 0
        if args.desk_command == "open":
            from .desk_server import open_desk

            result = open_desk(
                cfg,
                port=args.port,
                background=args.background,
                open_browser=not args.no_browser,
                **_desk_access_args(args),
            )
            return result, 0
        if args.desk_command == "stop":
            from .desk_server import stop_desk

            stopped = stop_desk(cfg)
            return {"stopped": stopped}, 0 if stopped else 1
        if args.desk_command == "watch":
            return _desk_watch(cfg, once=args.once, interval=args.interval), 0
        if args.desk_command == "demo":
            from .desk_demo import run_demo

            summary = run_demo(port=args.port, open_browser=not args.no_browser, **_desk_access_args(args))
            return summary, 0
        if args.desk_command == "export":
            from .desk_export import export_offline_html

            return export_offline_html(args.out, config=cfg), 0
        if args.desk_command == "import":
            from .desk_export import import_offline_answers

            source = sys.stdin.read() if args.file == "-" else args.file
            result = import_offline_answers(source, config=cfg)
            return result, 1 if result["refused"] else 0
        if args.desk_command == "service":
            from . import desk_service

            if args.service_command == "install":
                port = args.port if args.port is not None else int(cfg.desk.get("port", 8865))
                return (
                    desk_service.install_unit(
                        repo_root=cfg.root,
                        name=args.name,
                        port=port,
                        host=args.host,
                        no_ticket=bool(args.no_ticket),
                        allow_hosts=args.allow_host,
                        lan=bool(args.lan),
                        enable=bool(args.enable),
                        dry_run=bool(args.dry_run),
                    ),
                    0,
                )
            if args.service_command == "status":
                return desk_service.service_status(args.name), 0
            return desk_service.uninstall_unit(args.name, dry_run=bool(args.dry_run)), 0
        return (
            desk_store.clean_attachments(
                older_than_days=args.older_than,
                dry_run=not args.no_dry_run,
                config=cfg,
            ),
            0,
        )
    raise ValueError(f"Unknown command: {command}")


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return a process-style status code."""

    parser = _parser()
    args = parser.parse_args(argv)
    try:
        value, status = _dispatch(args)
        if args.command == "mcp":
            return status
        if command_output_is_text(args):
            print(value)
        else:
            _print(value)
        return status
    except (OSError, RuntimeError, ValueError, PermissionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def command_output_is_text(args: argparse.Namespace) -> bool:
    if args.command == "date":
        return True
    if args.command == "desk" and getattr(args, "desk_command", None) == "inbox":
        return getattr(args, "view", None) == "handoff"
    return args.command == "text-check" and not getattr(args, "json", False)


if __name__ == "__main__":
    raise SystemExit(main())
