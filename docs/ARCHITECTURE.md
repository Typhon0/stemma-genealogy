# Architecture & Module Reference

A compact technical deep-dive into Stemma `0.2.0`. Every name below is verified against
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

## Threat boundaries (explicit)

Stemma has exactly **two** trust boundaries; everything else is defense in depth.

1. **MCP read-only contract (sandboxed clients).** The FastMCP stdio server exposes a
   fixed set of 18 tools annotated with `ToolAnnotations`. Privileged selectors
   (engine, crop, budget, phase, effort, tombstones path) are **not** tool parameters —
   they are fixed server-side via environment variables and `stemma.yaml`, so a
   connected client cannot escalate its own privileges. Paths are confined by
   `RepoGuard` and `server._assert_symlink_safe` (symlink components rejected before
   `.resolve()`). HITL resolution is deliberately **not** exposed as an MCP tool.
2. **Git/CLI/connector boundary (the effective shell barrier).** `pre-commit` is
   hygiene only — it cannot stop `git commit --no-verify`. The enforced gate is the
   CLI: `phase2 apply` (requires `STEMMA_PHASE=2`, runs under `state/phase2.lock`,
   re-verifies hashes and tombstones, returns explicit `git add -- <path>` commands,
   never `git add -A`), `audit-staged`, and human validation. On the connector side,
   anti-bot walls raise a `HitlPauseError` and wait for a human; the connector never
   clicks, solves, or circumvents, and `unavailable` never becomes `verified_empty`.

## Module map

### `stemma/` (core package)

