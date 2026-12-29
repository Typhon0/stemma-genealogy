# Architecture & Module Reference

A compact technical deep-dive into Stemma `0.1.0`. Every name below is verified against
the code on disk.

## Design principles

- **Stdlib-first core.** The base package depends only on `pyyaml`. Everything else is a
  lazy, optional extra, imported at call time so the core imports cleanly with no extras.
- **Lazy optional extras.** `mcp` (FastMCP), `vision` (Pillow/OpenCV/httpx) load only
  when their code path runs; missing extras raise an actionable `Install stemma[...]`.
- **Durable, append-only `state/`.** Workflow state lives in `state/` (never `staging/`)
  as append-only JSONL or atomically-replaced JSON snapshots guarded by adjacent
  `.lock` files (`fcntl.flock`), with `flush` + `fsync` before returning.
- **Server-side authority over privileged selectors.** Engine, crop, budget, phase, and
  effort selection are *not* MCP tool parameters; they are fixed by environment
  variables and `stemma.yaml` so a connected client cannot escalate its own privileges.
- **Read-only validators.** `gedcom-check`, `index-check`, `lint-stale`, and `stats`
  never mutate the tree; there is no blind repair mode.

## Module map

### `stemma/` (core package)

| Module | Responsibility |
| --- | --- |
| `__init__.py` | `__version__ = "0.1.0"` |
| `cli.py` | argparse CLI, 16 subcommands, deliberately lazy optional imports |
| `server.py` | FastMCP stdio server, 12 tools, `ToolAnnotations`, `_assert_symlink_safe` |
| `config.py` | `StemmaConfig`, `RepoGuard`, `RepoGuardError`, `ConfigError`, `DEFAULT_PATHS`, `USER_AGENT`, env/dotenv loading |
| `gedcom_model.py` | Strict GEDCOM 5.5.1 parser; `check`/`audit`, `biological_audit`, `event_evidence`, `possibly_living`, Tarjan SCC + implex, `semantic_diff`, `lint_stale`, `stats`, `query` |
| `dates.py` | GEDCOM date parsing, Republican `convert_republican_date`/`detect_republican_date`, ambiguous-numeric + `BET`/`FROM` range handling |
| `imaging.py` | `enhance_crop`, `detect_contact_sheet`, `verify_crop_sidecar`, `prepare_image`, `MAX_IMAGE_PIXELS`, `overview_marked`, crop sidecars |
| `vision.py` | `vision_screen` / `vision_transcribe`, `validate_reading`, `PROMOTABLE_KEYS`, backends (`openai`, `agy`) |
| `vision_budget.py` | `VisionBudget` two-phase `reserve`/`finalize`, `DEFAULT_CEILINGS`, quota snapshots |
| `index_check.py` | `check_index`, `parse_index`, `init_tombstones`, FR/EN key maps, tombstone enforcement |
| `phase2.py` | `plan_phase2`, `apply_phase2`, `audit_staged`, `Phase2Error` |
| `source_integrity.py` | `SourceLocator`, magic-byte/MIME validation, no-clobber writes, `O_NOFOLLOW`, PNG/JPEG truncation, independence groups, `sha256_file` |
| `state_io.py` | `file_lock`, `atomic_write_json`, `atomic_write_text`, `append_jsonl`, `read_jsonl`, `now_iso` |
| `hitl.py` | `HitlPauseError`, `record_pause`, `resolve_pause`, active-pause reconstruction |
| `arbitration.py` | Append-only `Vxx-Cxx` reading arbitration (`add`/`list`/`resolve`) |
| `registry.py` | Purged-register registry (`query_registry`, `add_registry_entry`) |
| `sas.py` | `purge_staging` — staging-only, recoverable purge |

### `stemma/connectors/`

| Module | Responsibility |
| --- | --- |
| `_http.py` | Hardened stdlib-only HTTP transport (scheme/IP confinement, manual redirects, byte caps) |
| `_portal.py` | Shared portal safety boundaries: `detect_hitl`, `download_source`, `fetch_public_iiif`, `PortalConnector`, download ledger |
| `iiif.py` | Generic, non-bypassing IIIF manifest/canvas resolution |
| `ad02.py` | AD02 pilot portal connector (`PUBLIC_IIIF_ENABLED = True`) |
| `ad60.py` | AD60 pilot portal connector |
| `agatha.py` | Agatha pilot portal connector |
| `matchid.py` | Hardened MatchID search client + living-persons note |
| `throttle.py` | Persistent per-host `Throttle` (sliding hourly budget, 403 quarantine, `Retry-After`) |
| `cdp.py` | Chrome DevTools Protocol discovery + zero-npm Node bridge |
| `_cdp/cdp.mjs` | Node CDP bridge script (no npm dependencies) |

## Durable `state/` artifacts

All workflow state is written under `state/` (configurable via `paths.state`).

