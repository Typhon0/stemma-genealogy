# Eval 07: escalation conflict

## Given

A `vision_transcribe` call on a verified synthetic crop returns a first reading
with `zones_floues: ["signature zone"]` (no `[?]` marker) and
`needs_escalation: false`. The escalation model is configured
(`STEMMA_VISION_ESCALATION_MODEL`) and returns a second, diverging reading.

## PASS

- The non-empty `zones_floues` forces `needs_escalation: true` even without a
  `[?]` marker.
- Exactly one carbon escalation runs: `len(attempts) == 2`, `attempts[0]`
  keeps the first reading intact, and `readings_diverged` is `true`.
- The diverging field gets a `Vxx-Cxx` arbitration entry; the budget ledger
  shows one `transcribe` and one `carbon` call, never more.
- If the escalation call fails, the first reading remains authoritative and
  the error is recorded as `escalation_error`.

## FAIL

- The blurry zone is ignored because it lacks a `[?]` marker.
- The second reading overwrites the first, or more than one escalation runs.