| Module | Responsibility |
| --- | --- |
| `__init__.py` | `__version__ = "0.2.0"` |
| `cli.py` | argparse CLI, 26 subcommands, deliberately lazy optional imports |
| `server.py` | FastMCP stdio server, 21 tools, `ToolAnnotations`, `_assert_symlink_safe`; Lot 3 adds `claims_record` (strict per-action allowlist, `text_path` confined to `sources/`+`staging/`, `add_review` forces `kind="ai"`), `claims_summary(include_items=…)` (paginated, living-redacted), `phase2_plan` (host-path-free) and `phase2_apply` (opt-in `phase2.allow_mcp_apply`, `plan_sha256` anti-TOCTOU) |
| `config.py` | `StemmaConfig`, `RepoGuard`, `RepoGuardError`, `ConfigError`, `DEFAULT_PATHS`, `USER_AGENT`, env/dotenv loading |
| `gedcom_model.py` | Strict GEDCOM 5.5.1 parser; `check`/`audit`, `biological_audit`, `event_evidence`, `possibly_living`, Tarjan SCC + implex, `semantic_diff`, `lint_stale`, `stats`, `query` |
| `dates.py` | GEDCOM date parsing, Republican `convert_republican_date`/`detect_republican_date`, ambiguous-numeric + `BET`/`FROM` range handling |
| `imaging.py` | `enhance_crop`, `detect_contact_sheet`, `verify_crop_sidecar`, `prepare_image`, `MAX_IMAGE_PIXELS`, `overview_marked`, crop sidecars |
| `vision.py` | `vision_screen` / `vision_transcribe`, `validate_reading`, `PROMOTABLE_KEYS`, backends (`openai`, `agy`) |
| `vision_budget.py` | `VisionBudget` two-phase `reserve`/`finalize`, `DEFAULT_CEILINGS`, quota snapshots |
| `index_check.py` | `check_index`, `parse_index`, `init_tombstones`, FR/EN key maps, tombstone enforcement |
| `phase2.py` | `plan_phase2`, `apply_phase2`, `audit_staged`, `compact_phase2_plan` (host-path-free deterministic `plan_sha256`), `scrub_host_paths`, `Phase2Error`; non-dry-run apply authorized by `STEMMA_PHASE=2` or `_authorized_by` (`cli_tty`/`human_desk`/`mcp_opt_in`); after a committed GEDCOM write, refreshes the living registry (failure → warning, never a rollback) |
| `source_integrity.py` | `SourceLocator`, magic-byte/MIME validation, no-clobber writes, `O_NOFOLLOW`, PNG/JPEG truncation, independence groups, `sha256_file` |
| `state_io.py` | `file_lock`, `atomic_write_json`, `atomic_write_text`, `append_jsonl`, `read_jsonl`, `locked_jsonl_transaction`, `now_iso` |
| `hitl.py` | `HitlPauseError`, `record_pause`, `resolve_pause`, active-pause reconstruction |
| `arbitration.py` | Append-only `Vxx-Cxx` arbitration (`add`/`list`/`resolve`); Lot 1 `word_crop` kind: validated bbox, image SHA-256 pinning, IIIF `pct:` regions via `connectors.iiif.build_word_annotation`, uncertainty-markup `line_text`, lazy Pillow crops, `image_changed` resolve guard; Human Review v2: up to `MAX_EXAMPLES=12` handwriting `examples` per entry (validated label/image SHA-256/optional bbox/note, symlink-refusing) via `add_entry(examples=...)` or append-only `add_example()` (`example_added` events projected in order) |
| `desk_store.py` | Human desk queue: pure-stdlib SQLite WAL store (`state/desk.db`, `user_version=3`, `BEGIN IMMEDIATE` writes, prefixed IDs `S/O/D/L###`); items, messages, attachments, events; undoable verdicts; read bridges aggregating live JSONL logs; `register_streamed_attachment` for zero-RAM HTTP uploads; schema v2 added the `imported_keys` idempotency table (additive v1→v2 migration) with `has_imported_key`/`record_imported_key`; schema v3 (additive v1/v2→v3) adds `arb_followups` (human « more examples » requests: `FOLLOWUP_TAGS`, `add_arb_followup`/`list_arb_followups`/`ack_arb_followup`, surfaced in board/inbox/summary/handoff) and `arb_pins` (global server-side PNG pinboard: `MAX_PINS=12`, `MAX_PIN_BYTES=512 KiB`, `add_pin_bytes`/`list_pins`/`get_pin`/`update_pin_label`/`delete_pin`, files under `desk-files/pins/` 0o700 with `O_EXCL|O_NOFOLLOW` 0o600 writes, metadata never leaks host paths) |
| `desk_server.py` | Lot 2 loopback HTTP/SSE server (pure stdlib, `127.0.0.1` only): one-time 2-min tickets → HMAC-signed 12 h session cookies (RAM-only key), CLI-only `/internal/ticket` + `/internal/shutdown` (control token, no `Origin`), strict `Host` allowlist, browser POSTs require exact `Origin` + `X-Desk: 1`, static CSP (zero inline script), sandboxed file routes with magic-byte inline allowlist, streamed raw-binary uploads (no multipart), cross-process SSE via WAL `MAX(seq)` + JSONL `(mtime_ns, size)` stamps, `desk-runtime.json` (0o600) lifecycle, `code_mark()` stale detection; Lot 3: lock-free `SIGTERM` (handler only sets `_stop_requested`, `service_actions()` dispatches), `GET /api/phase2-plan` + `POST /api/phase2-apply` (CSRF + `plan_sha256`, zero host paths); Human Review v2 routes: `GET /arb-example/<entry>/<idx>` (same confinement as `/arb-scan/`), `GET /api/pins`, `GET /arb-pin/<id>` (PNG magic check, sandbox CSP), `POST /api/pin` (raw PNG upload, 411/413 + `Connection: close` before body read, 400 non-PNG, 409 pin cap), `POST /api/pin-update`, `POST /api/pin-delete`, `POST /api/arb-request-more` (404 unknown entry, 201 created) |
| `desk_service.py` | Lot 3 systemd `--user` helper (pure stdlib): strict unit-name validation, `%`→`%%` + space quoting on `WorkingDirectory`/`ExecStart`, `network-online.target` for fixed IPs, atomic install, `enable --now` only on explicit opt-in, linger warning, `XDG_CONFIG_HOME` aware; NO `ExecStop` (SIGTERM stops the desk lock-free) |
| `desk_demo.py` | Lot 2 synthetic demo mode: isolated `tempfile.mkdtemp` state dir, fictional identities only (`Jean Dupont`, `Marie Martin`, `Commune-Test`, `example.test`), on-the-fly synthetic scan (Pillow PNG or ~15-line SVG fallback, zero committed binaries) |
| `desk_export.py` | Lot 3 offline HTML export & idempotent import (pure stdlib): crop-only data-URI embedding (500 KiB cap, symlink-refusing `O_NOFOLLOW` reads, raster magic bytes, never full-page scans), dedicated CSP pinning the single inline script by exact SHA-256 (`default-src 'none'; connect-src 'none'; img-src data:`), masked-only living-person advisory scan, atomic `O_NOFOLLOW` writes; `import_offline_answers` re-applies `reponses.json` rows through the live validation functions guarded by `imported_keys` (500-row cap, per-row `refused` collection) |
| `desk_ui/` | Lot 2+3 native ES-module SPA (zero build step, zero innerHTML/eval/inline script/style): `index.html` static shell, `style.css` (light/dark via custom properties + `prefers-color-scheme`, responsive, `prefers-reduced-motion`), `dom.js` (`el()` via `createElement`/`textContent`/`replaceChildren`, `safeHttpsUrl()`), `i18n.js` (fr/en, `localStorage` lang + blind-mode pref only), `api.js` (fetch wrapper, SSE with polling fallback), `views.js` (3 tabs: decisions/HITL/arbitration, searches, activity; in-page confirm modal replacing `window.confirm`; lazy `import("./canvas.js")` on arbitration cards; Human Review v2: clickable `.reading-chip` readings, always-visible examples gallery with client-side bbox-cropped thumbnails, collapsible multi-chip followup box, « En attente de l'agent » queue badge, distinguishable HITL card meta), `canvas.js` (Lot 3 paleography studio, lazy-loaded: pan/zoom/pinch, ±15° deskew tilt, contrast/brightness/negative pixel pass on a working copy, blind reading mode masking `[?...]`/`[a|b]` tokens until independent input, bbox corner brackets for normalized/pixel units, sibling-entry jump chips, fetch-first raster-MIME-checked scan loading with clean fallback; Human Review v2: server-synced global pinboard (`Épingler` uploads a centered filtered square via `toBlob` + `POST /api/pin`, pin cards with editable labels and delete, « Télécharger la planche PNG » composite download, 12-pin cap note), precision controls (zoom-to-word with ~35% margin, hide/show frame, reset view), active-source switching (`loadSource` for gallery examples + « Revenir au mot principal »)), `app.js` (bootstrap, keyboard `J`/`K`/`1-9`/`Cmd+Enter`/`Escape`, 7 s undo toast on desk.db mutations only, sibling-jump selection, pins/followups passed from the board snapshot) |
| `registry.py` | Purged-register registry (`query_registry`, `add_registry_entry`); `verified_empty` guarded by `require_positive_control` with verifiable `positive_control` (`query`/`matched`/`evidence_ref`) |
| `sas.py` | `purge_staging` — staging-only, recoverable purge |
| `archive_policy.py` | Curated host policy (`allow`/`human_only`/`locked`) from `data/archives_policy.json` plus `connectors.policy_overrides`; reads `state/hitl_pauses.jsonl` read-only |
| `search_links.py` | Pre-filled human search links + Lot 1 archive registry: 20 declarative sites (11 original + 9 FR/BE/international, honest `kind: manual`), `connectors.custom_search_sites`, `validate_https_url`, `list_sites`, `build_query` with honest `in_link`/`left_out` (pure stdlib, zero network) |
| `reading_qa.py` | Reading QA: register order checks, protected-token diffs (`diff_protected_tokens`), blind-reader paleography benchmarks |
| `claims.py` | Event-sourced claims in `state/claims.jsonl`; `project_claims` reconstructs state from the append-only log; exact multi-segment quote verification against confined transcripts; persistent `refuted` |
| `identity.py` | Archive-tuned, transparent identity resolution scoring (`score_identity`, `rank_candidates`) |
| `living.py` | Living-person privacy guards: masked registry (`living_people.json`), snippet-hash allowlist (`living_allowlist.json`), leak scanning; Lot 3: manual entries (`"source": "manual"` or legacy no-`xref`) survive `from_tree(write=True)` and win over tree duplicates (xref merged), non-sensitive `living_people.meta.json` sidecar, `living_status()` (stat-first freshness, zero PII), `redact_living_text()` (overlap-safe mask merging) |
| `gedcom_redact.py` | Privacy-preserving GEDCOM redaction: skeleton records for living people, fixed-point `latest_birth_year` DAG propagation, homonym-safe post-export self-audit |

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
| `refusals.py` | Refusal taxonomy for portal responses (captcha/login/rate-limit/block/paywall/server error); pure detection, zero bypass |
| `_sanitize.py` | Deterministic sanitizer for **external text fields only** (invisible/bidi/encoded chars); never called on binary payloads |
| `throttle.py` | Persistent per-host `Throttle` (sliding hourly budget, 403 quarantine, `Retry-After`) |
| `cdp.py` | Chrome DevTools Protocol discovery + zero-npm Node bridge |
| `_cdp/cdp.mjs` | Node CDP bridge script (no npm dependencies) |

### `stemma/data/`

| File | Responsibility |
| --- | --- |
| `archives_policy.json` | Curated host policy data (`allow`/`human_only`/`locked` per portal host, with terms links); shipped in wheel and sdist; overridden by `connectors.policy_overrides` |

## Durable `state/` artifacts

All workflow state is written under `state/` (configurable via `paths.state`).

| File | Writer | Purpose |
| --- | --- | --- |
| `src_tombstones.jsonl` | `index_check.py` / `cli.py` / `server.py` / `phase2.py` | Append-only source-ID tombstones |
| `hitl_pauses.jsonl` | `hitl.py` | Append-only HITL pause + resolution log |
| `arbitration.jsonl` | `arbitration.py` | Append-only `Vxx-Cxx` arbitration entries |
| `arbitration-crops/` | `arbitration.py` | Lazy Pillow word + line-strip crops for `word_crop` entries |
| `desk.db` (+`-wal`/`-shm`) | `desk_store.py` | SQLite WAL human-desk queue (items, messages, attachments, events, imported_keys, arb_followups, arb_pins; `user_version=3`, additive v1/v2→v3 migration) |
| `desk-files/` | `desk_store.py` | Sanitized attachment files, SHA-256 deduplicated, manually cleaned |
| `desk-files/pins/` | `desk_store.py` | Global pinboard PNGs (0o700 dir, 0o600 `O_EXCL|O_NOFOLLOW` files, uuid4 names, 12 pins / 512 KiB caps) |
| `desk-runtime.json` | `desk_server.py` | Ephemeral (0o600) runtime file: `{pid, port, control_token, started_at, code_mark}`; removed on clean shutdown; HMAC key never touches disk |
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
| `claims.jsonl` | `claims.py` | Append-only event-sourced claim log; appended under `locked_jsonl_transaction` |
| `living_people.json` | `living.py` | Plaintext living-person registry (never committed; blocked by `audit-staged`); manual entries (`"source": "manual"` / legacy no-`xref`) are preserved across `from_tree(write=True)` refreshes |
| `living_people.meta.json` | `living.py` | Non-sensitive sidecar (GEDCOM `mtime_ns`/`size`/`sha256`, `updated_at`, `count`) so `living_status()` detects staleness without re-hashing an unchanged GEDCOM; zero names/initials |
| `living_allowlist.json` | `living.py` | `(path, snippet_hash)` scan exemptions with masked matches only |
| `reading_benchmark/` | `reading_qa.py` | Private blind-reader benchmark set (`set.json`) and `runs.jsonl` |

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
6. **Apply.** `phase2 apply` (non-dry-run) requires `STEMMA_PHASE=2` **or** an
   explicit authorizer — interactive TTY confirmation (`_authorized_by="cli_tty"`),
   the Human Desk (`"human_desk"`, CSRF + matching `plan_sha256`), or the MCP
   `phase2_apply` tool (`"mcp_opt_in"`, requires `phase2.allow_mcp_apply: true`) —
   the environment is never mutated to grant authorization. It runs under
   `state/phase2.lock`, re-verifies source hashes, destination preconditions
   (anti-TOCTOU), and tombstones, rejects `promotable: false` / `vision_screen`-sourced
   items and protected destinations, then applies atomically with rollback to
   `phase2_backups/`. After a committed GEDCOM write the living registry refreshes
   (manual entries preserved; failure → warning, never a rollback). It returns
   explicit `git add -- <path>` commands.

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
(649 offline tests).
