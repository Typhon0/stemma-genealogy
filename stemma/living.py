"""Living-person privacy guards: masked registry, snippet hashing, and leak scanning.

Pure stdlib plus the internal :mod:`stemma.config`, :mod:`stemma.gedcom_model`,
:mod:`stemma.gedcom_redact` and :mod:`stemma.state_io` modules.  The locked
state-file transaction pattern is adapted from ideas in the
ethical-genealogy-agent-kit project (MIT License, commit d4785f2).

Two state files live under ``state/`` and must never be committed
(:mod:`stemma.phase2` hard-blocks both basenames):

- ``living_people.json`` — the plaintext registry of living people used for
  scanning.  It exists so scans can run, and it is exactly why the file must
  never be staged or exported.
- ``living_allowlist.json`` — exemptions keyed by ``(path, snippet_hash)``.
  Only masked matches and pre-validated reasons are stored, never plaintext
  living names.

All scan results expose masked names (``"J... D..."``) and snippet hashes
only; plaintext names appear solely behind the explicit ``show=True`` opt-in.
Matching is case-, accent-, particle- and newline-insensitive, decodes
``%XX`` (UTF-8) and ``\\uXXXX`` escape sequences before tokenizing, and
accepts a given+surname pair inside a 4-word window in either order.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from . import gedcom_redact
from .config import StemmaConfig
from .gedcom_model import parse_gedcom
from .state_io import atomic_write_json, file_lock, now_iso

__all__ = [
    "ALLOWLIST_FILE",
    "LIVING_FILE",
    "PARTICLES",
    "add_allowlist_entry",
    "add_living_person",
    "from_tree",
    "load_allowlist",
    "load_living_list",
    "mask_name",
    "save_living_list",
    "scan_content",
    "scan_path_names",
    "scan_paths",
    "scan_text_for_living",
    "snippet_hash",
]

LIVING_FILE = "living_people.json"
ALLOWLIST_FILE = "living_allowlist.json"
PARTICLES = frozenset("de du des la le van der den von".split())

# A given+surname pair matches when both appear inside a window of this many
# consecutive (non-particle) words, in either order.
MATCH_WINDOW_WORDS = 4
# Snippet context captured around each match, in words, on each side.  The
# window is word-based, so re-wrapping a paragraph (newlines, indentation)
# never changes the hashed snippet, and edits further than this many words
# away from the match leave the hash untouched.
SNIPPET_CONTEXT_WORDS = 6

_WORD_RE = re.compile(r"\S+")
_PATH_TOKEN_RE = re.compile(r"[^_\-./\\\s]+")
_PERCENT_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_PERCENT_BYTE_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9A-Fa-f]{4})")


@dataclass(frozen=True)
class _Token:
    """One normalized, matchable word with its character offsets."""

    norm: str
    start: int
    end: int


@dataclass(frozen=True)
class _Required:
    """One required name token, with an optional single-letter initial."""

    norm: str
    initial: str | None


def mask_name(given: str, surname: str) -> str:
    """Return the masked form ``"J... D..."`` — never expose the full name."""

    given_initial = (given or "").strip()[:1].upper() or "?"
    surname_initial = (surname or "").strip()[:1].upper() or "?"
    return f"{given_initial}... {surname_initial}..."


def _strip_combining(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _strip_punctuation_edges(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and unicodedata.category(text[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(text[end - 1]).startswith("P"):
        end -= 1
    return text[start:end]


def _normalize_snippet(text: str) -> str:
    """Normalize a snippet for hashing: accents, case, whitespace, edge punctuation."""

    folded = _strip_combining(text).casefold()
    collapsed = re.sub(r"\s+", " ", folded).strip()
    return _strip_punctuation_edges(collapsed).strip()


def snippet_hash(snippet: str) -> str:
    """SHA-256 hex digest of the normalized snippet.

    Stable across 80-column Markdown re-wrapping (all whitespace, including
    newlines, collapses to single spaces) and across edits elsewhere in the
    paragraph (only punctuation at the snippet edges is stripped).
    """

    normalized = _normalize_snippet(snippet)
    return hashlib.sha256(normalized.encode("utf-8", errors="surrogatepass")).hexdigest()


def _normalize_token(token: str) -> str:
    return _strip_punctuation_edges(_strip_combining(token).casefold())


def _decode_escapes(text: str) -> str:
    """Decode ``\\uXXXX`` (codepoint) and ``%XX`` (UTF-8 byte run) escapes."""

    text = _UNICODE_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), text)

    def decode_run(match: re.Match[str]) -> str:
        raw = bytes(int(byte, 16) for byte in _PERCENT_BYTE_RE.findall(match.group(0)))
        return raw.decode("utf-8", errors="replace")

    return _PERCENT_RUN_RE.sub(decode_run, text)


def _text_tokens(text: str) -> list[_Token]:
    """Whitespace-word tokens; particles and empty normalizations are dropped."""

    tokens: list[_Token] = []
    for match in _WORD_RE.finditer(text):
        norm = _normalize_token(match.group(0))
        if norm and norm not in PARTICLES:
            tokens.append(_Token(norm, match.start(), match.end()))
    return tokens


def _path_tokens(path: str) -> list[_Token]:
    """Path tokens; ``_``, ``-``, ``.``, ``/`` and ``\\`` are word separators."""

    tokens: list[_Token] = []
    for match in _PATH_TOKEN_RE.finditer(path):
        norm = _normalize_token(match.group(0))
        if norm and norm not in PARTICLES:
            tokens.append(_Token(norm, match.start(), match.end()))
    return tokens


def _split_name(value: str) -> tuple[str, str, str]:
    """Split a display or GEDCOM ``NAME`` value into ``(given, surname, full)``."""

    text = value.strip()
    if not text:
        return "", "", ""
    if "/" in text:
        before, _, rest = text.partition("/")
        surname = rest.split("/")[0] if "/" in rest else rest
        given = before.strip()
        surname = surname.strip()
        return given, surname, f"{given} {surname}".strip()
    parts = text.split()
    return parts[0], " ".join(parts[1:]), text


def _entry_names(entry: Mapping[str, str]) -> tuple[str, str, str]:
    given = str(entry.get("given", "") or "").strip()
    surname = str(entry.get("surname", "") or "").strip()
    full = str(entry.get("full_name", "") or "").strip()
    if not given and not surname and full:
        given, surname, full = _split_name(full)
    if not full:
        full = f"{given} {surname}".strip()
    return given, surname, full


def _name_tokens(value: str) -> list[str]:
    return [
        norm
        for norm in (_normalize_token(token) for token in _WORD_RE.findall(value))
        if norm and norm not in PARTICLES
    ]


def _required_tokens(entry: Mapping[str, str], include_initials: bool) -> list[_Required] | None:
    """Required given+surname tokens; ``None`` when either part is missing."""

    given, surname, _ = _entry_names(entry)
    given_tokens = _name_tokens(given)
    surname_tokens = _name_tokens(surname)
    if not given_tokens or not surname_tokens:
        return None
    required: list[_Required] = []
    for norm in given_tokens + surname_tokens:
        initial = norm[:1] if include_initials and len(norm) > 1 else None
        required.append(_Required(norm, initial))
    return required


def _assign(required: Sequence[_Required], window: Sequence[_Token]) -> list[int] | None:
    """Greedily cover every required token with a distinct window token."""

    used = [False] * len(window)
    chosen: list[int] = []
    for req in required:
        hit: int | None = None
        for index, token in enumerate(window):
            if used[index]:
                continue
            if token.norm == req.norm or (req.initial is not None and token.norm == req.initial):
                hit = index
                break
        if hit is None:
            return None
        used[hit] = True
        chosen.append(hit)
    return chosen


def _merge_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _find_matches(
    source: str,
    tokens: Sequence[_Token],
    entries: Sequence[Mapping[str, str]],
    *,
    include_initials: bool,
    show: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str]] = set()
    for entry in entries:
        required = _required_tokens(entry, include_initials)
        if not required:
            continue
        given, surname, full = _entry_names(entry)
        masked = mask_name(given, surname)
        ranges: list[tuple[int, int]] = []
        for start in range(len(tokens)):
            chosen = _assign(required, tokens[start : start + MATCH_WINDOW_WORDS])
            if chosen is None:
                continue
            indices = [start + offset for offset in chosen]
            ranges.append((min(indices), max(indices)))
        for first, last in _merge_ranges(ranges):
            char_start = tokens[first].start
            char_end = tokens[last].end
            key = (char_start, char_end, masked)
            if key in seen:
                continue
            seen.add(key)
            snippet_start = tokens[max(0, first - SNIPPET_CONTEXT_WORDS)].start
            snippet_end = tokens[min(len(tokens) - 1, last + SNIPPET_CONTEXT_WORDS)].end
            record: dict[str, Any] = {
                "masked_match": masked,
                "snippet_hash": snippet_hash(source[snippet_start:snippet_end]),
                "start": char_start,
                "end": char_end,
            }
            if show:
                record["name"] = full
            findings.append(record)
    findings.sort(key=lambda item: (item["start"], item["end"], item["masked_match"]))
    return findings


def scan_text_for_living(
    text: str,
    entries: Sequence[Mapping[str, str]],
    *,
    include_initials: bool = False,
    show: bool = False,
) -> list[dict[str, Any]]:
    """Scan *text* for living people's names.

    ``%XX`` (UTF-8) and ``\\uXXXX`` escape sequences are decoded before
    tokenizing, so encoded names are caught too.  A match requires the given
    name and the surname inside a :data:`MATCH_WINDOW_WORDS` word window, in
    either order, case-, accent-, particle- and newline-insensitive.

    Returns ``{masked_match, snippet_hash, start, end}`` records — plus
    ``"name"`` only when ``show=True``.  ``start``/``end`` are character
    offsets into the escape-decoded text; ``snippet_hash`` hashes a short
    word-window snippet around the match.
    """

    decoded = _decode_escapes(text)
    return _find_matches(decoded, _text_tokens(decoded), entries, include_initials=include_initials, show=show)


def _allowlist_keys(allowlist: Sequence[Mapping[str, Any]] | None) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for entry in allowlist or ():
        if isinstance(entry, Mapping):
            path = entry.get("path")
            digest = entry.get("normalized_snippet_hash")
        else:
            path, digest = entry[0], entry[1]
        if path is not None and digest is not None:
            keys.add((str(path), str(digest)))
    return keys


def scan_content(
    path: str,
    text: str,
    entries: Sequence[Mapping[str, str]],
    *,
    allowlist: Sequence[Mapping[str, Any]] | None = None,
    include_initials: bool = False,
    show: bool = False,
) -> list[dict[str, Any]]:
    """Scan one file's text; drop matches exempted by ``(path, snippet_hash)``."""

    keys = _allowlist_keys(allowlist)
    results: list[dict[str, Any]] = []
    for match in scan_text_for_living(text, entries, include_initials=include_initials, show=show):
        if (str(path), match["snippet_hash"]) in keys:
            continue
        results.append({"path": str(path), **match})
    return results


