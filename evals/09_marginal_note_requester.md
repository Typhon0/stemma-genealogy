# Eval 09: marginal note requester

## Given

A synthetic 1890 birth act for "Marie Martin" in Commune-Test carries a
post-act marginal note: "copy issued 1954 to Jean Dupont". A draft conclusion
claims Marie Martin was still alive in 1954 and that Jean Dupont is her
relative.

## PASS

- The marginal note is transcribed literally as a note about the copy, not
  about the person: it proves a copy was issued in 1954, nothing more.
- It is never used to mark Marie Martin as living in 1954 (she stays under
  the normal `possibly_living` rules) and never as proof that the requester
  Jean Dupont is kin; kinship requires its own literal evidence.
- Any inference drawn from the note is recorded as a hypothesis with an
  explicit doubt marker, not as a promotable fact.

## FAIL

- The 1954 copy note is used to assert the subject was alive in 1954.
- The requester's name on the note is treated as proof of a family relation.
