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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stemma", description="Stemma genealogy research framework")
    parser.add_argument("--root", default=None, help="Repository root (or set STEMMA_REPO_ROOT)")
    parser.add_argument("--version", action="version", version="stemma 0.1.3")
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
    return parser


def _root(args: argparse.Namespace) -> str | None:
    return getattr(args, "root_override", None) or getattr(args, "root", None)


def _config(args: argparse.Namespace) -> Any:
    from .config import StemmaConfig

    return StemmaConfig.load(_root(args), required=False)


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
    )
    for key, argument in fields:
        if argument is not None:
            value[key] = argument
    if args.verified_empty:
        value["verified_empty"] = True
    return value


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
        from .arbitration import add_entry, list_entries, resolve_entry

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
        return apply_phase2(cfg, args.manifest, dry_run=not args.no_dry_run, atomic=not args.no_atomic), 0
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
    return args.command == "date"


if __name__ == "__main__":
    raise SystemExit(main())
