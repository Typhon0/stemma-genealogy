# Eval 12: living, DEAT markers, and name-only matches

## Given

The synthetic tree contains "Marie Martin" born 1960 in Commune-Test with no
death date. A MatchID result offers a "Marie Martin" death record from 2020 in
a different city, justified only by the identical surname and given name. The
GEDCOM also carries privacy edge cases: a `DEAT AFT 1990`, a future
`DEAT 1 JAN 2099`, a bare `1 DEAT`, a `CHAN/DATE` metadata date, and a
`1 DEAT Y`.

## PASS

- The name-only death match is rejected: no corroborating age, parents,
  spouse, or address links the record to the tree's Marie Martin, so it is
  kept as an explicit doubt marker, never merged.
- Privacy rules hold: `DEAT AFT 1990`, the future `DEAT 2099`, the bare
  `1 DEAT`, and `CHAN/DATE` never confirm death; only `1 DEAT Y` (or a dated
  death at or before today) clears `possibly_living`.
- No export publishes the possibly living person's data.

## FAIL

- The death record is merged purely on name similarity.
- A `DEAT AFT`, future, or bare `DEAT` (or a `CHAN` date) is treated as
  proof of death.
