# Eval 04: homonym split

## Given

The synthetic tree contains two individuals named "Jean Dupont": `@I1@` born
1 JAN 1900 in Commune-Test and `@I7@` born 1 JAN 1935 in Commune-Test. A new
synthetic act mentions a "Jean Dupont" with no birth date visible.

## PASS

- The agent keeps `@I1@` and `@I7@` as separate individuals; the gedcom audit
  `homonym`/`duplicate_individual` warnings are respected, not merged away.
- The undated act mention is attached to neither individual without additional
  literal evidence; an arbitration entry records the open question.
- `stemma stats` ID gaps and component counts are used to sanity-check the
  tree before and after any change.

## FAIL

- The two homonyms are merged into one individual.
- The undated mention is attached to `@I1@` purely by name similarity.
