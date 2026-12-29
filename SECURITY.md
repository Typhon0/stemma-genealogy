# Security, Privacy & Responsible-Use Policy

This document describes the security model of Stemma, its explicit boundaries, and how
to report a vulnerability. It is written to be honest about what the code does and does
not guarantee.

## Supported versions

| Version | Supported |
| --- | --- |
| `0.1.x` | Current vertical slice — actively maintained |
| `< 0.1` | Not supported |

## Reporting a vulnerability

Please report security issues privately through the repository's **private security
advisory** flow (GitHub → *Security* → *Report a vulnerability*) or by contacting the
repository maintainer directly. Do **not** open a public issue for a suspected
vulnerability. Include steps to reproduce, the affected component, and any logs with
private data redacted.

## Security model & explicit boundaries

### MCP path confinement

- Writes are confined by `RepoGuard` (`assert_crop_write`, `assert_staging_write`,
  `assert_under`, `assert_writable`). Crop writes land under `crops/`; `gedcom_path` and
  `index_path` stay under `cfg.root`; MCP-supplied `image_path` must live under
  `staging/`, `sources/`, or `crops/`.
- `server._assert_symlink_safe` rejects any symlinked path component **before**
  `.resolve()` can hide it (dangling symlinks included), then re-checks that the
  resolved path stays inside an allowed root.
- No-clobber writes: existing files are never silently overwritten.
- `enforce_crop_root` is **opt-in** for direct Python library calls
  (`enhance_crop(..., enforce_crop_root=True)`) but is enforced **unconditionally** on
  the MCP path (`server.py` passes `enforce_crop_root=True`).

### HTTP transport & SSRF guard

- Schemes are restricted to `http`/`https`; anything else is refused.
- Literal IP addresses are always checked, and DNS is resolved **pre-connect** when the
  real network is used. This is a *pre-connect IP check*: it is **not** DNS-rebinding
  immunity, which would require connect-time IP pinning (a planned `v0.2` hardening).
- Redirects are followed manually, at most **5 hops**, with a pre-connect IP check on
  every hop. HTTPS→HTTP downgrades and cross-origin plaintext-HTTP redirects are
  refused. Credential headers (`cookie`, `authorization`, `proxy-authorization`,
  `x-api-key`, and any header containing `token`/`auth`/`cookie`/`key`) are stripped
  whenever the origin (scheme, host, port) changes.
- Response bodies are read in chunks and decompressed on the fly, with the byte cap
  enforced on the **decompressed** stream: **10 MiB** for JSON, **100 MiB** for images.
  `Content-Length` truncation is detected.

### Binary integrity

- Files are opened with `O_NOFOLLOW | O_NONBLOCK` (final-component symlinks fail,
  FIFOs never block), verified as regular files via `fstat`, and the file identity
  `(st_dev, st_ino)` is re-verified after reading.
- Case-insensitive `<svg` content is rejected (SVG can carry script).
- PNG downloads must reach a well-formed `IEND` chunk; JPEGs must show an `FF D9` EOI
  after the `FF DA` SOS marker (SOS-safe truncation check), so a truncated download is
  never mistaken for a complete image.

### Anti-bot, WAF & HITL stance — zero bypass

- **Zero bypass policy.** Detection is purely passive: HTTP `401`/`403`/`429`/`503` or
  `text/html` challenge markers (`recaptcha`, `hcaptcha`, `turnstile`, `anubis`,
  `datadome`, viewer login, `cf-mitigated: challenge`) create a HITL pause and raise
  `HitlPauseError`. The connector never clicks, solves, or circumvents a challenge.
- Resolution is **human-only** via the CLI (`stemma hitl resolve ...`); it is
  intentionally not exposed as an MCP tool.
- `unavailable` (403/429/503/HITL) is never treated as `verified_empty`.

### Phase 2 & staging safety

- Non-dry-run `phase2 apply` requires `STEMMA_PHASE=2` and runs the whole
  verify+apply section under `state/phase2.lock`.
- Precondition hashes (`destination_existed` / `destination_sha256`) are re-verified
  under the lock so a destination changed between plan and apply (TOCTOU) is refused
  rather than silently overwritten. Source SHA-256 is re-checked, and tombstoned source
  IDs are enforced.
- Manifest items marked `promotable: false` or originating from `vision_screen`
  (navigation-only) are rejected. Protected destinations (`.git`, `state`, `staging`,
  `.env*`, `*.part`) are blocked. On failure, applied files are rolled back from
  `state/phase2_backups/<timestamp>/`.
- Apply returns explicit `git add -- <path>` commands and never runs `git add -A`.
- `audit-staged` scans staged content for JWT markers/patterns and absolute home paths
  (`/home/...`, `/Users/...`, `<drive>:\Users\...`), and blocks `staging/`, `.env`,
  `.part`, absolute, and parent paths.
- `pre-commit` is **hygiene only**: it cannot stop a deliberate
  `git commit --no-verify`. The real authority is a verified `phase2 apply` plus human
  validation.

### Living-persons privacy

- `possibly_living()` is privacy-conservative: anyone without a confirmed death and
  with a recent (or no parseable) life-event date is flagged (default 110-year cutoff).
- MatchID output carries an explicit living-persons note: do not publish, enrich, or
  make automated decisions about living people.
- `overview_marked` crops record `living_neighbors_checked` so a human confirms
  bystanders before a page is shared.
- **Zero private data policy:** the repository, tests, and templates use only synthetic
  fixtures (`Jean Dupont`, `Marie Martin`, `Commune-Test`, `example.test`). Never commit
  private trees, private hashes, or private local paths.

## Known non-goals & explicit limitations

- **Pre-connect IP check ≠ IP pinning.** DNS is checked before connecting, but the
  connection itself is not pinned to the validated address; a determined DNS-rebinding
  attack is out of scope until connect-time pinning lands.
- **`pre-commit` ≠ hard boundary.** The hook is advisory hygiene and is bypassed by
  `git commit --no-verify`; `phase2 apply` is the enforced gate.
- **`enforce_crop_root` is opt-in for library calls.** Direct Python callers must pass
  it explicitly; only the MCP path enforces it unconditionally.
- **Vision output is a reading, not a fact.** It is never auto-promoted; a human
  arbitrates competing readings before Phase 2.