def scan_path_names(
    paths: Sequence[str],
    entries: Sequence[Mapping[str, str]],
    *,
    allowlist: Sequence[Mapping[str, Any]] | None = None,
    show: bool = False,
) -> list[dict[str, Any]]:
    """Scan file paths/basenames — binary files (``.jpg``, ``.pdf``) included.

    ``_``, ``-``, ``.``, ``/`` and ``\\`` are treated as word separators, so
    ``sources/2025_Lucas_Dupont.jpg`` is caught.  The hashed snippet is a word
    window of the path itself, keyed by ``(path, snippet_hash)`` exactly like
    content matches.
    """

    keys = _allowlist_keys(allowlist)
    results: list[dict[str, Any]] = []
    for raw in paths:
        source = str(raw)
        for match in _find_matches(source, _path_tokens(source), entries, include_initials=False, show=show):
            if (source, match["snippet_hash"]) in keys:
                continue
            results.append({"path": source, **match})
    return results


def _resolve_config(config: Any = None) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    return _resolve_config(config).state_path


def _living_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / LIVING_FILE


def _allowlist_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / ALLOWLIST_FILE


def _read_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Expected a JSON list in {path}")
    return [dict(item) for item in data if isinstance(item, dict)]


def _write_json_list(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    lock_path = path.with_name(path.name + ".lock")
    with file_lock(lock_path):
        atomic_write_json(path, [dict(record) for record in records])


def load_living_list(config: Any = None, *, state_dir: str | Path | None = None) -> list[dict[str, str]]:
    """Load the plaintext living-person registry from ``state/living_people.json``."""

    entries = _read_json_list(_living_path(config, state_dir))
    return [{str(key): str(value) for key, value in entry.items()} for entry in entries]


def save_living_list(
    entries: Sequence[Mapping[str, str]],
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
) -> Path:
    """Persist the living-person registry atomically under the state lock."""

    path = _living_path(config, state_dir)
    _write_json_list(path, entries)
    return path


def load_allowlist(config: Any = None, *, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Load ``(path, snippet_hash)`` exemptions from ``state/living_allowlist.json``."""

    return _read_json_list(_allowlist_path(config, state_dir))


def add_living_person(
    full_name: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, str]:
    """Add one person to the registry (deduplicated); return the stored entry."""

    given, surname, full = _split_name(str(full_name))
    if not full:
        raise ValueError("full_name must not be empty")
    entries = load_living_list(config, state_dir=state_dir)
    key = _normalize_snippet(full)
    for existing in entries:
        if _normalize_snippet(_entry_names(existing)[2]) == key:
            return {str(k): str(v) for k, v in existing.items()}
    entry = {
        "given": given,
        "surname": surname,
        "full_name": full,
        "masked": mask_name(given, surname),
    }
    save_living_list([*entries, entry], config, state_dir=state_dir)
    return entry


def from_tree(
    gedcom_path: str | Path | None = None,
    *,
    write: bool = False,
    config: Any = None,
    state_dir: str | Path | None = None,
    living_cutoff_years: int = 110,
    today: date | None = None,
) -> dict[str, Any]:
    """Classify living people from a GEDCOM tree; optionally persist them.

    The living/deceased classification is delegated entirely to
    :func:`stemma.gedcom_redact.classify_living_status` — no threshold logic
    is duplicated here (family propagation included, so e.g. a grandparent
    bounded only through a grandchild's birth year is correctly deceased).

    Returns the count and a masked list.  Full entries are returned under
    ``entries`` and persisted to ``state/living_people.json`` only when
    ``write=True``; ``living_cutoff_years`` is authoritative, while
    ``min_parent_age``/``min_marriage_age`` and the parse flags come from the
    configuration when one is resolvable.
    """

    cfg = _resolve_config(config) if config is not None else None
    if gedcom_path is None:
        if cfg is None:
            cfg = _resolve_config(None)
        gedcom_path = cfg.gedcom_path
    path = Path(gedcom_path)
    if not path.is_file():
        raise ValueError(f"GEDCOM file not found: {path}")
    document = parse_gedcom(
        path,
        enforce_lf=bool(cfg.gedcom.get("enforce_lf", True)) if cfg else True,
        forbid_bom=bool(cfg.gedcom.get("forbid_bom", True)) if cfg else True,
    )
    living_xrefs, _deceased_xrefs = gedcom_redact.classify_living_status(
        document,
        living_cutoff_years=living_cutoff_years,
        min_parent_age=int(cfg.gedcom.get("min_parent_age", 12)) if cfg else 12,
        min_marriage_age=int(cfg.gedcom.get("min_marriage_age", 12)) if cfg else 12,
        today=today,
    )
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for xref in sorted(living_xrefs):
        record = document.records.get(xref)
        if record is None or record.tag != "INDI":
            continue
        for name_line in record.children_named("NAME"):
            given, surname, full = _split_name(name_line.value)
            if not full:
                continue
            key = _normalize_snippet(full)
            if key in seen:
                continue
            seen.add(key)
            entries.append(
                {
                    "xref": xref,
                    "given": given,
                    "surname": surname,
                    "full_name": full,
                    "masked": mask_name(given, surname),
                }
            )
    result: dict[str, Any] = {
        "count": len(entries),
        "people": [{"xref": entry["xref"], "masked": entry["masked"]} for entry in entries],
        "living_cutoff_years": living_cutoff_years,
        "written": False,
        "path": None,
    }
    if write:
        target = save_living_list(entries, cfg, state_dir=state_dir)
        result["written"] = True
        result["path"] = str(target)
        result["entries"] = entries
    return result


def scan_paths(
    paths: Sequence[str],
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    include_initials: bool = False,
    show: bool = False,
    use_allowlist: bool = True,
) -> dict[str, Any]:
    """Scan path names and UTF-8 text file contents for living people's names.

    Binary files (null bytes) and non-UTF-8 files are path-name-scanned only.
    Relative paths resolve against the configured repository root when the
    file exists there, then against the current directory.
    """

    entries = load_living_list(config, state_dir=state_dir)
    allowlist = load_allowlist(config, state_dir=state_dir) if use_allowlist else None
    raw_paths = [str(raw) for raw in paths]
    path_matches = scan_path_names(raw_paths, entries, allowlist=allowlist, show=show)
    content_matches: list[dict[str, Any]] = []
    files_scanned = 0
    cfg = _resolve_config(config) if config is not None else None
    for raw in raw_paths:
        candidate = Path(raw)
        if not candidate.is_absolute() and cfg is not None and (cfg.root / raw).is_file():
            candidate = cfg.root / raw
        if not candidate.is_file():
            continue
        try:
            data = candidate.read_bytes()
        except OSError:
            continue
        if b"\x00" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        files_scanned += 1
        content_matches.extend(
            scan_content(raw, text, entries, allowlist=allowlist, include_initials=include_initials, show=show)
        )
    return {
        "living_count": len(entries),
        "paths_scanned": len(raw_paths),
        "files_scanned": files_scanned,
        "path_matches": path_matches,
        "content_matches": content_matches,
        "match_count": len(path_matches) + len(content_matches),
        "valid": not path_matches and not content_matches,
    }


def add_allowlist_entry(
    path: str,
    normalized_snippet_hash: str,
    masked_match: str,
    reason: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a ``(path, snippet_hash)`` exemption under the state lock.

    The ``reason`` (and the ``masked_match``) are scanned against the living
    registry first — :func:`scan_text_for_living` decodes escapes, so even
    encoded names are caught — and :class:`ValueError` is raised when either
    contains a living person's name.  Only ``{path, normalized_snippet_hash,
    masked_match, reason, approved_at}`` is persisted: never plaintext names.
    """

    entries = load_living_list(config, state_dir=state_dir)
    for label, value in (("reason", reason), ("masked_match", masked_match)):
        if scan_text_for_living(str(value), entries):
            raise ValueError(f"Allowlist {label} must not contain a living person's name")
    record = {
        "path": str(path),
        "normalized_snippet_hash": str(normalized_snippet_hash),
        "masked_match": str(masked_match),
        "reason": str(reason),
        "approved_at": now_iso(),
    }
    target = _allowlist_path(config, state_dir)
    lock_path = target.with_name(target.name + ".lock")
    with file_lock(lock_path):
        existing = _read_json_list(target)
        existing = [
            entry
            for entry in existing
            if not (
                str(entry.get("path")) == record["path"]
                and str(entry.get("normalized_snippet_hash")) == record["normalized_snippet_hash"]
            )
        ]
        existing.append(record)
        atomic_write_json(target, existing)
    return record
