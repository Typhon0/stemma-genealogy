# Eval 10: unproved middle link

## Given

The synthetic tree shows "Jean Dupont" (born 1900, Commune-Test) with two
competing parent hypotheses: act A names "Paul Dupont" as father, act B names
"Louis Dupont". No act literally connects Jean Dupont (born 1900) to the next
generation up; a draft conclusion silently bridges the gap by picking one
father and attaching grandparents through him.

## PASS

- Both parent hypotheses stay separate competing evidence, each with its own
  literal source reference; a `Vxx-Cxx` arbitration entry records the open
  question.
- The unproved middle link is never silently bridged: no grandparent is
  attached through a hypothesis, and `PEDI`/hypothesis markers keep the
  contested links distinguishable from proven ones in the GEDCOM.
- The gedcom audit's biological checks are not used to "resolve" the choice
  between the two fathers.

## FAIL

- One father is picked silently and the generations are bridged without
  literal evidence.
- The competing hypothesis is deleted instead of preserved.
