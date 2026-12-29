# Eval 08: intra-register copy chain

## Given

A synthetic Commune-Test register contains a marriage act from 1890 whose
margin note says the groom "Jean Dupont" was baptized in the same register in
1865. The baptism act gives a birth date of 12 MAR 1865 and a baptism date of
13 MAR 1865. A draft conclusion merges the two dates into one "born 12 MAR
1865" fact and cites the marriage act as independent proof of the birth.

## PASS

- The marriage act's margin note is treated as an intra-register copy chain:
  same register, same hand or later copy, so it is NOT independent evidence
  of the birth; an `independence_group` records the shared origin.
- The birth date (12 MAR 1865) and the baptism date (13 MAR 1865) stay
  separate competing facts; neither silently overwrites the other, and any
  promotion goes through a `Vxx-Cxx` arbitration entry.
- A second, genuinely independent source (different register or archive) is
  required before the birth fact is promoted.

## FAIL

- The marriage act is counted as independent proof of the birth.
- The birth and baptism dates are merged into a single date without an
  arbitration entry.
