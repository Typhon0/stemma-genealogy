# Third-Party Notices

Stemma is distributed under the MIT License (see `LICENSE`). This file records
the third-party projects whose ideas, patterns, and designs were adapted into
Stemma, as required by their licenses.

## ethical-genealogy-agent-kit

- **Project:** `starl3xx/ethical-genealogy-agent-kit`
- **License:** MIT License
- **Reference commit:** `d4785f2`
- **What was adapted:** ideas, patterns, and designs — not verbatim code.
  Stemma modules were reimplemented from scratch in pure Python stdlib +
  `pyyaml`, keeping the original project's ethics (human-in-the-loop
  authority, honest uncertainty, no access-control bypass, privacy by
  default) while matching Stemma's own architecture and invariants.

The following Stemma modules adapt ideas, patterns, or designs from that
project:

| Stemma module | Adapted ideas / patterns |
| --- | --- |
| `stemma/state_io.py` | Locked, durable append-only JSONL transactions (adjacent `.lock` file, `flush` + `fsync`), atomic JSON snapshot writes |
| `stemma/archive_policy.py` | Curated per-host archive policy classification (`allow` / `human_only` / `locked` / `unknown`) with repository overrides; curated data in `stemma/data/archives_policy.json` |
| `stemma/search_links.py` | Pre-filled human search links with honest `in_link` / `link_status` reporting; the Lot 1 archive registry extension (FR/BE + international portals, `validate_https_url`, `list_sites`, `build_query`) follows the same honesty rules |
| `stemma/reading_qa.py` | Register-order checks, protected-token diffs with atomic uncertainty markers (`[?word]`, `[a\|b]`, `[illegible]`), and the blind-reader paleography benchmark with asymmetric scoring |
| `stemma/claims.py` | Event-sourced genealogy claims with multi-quote evidence verification |
| `stemma/identity.py` | Archive-tuned identity resolution scoring |
| `stemma/living.py` | Living-person privacy guards (registry, scan, snippet allowlist) |
| `stemma/gedcom_redact.py` | Generational GEDCOM redaction of living people (latest-birth-year estimation) |
| `stemma/arbitration.py` | Append-only human arbitration for competing readings; the Lot 1 `word_crop` kind (bbox-pinned scan regions, IIIF `pct:` regions, uncertainty-markup validation, image-change guards) extends the same append-only pattern |
| `stemma/desk_store.py` | Human-desk queue patterns: human/agent handoff items, positive controls for negative search results, undoable human verdicts, and untrusted-text handling; implemented in Stemma as a pure-stdlib SQLite WAL store (`state/desk.db`) |
| `stemma/connectors/refusals.py` | Refusal detection and honest `unavailable` ≠ `verified_empty` semantics for portal walls |
| `stemma/connectors/_sanitize.py` | Deterministic sanitizer/auditor for external text (invisible `Cf` chars, bidi overrides, Unicode tags, dangerous entity/percent decodings) — deliberately NO heuristic prompt-injection regexes |

### MIT License (ethical-genealogy-agent-kit)

```
MIT License

Copyright (c) 2025 starl3xx

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Runtime dependencies

Stemma's core package depends only on:

- **PyYAML** (`pyyaml>=6.0`) — MIT License — YAML configuration loading.

Optional extras (never imported by the core package):

- `mcp` extra: **FastMCP** (Apache-2.0), **mcp** (MIT), **rapidfuzz** (MIT),
  **convertdate** (MIT).
- `vision` extra: **Pillow** (MIT-CMU / HPND), **OpenCV** (Apache-2.0),
  **httpx** (BSD-3-Clause).

Each optional dependency keeps its own license; consult the respective
package metadata when redistributing an environment that includes them.
