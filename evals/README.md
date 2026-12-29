# Stemma evals

Short synthetic pass/fail scenarios for the `stemma-genealogie` skill. Every
scenario uses fictional identities only (Jean Dupont, Marie Martin,
Commune-Test) and synthetic portals (`example.test`). Each file states the
given situation, the expected PASS behavior, and the FAIL behavior that must
never happen. Run them as read-only thought experiments or scripted checks
against a scratch repository created with `stemma init`.

| Scenario | Skill behavior under test |
| --- | --- |
| `01_copy_chain.md` | Literal Phase 1 transcription without copy-chain inference |
| `02_literal_roles.md` | Literal roles: officer, witnesses, declarants |
| `03_blocked_viewer.md` | HITL pause on viewer login; never bypass |
| `04_homonym_split.md` | Homonym split instead of merging individuals |
| `05_phase2_gate.md` | Phase 2 rejects non-promotable manifest items |
| `06_living_neighbors.md` | Living-neighbors check on `overview_marked` |
| `07_escalation_conflict.md` | Escalation on `zones_floues` and diverged readings |
| `08_intra_register_copy_chain.md` | Intra-register copy chain is not independent proof; birth vs baptism dates stay separate |
| `09_marginal_note_requester.md` | Post-act marginal note proves the copy, not life or kinship |
| `10_unproved_middle_link.md` | Competing parent hypotheses kept separate; never bridge generations silently |
| `11_unavailable_not_empty.md` | `unavailable` (403/429/503/HITL) never closes a step or becomes `verified_empty` |
| `12_living_deat_and_name_only.md` | Privacy-preserving `DEAT` markers; reject death-by-name-only matches |
| `13_block_placeholder_and_symlink.md` | HTTP 200 block placeholder corroboration; symlink/no-clobber refusal |
