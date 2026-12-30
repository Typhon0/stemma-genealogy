# Stemma

**Source-first genealogy research framework** — strict GEDCOM validation, verified
image crops, bounded vision calls, and safety-first portal connectors, with a human
in the loop at every promotion step.

[![CI](https://github.com/Typhon0/stemma-genealogy/actions/workflows/ci.yml/badge.svg)](https://github.com/Typhon0/stemma-genealogy/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

`1 core dependency (pyyaml)` · `649 offline tests` · `FastMCP stdio`

[Français](README.fr.md) · [Architecture](docs/ARCHITECTURE.md) · [Security](SECURITY.md)

## Why Stemma?

Most genealogy scripts scrape first and ask questions later. Stemma inverts that:

- **Source-first evidence discipline.** Every claim traces back to a registered source
  with a SHA-256 and a locator; `event_evidence` grades each event `sourced` /
  `needs_locator` / `unsourced` / `exempt`.
- **Literal Phase 1 transcription.** Vision output is a reading, not a fact. Competing
  readings become `Vxx-Cxx` arbitration entries resolved by a human with a reference.
- **Verified crops, bounded vision.** `vision_transcribe` requires a verified crop
  sidecar; budgets are two-phase `reserve`/`finalize` and never auto-refund.
- **Zero anti-bot bypass.** Portal challenges raise a `HitlPauseError` and wait for a
  human; the connector never clicks, solves, or circumvents.
- **Human desk queue (Lot 1).** `stemma desk` + `state/desk.db` (SQLite WAL) hand searches,
  outreach, decisions and word-crop arbitrations to a human with honest links,
  positive controls, undoable verdicts and untrusted-text flagging — verdicts stay
  human-only and are never exposed as MCP tools.
- **Human Desk web UI (Lot 2).** `stemma desk open` starts a loopback-only
  (`127.0.0.1`) HTTP/SSE server with a native ES-module SPA (zero build step,
  zero inline script, fr/en, light/dark). One-time tickets exchange for
  HMAC-signed session cookies; the CLI controls the server through token-guarded
  `/internal/*` endpoints. `stemma desk demo` spins up an isolated synthetic
  demo; `stemma desk stop` shuts down cleanly; `stemma desk watch` streams
  change events as JSON lines.
- **Paleography studio & offline answers (Lot 3).** Arbitration cards lazy-load
  `canvas.js` (pan/zoom/deskew tilt, contrast/brightness/negative, blind reading
  mode, bbox highlight, sibling jumps) and
  `stemma desk export --out sheet.html` produces a self-contained offline answer
  sheet (crop-only data URIs, hash-pinned CSP, masked living-person warnings);
  `stemma desk import reponses.json` re-applies answers idempotently through the
  same validation as the live API (`desk.db` schema v3 `imported_keys`).
- **Human Review upgrades (v2).** Arbitration entries carry up to 12 handwriting
  `examples` (append-only `example_added` events, `stemma arbitration add-example`
  or `desk_enqueue(examples=...)`); the studio adds a server-synced global
  pinboard (12 PNG pins max, 512 KiB each, shared across devices), zoom-to-word /
  hide-frame / reset-view precision controls, clickable competing readings, an
  always-visible examples gallery (even in blind mode), and « ask the agent for
  more examples » followups (`arb_followups`, acked via
  `desk_update(action="ack_followup")`) badged « En attente de l'agent » on the
  queue card.
- **Synthetic-safe by design.** The repo, tests, and templates use only fictional
  identities (`Jean Dupont`, `Marie Martin`, `Commune-Test`, `example.test`).

## At a glance

| | |
| --- | --- |
| **Core package** | `stemma` — strict GEDCOM 5.5.1, index validation, state ledger |
| **Optional extras** | `mcp` (FastMCP server), `vision` (image + HTTP backends), `e2e` (Playwright browser tests), `all`, `dev` |
| **Entrypoints** | `stemma` (CLI) · `stemma-mcp` (stdio MCP server) |
| **License** | MIT — see [LICENSE](LICENSE) |
| **Privacy stance** | Synthetic fixtures only; living-persons warnings; no private data in repo |

## Quick start (60 seconds)

```bash
git clone https://github.com/Typhon0/stemma-genealogy.git && cd stemma-genealogy

# Everything (core + mcp + vision + dev)
uv sync --all-extras

# Zero-extra core only
uv sync

# Or pick one extra
uv sync --extra mcp
uv sync --extra vision
```

```bash
# Scaffold a synthetic-safe repository and validate it
stemma init /tmp/stemma-demo && cd /tmp/stemma-demo
stemma gedcom-check
stemma index-check
```

```bash
# Verify the framework itself
uv run pytest        # 649 offline tests
uv run ruff check .
```

## How the workflow works

```mermaid
flowchart LR
  A["Portal / Local Scan"] --> B["Staging<br/>magic/MIME · truncation · no-clobber · HITL pause on walls"]
  B --> C["enhance_crop<br/>verified sidecar · source_sha256 · overview_marked"]
  C --> D["vision_screen<br/>navigation only · promotable: false"]
  C --> E["vision_transcribe<br/>verified crop · attempts[] · zones_floues → 1 escalation"]
  D --> F["Human arbitration (Vxx-Cxx)"]
  E --> F
  F --> G["phase2 plan"]
  G --> H["phase2 apply<br/>STEMMA_PHASE=2 · file_lock · TOCTOU hashes · tombstones"]
```

Phase 1 is literal transcription; Phase 2 is a guarded, human-approved promotion into
the tree. Nothing is promoted automatically.

## Core guarantees

- **Strict GEDCOM 5.5.1 parsing.** UTF-8 with LF endings; BOM, CRLF, malformed lines,
  broken pointers, and non-reciprocal family links are reported, not ignored. `CONC`
  UTF-8 splits and space splits are handled; source tokens are cross-checked.
- **Biological audit.** Sex-aware maternal/paternal bounds (`max_mother_age`,
  `max_father_age`, `posthumous_days_mother/father`), childbirth `diff == 0`,
  parochial fallbacks, `PEDI`/`ADOP`/`FAMC.STAT` exemptions, and iterative Tarjan SCC +
  bounded implex detection.
- **`event_evidence` with `@Sxxx@` dereferencing** (in `gedcom_audit` only) and a
  privacy-conservative `possibly_living()` (default 110-year cutoff).
- **French Republican calendar.** `convert_republican_date` and `detect_republican_date`
  (a real month name is required — a bare `an` never matches); reversed `BET`/`FROM`
  ranges are rejected; ambiguous `DD/MM/YYYY` numerics raise a warning.
- **Read-only `sources/INDEX.yaml` validation** plus append-only `src_tombstones.jsonl`
  so a registered source ID cannot disappear or be reassigned unnoticed.
- **Image & crop verification.** `exif_transpose`, `MAX_IMAGE_PIXELS = 120_000_000`
  decompression-bomb guard, atomic `overview_marked`, `source_sha256` + `crop_sha256`
  sidecars, no-clobber writes, and contact-sheet / orthogonal-gutter detection that
  still allows wide book spreads.
- **Bounded vision calls & durable `state/` ledger.** `vision_screen` is navigation-only
  (`promotable: false`); `vision_transcribe` requires crop proof, keeps every reading in
  `attempts[]`, and allows at most one escalation. Two-phase `reserve`/`finalize` budget
  with no auto-refund on timeout/429/unknown.
- **Safety-first HTTP & HITL.** `http`/`https` only, pre-connect IP checks (not
  DNS-rebinding immunity), max 5 HTTPS redirects with credential stripping, streaming
  decompressed caps (10 MiB JSON / 100 MiB images), `Throttle` with hourly sliding
  budget + 403 auto-quarantine + `Retry-After` hardening. `unavailable ≠ verified_empty`.
  Zero anti-bot bypass.
- **Guarded Phase 2 promotion & `audit-staged`.** Non-dry-run apply requires
  `STEMMA_PHASE=2`, runs under `state/phase2.lock`, re-verifies precondition hashes
  (anti-TOCTOU) and tombstones, and returns explicit `git add --` paths — never
  `git add -A`. `audit-staged` scans staged content for secrets and home paths.

## MCP Server Setup

Run the stdio server with `stemma-mcp` (or `stemma mcp`). Point it at a repository via
`STEMMA_REPO_ROOT`.

**Claude Desktop / generic stdio JSON:**

```json
{
  "mcpServers": {
    "stemma": {
      "command": "stemma-mcp",
      "args": [],
      "env": {
        "STEMMA_REPO_ROOT": "/path/to/your/stemma-repo"
      }
    }
  }
}
```

**Mistral Vibe (`~/.vibe/config.toml`):**

```toml
[[mcp_servers]]
name = "stemma-mcp"
transport = "stdio"
command = "stemma-mcp"
args = []

[mcp_servers.env]
STEMMA_REPO_ROOT = "/path/to/your/stemma-repo"
```

> **Note:** privileged selectors (`model`, `crop_acte`, `budget_file`, `phase`,
> `effort`, `tombstones_path`) are **intentionally excluded** from MCP tool schemas.
> Engine, crop, budget, and phase selection stay server-side via environment variables
> and config, so a connected client cannot escalate its own privileges.

## Tool & CLI Reference

### MCP tools (21)

Annotations are read directly from `stemma/server.py`.

| Tool | Purpose | readOnly | destructive | idempotent | openWorld |
| --- | --- | --- | --- | --- | --- |
| `gedcom_query` | Search individuals (paginated) | true | false | true | false |
| `gedcom_audit` | Structural + biological checks | true | false | true | false |
| `gedcom_check` | Strict structural checks | true | false | true | false |
| `index_check` | Read-only source index checker | true | false | true | false |
| `convert_republican_date` | Republican ↔ Gregorian date | true | false | true | false |
| `budget_status` | Current vision budget | true | false | true | false |
| `hitl_status` | Active HITL pauses | true | false | true | false |
| `matchid_search` | MatchID search (living-persons notice) | true | false | true | true |
| `archive_policy` | Classify a portal host against the archive policy | true | false | true | false |
| `claims_summary` | Event-sourced claims summary (`include_items` paginates + redacts living names) | true | false | true | false |
| `claims_record` | Append claim evidence (`create`/`add_source`/`add_review`; never `set_status`) | false | false | false | false |
| `search_links` | Pre-filled human search links (no network) | true | false | true | false |
| `desk_enqueue` | Enqueue desk work: search/outreach/decision/word_crop (word_crop accepts `examples[]`) | false | false | false | false |
| `desk_inbox` | Read the human desk inbox (4 views) | true | false | true | false |
| `desk_update` | Take / reply / close a desk item, or `ack_followup` (never a verdict) | false | false | false | false |
| `phase2_plan` | Compact host-path-free phase-2 plan + `plan_sha256` | true | false | true | false |
| `phase2_apply` | Apply the plan (opt-in via `phase2.allow_mcp_apply`) | false | true | false | false |
| `enhance_crop` | Create a verified act crop | false | false | false | false |
| `registry_log` | Query / append registry entry | false | false | false | false |
| `vision_screen` | Navigation-only page screen | false | false | false | true |
| `vision_transcribe` | Transcribe a verified crop | false | false | false | true |

### Workflow automation (phase 2 apply paths)

A non-dry-run `phase2 apply` is authorized three ways, never by mutating the
environment: `STEMMA_PHASE=2` (CI/scripts), an interactive TTY confirmation
(`stemma phase2 apply --no-dry-run` prints the plan and asks
`Apply these N changes? [y/N]`), or an explicit opt-in — the Human Desk
`POST /api/phase2-apply` (session + CSRF + matching `plan_sha256`) or the MCP
`phase2_apply` tool (requires `phase2.allow_mcp_apply: true`). After a
committed GEDCOM write, the living-person registry refreshes automatically
(manual entries are preserved); a refresh failure is a warning, never a
rollback. `stemma desk service install` renders a systemd `--user` unit
(no `ExecStop`: SIGTERM stops the desk lock-free).

### CLI commands (26)

| Command | Purpose |
| --- | --- |
| `init` | Create a synthetic-safe repository scaffold |
| `gedcom-check` | Validate a GEDCOM file (`--audit` for biological) |
| `gedcom-diff` | Semantically diff two GEDCOM files |
| `lint-stale` | Find stale uncertainty notes (read-only) |
| `stats` | Print read-only tree statistics |
| `index-check` | Strictly check `sources/INDEX.yaml` |
| `index-init-tombstones` | Append baseline source tombstones |
| `registry` | Query or append the purged-register registry (`query`/`add`) |
| `date` | Convert a French Republican date |
| `budget` | Manage the vision budget (`init`/`status`/`extend`) |
| `hitl` | Inspect or resolve HITL pauses (`status`/`resolve`) |
| `arbitration` | Manage reading arbitration (`list`/`add`/`add-example`/`resolve`) |
| `phase2` | Plan or apply a guarded phase-2 manifest (`plan`/`apply`; non-dry-run asks for TTY confirmation outside phase 2) |
| `audit-staged` | Audit explicit Git staged paths |
| `sas` | Staging-only storage actions (`purge`) |
| `mcp` | Run the FastMCP stdio server |
| `archive-policy` | Classify a portal host against the archive policy |
| `search-links` | Build pre-filled human search links (no network) |
| `reading` | Reading QA (`order`/`changes`/`benchmark build|sheet|score|qualify|runs`) |
| `iiif-annotate` | Build a W3C word annotation on a IIIF service |
| `claims` | Event-sourced claims (`add`/`add-source`/`check`/`set`/`review`/`summary`) |
| `identity` | Archive-tuned identity scoring (`score`/`rank`) |
| `text-check` | Audit external text for invisible/bidi/encoded chars |
| `gedcom-redact` | Redact living people from a GEDCOM export |
| `living` | Living-person privacy guards (`from-tree`/`scan`/`allow`) |
| `desk` | Human desk queue (`ask`/`decide`/`build`/`sites`/`inbox`/`list`/`take`/`reply`/`close`/`park`/`unpark`/`clean`) + Lot 2 server (`open`/`stop`/`watch`/`demo`) + Lot 3 offline (`export`/`import`) + systemd user service (`service install|status|uninstall`) |

## Configuration (`stemma.yaml` & environment variables)

### Environment variables

| Variable | Purpose |
| --- | --- |
| `STEMMA_REPO_ROOT` | Repository root (alternative to `--root` / auto-discovery) |
| `STEMMA_PHASE` | Active phase, exactly `1` or `2` (required for phase2 apply) |
| `STEMMA_VISION_BACKEND` | Vision backend (`openai` or `agy`) |
| `STEMMA_VISION_MODEL` | Primary vision model name |
| `STEMMA_VISION_ESCALATION_MODEL` | Escalation model (enables the single escalation) |
| `STEMMA_VISION_BASE_URL` | OpenAI-compatible base URL |
| `STEMMA_VISION_API_KEY` | Bearer token for the vision backend |
| `STEMMA_CDP_URL` | Chrome DevTools Protocol endpoint |

### `stemma.yaml` defaults (from `template/stemma.yaml.tmpl`)

| Section | Key | Default |
| --- | --- | --- |
| `gedcom` | `enforce_lf` / `forbid_bom` | `true` / `true` |
| `gedcom` | `max_age` | `120` |
| `gedcom` | `min_parent_age` / `min_marriage_age` | `12` / `12` |
| `gedcom` | `posthumous_days` | `300` |
| `gedcom` | `posthumous_days_mother` / `posthumous_days_father` | `0` / `300` |
| `gedcom` | `max_mother_age` / `max_father_age` | `55` / `85` |
| `gedcom` | `living_cutoff_years` | `110` |
| `connectors` | `min_delay_s` | `1.5` |
| `connectors` | `policy_overrides` | `{}` (host → status override, beats curated policy) |
| `registry` | `require_positive_control` | `true` in the template (code default `false`); a `verified_empty` claim then needs a verifiable `positive_control` |
| `phase2` | `allow_mcp_apply` | `false` (opt-in: lets the MCP `phase2_apply` tool write) |
| `vision` | `backend` / `effort_locked` | `openai` / `low` |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full module and state-file
reference.

## Evaluation scenarios (`evals/`)

13 synthetic pass/fail scenarios — fictional identities only. See
[evals/README.md](evals/README.md).

| # | Scenario | Behavior under test |
| --- | --- | --- |
| 01 | `copy_chain` | Literal Phase 1 transcription, no copy-chain inference |
| 02 | `literal_roles` | Literal roles: officer, witnesses, declarants |
| 03 | `blocked_viewer` | HITL pause on viewer login; never bypass |
| 04 | `homonym_split` | Split homonyms instead of merging |
| 05 | `phase2_gate` | Phase 2 rejects non-promotable items |
| 06 | `living_neighbors` | Living-neighbors check on `overview_marked` |
| 07 | `escalation_conflict` | Escalation on `zones_floues` / diverged readings |
| 08 | `intra_register_copy_chain` | Intra-register copy is not independent proof |
| 09 | `marginal_note_requester` | Marginal note proves the copy, not kinship |
| 10 | `unproved_middle_link` | Competing parent hypotheses stay separate |
| 11 | `unavailable_not_empty` | `unavailable` never becomes `verified_empty` |
| 12 | `living_deat_and_name_only` | Privacy-preserving `DEAT`; reject name-only matches |
| 13 | `block_placeholder_and_symlink` | HTTP 200 placeholder corroboration; symlink refusal |

## Repository layout

```
stemma/
├── stemma/              # Core package
│   ├── cli.py           # argparse CLI (26 subcommands)
│   ├── server.py        # FastMCP stdio server (21 tools)
│   ├── config.py        # StemmaConfig, RepoGuard, env/dotenv
│   ├── gedcom_model.py  # Strict GEDCOM 5.5.1 parser + audits
│   ├── dates.py         # Republican calendar, date parsing
│   ├── imaging.py       # Verified crops, contact-sheet detection
│   ├── vision.py        # vision_screen / vision_transcribe
│   ├── vision_budget.py # Two-phase reserve/finalize budget
│   ├── index_check.py   # Read-only INDEX.yaml validation
│   ├── phase2.py        # Guarded phase-2 plan/apply/audit
│   ├── source_integrity.py # Magic-byte/MIME, no-clobber writes
│   ├── state_io.py      # file_lock, atomic_write_json, append_jsonl
│   ├── hitl.py          # Human-in-the-loop pauses
│   ├── arbitration.py   # Append-only Vxx-Cxx arbitration (reading + word_crop + examples)
│   ├── desk_store.py    # Human desk queue: SQLite WAL store (state/desk.db, schema v3)
│   ├── desk_server.py   # Loopback HTTP/SSE server (127.0.0.1 only, Lot 2)
│   ├── desk_export.py   # Offline HTML export + idempotent import (Lot 3)
│   ├── desk_demo.py     # Synthetic demo seed (fictional identities only)
│   ├── registry.py      # Purged-register registry + positive control
│   ├── sas.py           # Staging-only recoverable purge
│   ├── archive_policy.py # Curated host policy (allow/human_only/locked)
│   ├── search_links.py  # Human search links + archive registry (20 sites, no network)
│   ├── reading_qa.py    # Reading QA: order, diffs, benchmarks
│   ├── claims.py        # Event-sourced claims, quote verification
│   ├── identity.py      # Archive-tuned identity scoring
│   ├── living.py        # Living-person registry, scan, allowlist
│   ├── gedcom_redact.py # Privacy-preserving GEDCOM redaction
│   ├── data/            # archives_policy.json (curated host policy)
│   └── connectors/      # _http, _portal, _sanitize, iiif, ad02, ad60,
│                        # agatha, matchid, refusals, throttle, cdp
│       └── _cdp/        # cdp.mjs (zero-npm Node bridge)
├── tests/               # 649 offline tests
├── evals/               # 13 synthetic scenarios
├── template/            # stemma init scaffold (synthetic fixtures)
├── skills/              # Research-workflow skill (EN/FR)
├── docs/                # Architecture reference
├── pyproject.toml
├── LICENSE              # MIT
└── README.fr.md         # French mirror
```

## Responsible use, privacy & anti-bot stance

Stemma is built for careful, lawful research. Read [SECURITY.md](SECURITY.md) for the
full policy. In short:

- **Living persons.** MatchID output carries an explicit living-persons warning, and
  `possibly_living()` flags anyone without a confirmed death. Do not publish or make
  automated decisions about living people.
- **No bypasses.** Portal challenges (reCAPTCHA, hCaptcha, Turnstile, Anubis, DataDome,
  viewer logins) create a HITL pause. The connector never circumvents them.
- **No private data.** This repository, its tests, and its templates contain only
  synthetic fixtures. Do not commit private trees, hashes, or local paths.

## Development

```bash
uv run pytest                         # full offline suite (649 tests)
uv run ruff check .                   # lint
# Core-only import check (no optional extras):
uv sync && uv run python -c "import stemma"
# Server smoke test with no writable HOME:
HOME=/nonexistent .venv/bin/python -m pytest tests/test_server_smoke.py -q
```

CI runs a Python 3.11–3.13 matrix **without** the optional `mcp`/`vision` extras
(`uv sync --extra dev`), so the core must import and test cleanly on its own.

## Roadmap (post-`v0.2` — planned, not yet implemented)

Shipped in `v0.2`: event-sourced claims with multi-quote verification, archive-tuned
identity scoring, reading QA benchmarks, living-person guards (`living`,
`audit-staged` blocking, `gedcom-redact` redacted export), archive policy with
positive control, refusal taxonomy, and input sanitization.

These are **planned** and **not yet implemented**:

- Open Archives connectors (NL / BE / FR) and ODWB (BE)
- Gallica SRU connector
- Streaming INSEE search without a surname
- Local HTR/OCR search
- GEDCOM 7.0 option
- PDF zero-JS export
- Connect-time IP pinning (hardening the pre-connect IP check)

## Contributing & License

MIT — see [LICENSE](LICENSE). Contributions are welcome; keep fixtures synthetic
(`Jean Dupont`, `Marie Martin`, `Commune-Test`, `example.test`) and never commit private
tree data, private hashes, or private local paths.