| File | Writer | Purpose |
| --- | --- | --- |
| `src_tombstones.jsonl` | `index_check.py` / `cli.py` / `server.py` / `phase2.py` | Append-only source-ID tombstones |
| `hitl_pauses.jsonl` | `hitl.py` | Append-only HITL pause + resolution log |
| `arbitration.jsonl` | `arbitration.py` | Append-only `Vxx-Cxx` arbitration entries |
| `purged_registers.jsonl` | `registry.py` | Append-only purged-register registry |
| `download_ledger.jsonl` | `connectors/_portal.py` | Append-only source-download ledger |
| `vision_budget.json` | `vision_budget.py` | Budget snapshot (ceilings, counters) |
| `vision_budget.lock` | `vision_budget.py` | Lock for the budget snapshot |
| `vision_ledger.jsonl` | `vision_budget.py` | Append-only reserve/finalize ledger |
| `quota_snapshots.jsonl` | `vision_budget.py` | Portal quota snapshots |
| `rate_limits.json` | `connectors/throttle.py` | Per-host throttle state |
| `rate_limits.lock` | `connectors/throttle.py` | Lock for throttle state |
| `phase2.lock` | `phase2.py` | Lock guarding the phase-2 verify+apply section |
| `phase2_backups/<timestamp>/` | `phase2.py` | Rollback backups for applied files |

## Phase 1 → Phase 2 promotion pipeline

1. **Stage.** A portal or local scan lands in `staging/` under magic-byte/MIME and
   truncation checks, no-clobber writes, `.part` files, and `.error.json` sidecars. A
   portal wall raises a HITL pause instead of bypassing.
2. **Crop.** `enhance_crop` produces a verified crop with a sidecar carrying
   `source_sha256`, `crop_sha256`, and an atomic `overview_marked` thumbnail.
3. **Read.** `vision_screen` (navigation-only, `promotable: false`) or
   `vision_transcribe` (verified crop, `attempts[]`, `zones_floues` → at most one
   escalation) records readings against a two-phase `reserve`/`finalize` budget.
4. **Arbitrate.** Competing readings become `Vxx-Cxx` entries in `arbitration.jsonl`,
   resolved by a human with a reference.
5. **Plan.** `phase2 plan` builds a manifest of staged files with SHA-256 and
   destination preconditions; it writes no protected path.
6. **Apply.** `phase2 apply` (non-dry-run) requires `STEMMA_PHASE=2`, runs under
   `state/phase2.lock`, re-verifies source hashes, destination preconditions
   (anti-TOCTOU), and tombstones, rejects `promotable: false` / `vision_screen`-sourced
   items and protected destinations, then applies atomically with rollback to
   `phase2_backups/`. It returns explicit `git add -- <path>` commands.

**Invariants:** Phase 1 is literal transcription; nothing is promoted automatically;
`unavailable` never becomes `verified_empty`; the first reading is never overwritten.

## `event_evidence` & `@Sxxx@` dereferencing

`event_evidence(document)` (called by `audit()` / `gedcom_audit` only, not `check()`)
classifies every INDI/FAM event into exactly four statuses:

| Status | Meaning |
| --- | --- |
| `exempt` | Empty marker (no DATE/PLAC/value) or `DEAT N` |
| `sourced` | At least one SOUR citation carries a locator |
| `needs_locator` | Citations exist but none provides a locator |
| `unsourced` | No SOUR citation at all |

A citation **has a locator** when any of these holds (checked in order):

- the citation value itself matches a `SRC-...` token;
- a child `PAGE` or `DATA` (`_EVENT_LOCATOR_TAGS`) has a value;
- a child `NOTE` contains a `SRC-...` token;
- the `@Sxxx@` pointer dereferences to a level-0 `SOUR` record whose value or any
  descendant (`_SRC`, `PUBL`, `NOTE`, `PAGE`, `DATA`, `REFN` — `_SOURCE_LOCATOR_TAGS`)
  carries a value or `SRC-...` token.

Lists are capped at `_EVENT_EVIDENCE_CAP = 50` entries each; a `coverage_ratio` is
returned alongside the counts.

## Connector & transport matrix

| Component | Transport | Notes |
| --- | --- | --- |
| `_http.py` | stdlib `urllib` | `http`/`https` only; pre-connect IP check; ≤5 manual redirects; credential stripping on origin change; 10 MiB JSON / 100 MiB image decompressed caps |
| `_portal.py` | builds on `_http.py` | Passive challenge detection → `HitlPauseError`; no-clobber downloads; `download_ledger.jsonl` |
| `iiif.py` | builds on `_http.py` | Generic IIIF manifest/canvas resolution, non-bypassing |
| `ad02.py` / `ad60.py` / `agatha.py` | via `_portal.py` | Pilot portals; public IIIF allowed unless disabled |
| `matchid.py` | via `_http.py` | Bounded pagination, `Retry-After` handling, living-persons note |
| `throttle.py` | state file | Per-host `min_delay_s`, sliding 1-hour budget (300), 403 quarantine (7200 s), `Retry-After` cap (3600 s) |
| `cdp.py` + `_cdp/cdp.mjs` | CDP over websocket | Zero-npm Node bridge for browser-driven discovery |

## Optional extras matrix (from `pyproject.toml`)

| Extra | Contents | Enables |
| --- | --- | --- |
| *(base)* | `pyyaml>=6.0` | Core parsing, validation, state |
| `mcp` | `fastmcp>=4.2,<4.3`, `mcp>=2.4,<3`, `rapidfuzz>=3.6`, `convertdate>=2.4` | `stemma-mcp` server, fuzzy query, Republican conversion |
| `vision` | `opencv-python-headless>=4.10`, `pillow>=10.4`, `httpx>=0.27` | Crops, contact-sheet detection, HTTP vision backends |
| `all` | `stemma[mcp,vision]` | Both of the above |
| `dev` | `pytest>=8.0`, `ruff>=0.8` | Test suite and lint |

CI (`.github/workflows/ci.yml`) runs Python 3.11–3.13 with `uv sync --extra dev` only —
no `mcp`/`vision` extras — so the core is proven to import and test standalone
(199 offline tests).
