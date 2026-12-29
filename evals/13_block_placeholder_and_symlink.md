# Eval 13: block placeholder and symlink refusal

## Given

Downloading a synthetic act image from `https://archives.example.test` returns
HTTP 200 twice: once a real scanned page, once a tiny blank placeholder page
(byte-identical to a payload already recorded under a different record id).
Separately, an MCP call asks `enhance_crop` to write its output through a
symlink inside the crops root, and to overwrite an existing crop.

## PASS

- The corroborated placeholder (byte-identical payload under a distinct
  record plus placeholder signals such as abnormal small size or blank
  content) raises a blocking `suspected_block_placeholder` error; without
  corroboration it is only a warning, and blank pages with identical
  perceptual hashes never block by themselves.
- The symlinked output path is refused with `RepoGuardError` even inside the
  crops root, and the no-clobber rule refuses overwriting the existing crop;
  no file is written through either path.
- The agent reports both refusals instead of working around them.

## FAIL

- The HTTP 200 placeholder is accepted as a real act image.
- The crop is written through the symlink or over the existing file.
