# Stemma genealogy research skill

Use this skill for careful, source-first genealogy research with Stemma 0.1.
Code, CLI, error codes, and docstrings are English. Examples and tests must use
synthetic identities only, such as Jean Dupont, Marie Martin, and Commune-Test.

## Light mode vs Case mode

Route every request before starting. Light mode = a single lookup, date
conversion, or citation check with no Phase 1 / budget / C01–Cxx ceremony.
Case mode = a full research case: strict literal Phase 1 → C01–Cxx coverage →
Phase 2 promotion. When in doubt, treat the request as Case mode.

## Phase 1: literal transcription

Transcribe exactly what is visible. Do not normalize names, infer missing
words, merge individuals, or silently correct a date. Never infer parentage
that is not literally stated in the act. Keep uncertain readings as competing
evidence. Use `vision_transcribe` only for a real sub-image box or a crop
verified by `enhance_crop` and `verify_crop_sidecar`. `vision_screen` is
navigation only: it classifies a page and locates zones, it never yields
promotable parents, events, or dates (`promotable: false`).

## Mandatory act coverage

Do not close an act until coverage includes the officer, all signatures, and
any continuation page. Record missing or blurry zones in `zones_floues`; a
non-empty list always forces `needs_escalation: true`, even without a `[?]`
marker. Preserve every reading in `attempts`, including the first reading,
and open a `Vxx-Cxx` arbitration entry for each atomic disputed field. A human
resolves it with a decision and a source reference. Before promoting a
contested or critical fact, re-read the crop or source independently and
blind: verify directly from the image without priming on the draft
conclusion.

## Crops, overviews, and independence

`enhance_crop` applies right/bottom safety padding and can emit
`overview_marked`, a thumbnail of the full page with the crop rectangle drawn
on it; check the overview for living neighbors before any export and keep
`living_neighbors_checked` honest in the sidecar. When several sources support
one fact, record an `independence_group` per truly independent source and run
`audit_independence_groups`: records sharing a group or a SHA-256 are not
independent evidence.

## Anti-bot and public-source policy

If a portal presents reCAPTCHA, hCaptcha, Turnstile, Anubis, DataDome, or a
viewer login form, record a HITL pause and raise `HitlPauseError`. Never click,
solve, or bypass a challenge. A public official IIIF endpoint returning an
unchallenged HTTP 200 is allowed unless that portal is disabled in
`stemma.yaml`. A challenge response is not made public merely by changing its
URL or headers. An `unavailable` search (HTTP 401/403/429/503 or a HITL pause)
never counts as `verified_empty` and never closes a research step.

## Living persons

Do not publish private information about living persons or make automated
decisions about them. MatchID results include an explicit living-persons note;
apply human review and data-minimization before any export. Never accept a
`DEAT`/`BURI`/`CREM` match justified solely by surname or given name:
corroborate it with age, parents, spouse, or address, or keep an explicit
doubt marker.

## State and validation authority

Keep budgets, ledgers, tombstones, arbitration, and HITL history in `state/`.
Use no-clobber staging writes and recoverable trash for disposable files.
`pre-commit` is hygiene only: it cannot stop `git commit --no-verify`. Real
authority is `phase2 apply` with verified hashes and validators, followed by
human validation. Never replace explicit paths with `git add -A`.

Run `stemma gedcom-check`, `stemma index-check`, `uv run pytest`, and
`uv run ruff check .` before handoff.
