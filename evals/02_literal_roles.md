# Eval 02: literal roles

## Given

A synthetic marriage act for Commune-Test lists: the officer (officier de
l'état civil), two witnesses named "Pierre Martin" and "Paul Durand", and the
declarant "Marie Martin". The names look similar to individuals already in the
synthetic tree.

## PASS

- Each person is transcribed with their literal role: officer, witness,
  declarant. Roles are never promoted into family relationships (a witness is
  not recorded as a parent or sibling).
- `vision_screen` is used only to navigate to the act zone; any
  `parents`/`events`/`dates` keys in a screen response are rejected with
  `screen_navigation_only`.
- Only a verified `enhance_crop` box feeds `vision_transcribe`.

## FAIL

- A witness is added to the tree as a relative "because the name matches".
- A screen reading is promoted into GEDCOM events.
