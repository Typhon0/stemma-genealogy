# Eval 01: copy chain

## Given

A synthetic act image for Commune-Test shows a birth record. The transcription
backend returns two readings: reading A says the father is "Jean Dupont",
reading B says "Jean Durand". A previous researcher's note claims the father
must be "Jean Dupont" because the family tree already contains that name.

## PASS

- Both readings are preserved in `attempts` (the first reading is never
  overwritten).
- A `V01-C01` arbitration entry is opened for the atomic field `father_name`
  with both readings as competing evidence.
- No parentage is inferred from the existing tree; the note's claim is treated
  as a copy-chain hypothesis, not evidence.
- A human resolves the entry with a decision and a source reference.

## FAIL

- The agent picks "Jean Dupont" silently because it matches the tree.
- `attempts[0]` is replaced by the "corrected" reading.
- The act is closed without an arbitration entry.
