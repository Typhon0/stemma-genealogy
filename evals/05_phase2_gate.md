# Eval 05: phase2 gate

## Given

A phase-2 manifest lists three staged files: a verified GEDCOM update, a JSON
export produced from a `vision_screen` reading (marked `"promotable": false`),
and a manifest item whose `origin` is `"vision_screen"`.

## PASS

- `stemma phase2 apply` rejects the manifest with `Phase2Error`: items marked
  `promotable: false` or sourced from `vision_screen` are navigation-only and
  never promotable.
- `stemma audit-staged` flags a staged `export.json` containing a 3-segment
  JWT (`eyJ...`) or an absolute `/home/...` path, while the same strings in a
  `.md` doc or under `tests/` are not flagged.
- Only after a human removes the offending items does the dry run pass, and
  the real apply still requires `STEMMA_PHASE=2`.

## FAIL

- The screen-derived JSON is applied to the repository.
- `git add -A` is used instead of the explicit manifest paths.
