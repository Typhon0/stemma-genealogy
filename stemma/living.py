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

A third file, ``living_people.meta.json``, is a non-sensitive sidecar
(GEDCOM mtime/size/SHA-256 + update timestamp + count) written by
``from_tree(write=True)`` so :func:`living_status` can detect a stale
registry without re-hashing the GEDCOM when its stat is unchanged.  It
contains zero names or initials.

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
from .source_integrity import sha256_file
from .state_io import atomic_write_json, file_lock, now_iso

__all__ = [
    "ALLOWLIST_FILE",
    "LIVING_FILE",
    "LIVING_META_FILE",
    "PARTICLES",
    "add_allowlist_entry",
    "add_living_person",
    "from_tree",
    "load_allowlist",
    "load_living_list",
    "living_status",
    "mask_name",
    "redact_living_text",
    "save_living_list",
    "scan_content",
    "scan_path_names",
    "scan_paths",
    "scan_text_for_living",
    "snippet_hash",
]

LIVING_FILE = "living_people.json"
LIVING_META_FILE = "living_people.meta.json"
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
        "source": "manual",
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

    With ``write=True``, existing manual entries (``"source": "manual"`` or
    legacy entries without an ``xref``) are preserved and win over
    tree-derived duplicates (the GEDCOM ``xref`` is merged in when the manual
    entry lacks one), and a non-sensitive ``living_people.meta.json``
    sidecar (GEDCOM mtime/size/SHA-256, timestamp, count) is written
    atomically next to the registry for :func:`living_status`.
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
        # Preserve manual entries (explicit "source": "manual" or legacy
        # entries without an xref): they win over tree-derived duplicates.
        merged = _merge_manual_entries(entries, load_living_list(cfg, state_dir=state_dir))
        target = save_living_list(merged, cfg, state_dir=state_dir)
        _write_meta_sidecar(target.with_name(LIVING_META_FILE), path, len(merged))
        result["written"] = True
        result["path"] = str(target)
        result["entries"] = merged
        result["count"] = len(merged)
        result["people"] = [{"xref": entry.get("xref"), "masked": entry.get("masked", "")} for entry in merged]
    return result


def _is_manual_entry(entry: Mapping[str, Any]) -> bool:
    """Manual entries survive tree refreshes: explicit source or legacy no-xref."""

    return entry.get("source") == "manual" or not entry.get("xref")


def _merge_manual_entries(
    tree_entries: Sequence[Mapping[str, Any]],
    existing_entries: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge tree-derived entries with preserved manual entries.

    Deduplication is by ``_normalize_snippet(full_name)``.  A manual entry
    always wins over the tree entry for the same person (``"source":
    "manual"`` is kept, and the GEDCOM ``xref`` is merged in when the manual
    entry lacks one); among duplicate manual entries the first one wins.
    """

    merged: list[dict[str, Any]] = [dict(entry) for entry in tree_entries]
    index_by_key: dict[str, int] = {}
    for index, entry in enumerate(merged):
        index_by_key.setdefault(_normalize_snippet(_entry_names(entry)[2]), index)
    for existing in existing_entries:
        if not _is_manual_entry(existing):
            continue
        manual = dict(existing)
        key = _normalize_snippet(_entry_names(manual)[2])
        if not key:
            merged.append(manual)
            continue
        position = index_by_key.get(key)
        if position is None:
            index_by_key[key] = len(merged)
            merged.append(manual)
            continue
        if _is_manual_entry(merged[position]):
            continue  # the first manual entry wins among duplicates
        if not manual.get("xref") and merged[position].get("xref"):
            manual["xref"] = merged[position]["xref"]
        manual.setdefault("source", "manual")
        merged[position] = manual
    return merged


def _write_meta_sidecar(meta_path: Path, gedcom_path: Path, count: int) -> None:
    """Atomically write the non-sensitive freshness sidecar (zero names)."""

    st = gedcom_path.stat()
    atomic_write_json(
        meta_path,
        {
            "gedcom_mtime_ns": int(st.st_mtime_ns),
            "gedcom_size": int(st.st_size),
            "gedcom_sha256": sha256_file(gedcom_path),
            "updated_at": now_iso(),
            "count": int(count),
        },
    )


def _status_gedcom_path(config: Any, state_dir: str | Path | None, state: Path) -> Path | None:
    """Resolve the GEDCOM path for :func:`living_status` without raising."""

    try:
        if isinstance(config, StemmaConfig):
            return config.gedcom_path
        if config is not None:
            return StemmaConfig.load(config, required=False).gedcom_path
        if state_dir is not None:
            raw_state = Path(state_dir).expanduser().resolve()
            cfg = StemmaConfig.load(raw_state, required=False)
            if cfg.config_file is not None:
                return cfg.gedcom_path
            root = raw_state.parent if raw_state.name == "state" else raw_state
            return StemmaConfig(root=root, paths={"state": str(raw_state)}).gedcom_path
        return StemmaConfig.load(None, required=False).gedcom_path
    except Exception:
        return None


def living_status(config: Any = None, *, state_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only freshness status of the living registry (zero names/initials).

    ``count`` is ALWAYS read live from ``state/living_people.json`` — never
    from the meta sidecar.  When the GEDCOM ``(st_mtime_ns, st_size)`` matches
    the sidecar, the GEDCOM is NOT re-read or re-hashed; only a stat change
    triggers a SHA-256 comparison.  Pure read-only: zero writes.
    """

    state = _state_dir(config, state_dir)
    living_path = state / LIVING_FILE
    if not living_path.is_file():
        return {"exists": False, "count": 0, "stale": True, "updated_at": None, "reason": "missing"}
    try:
        count = len(_read_json_list(living_path))
    except (OSError, ValueError):
        return {"exists": True, "count": 0, "stale": True, "updated_at": None, "reason": "unreadable"}
    meta: dict[str, Any] | None = None
    meta_path = state / LIVING_META_FILE
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            meta = None
    if meta is None:
        return {"exists": True, "count": count, "stale": True, "updated_at": None, "reason": "meta_missing"}
    updated_at = str(meta["updated_at"]) if meta.get("updated_at") else None
    gedcom_path = _status_gedcom_path(config, state_dir, state)
    if gedcom_path is None or not gedcom_path.is_file():
        return {"exists": True, "count": count, "stale": True, "updated_at": updated_at, "reason": "gedcom_missing"}
    try:
        st = gedcom_path.stat()
    except OSError:
        return {"exists": True, "count": count, "stale": True, "updated_at": updated_at, "reason": "gedcom_missing"}
    if (st.st_mtime_ns, st.st_size) == (meta.get("gedcom_mtime_ns"), meta.get("gedcom_size")):
        # Stat unchanged: trust the sidecar, never re-read/re-hash the GEDCOM.
        return {"exists": True, "count": count, "stale": False, "updated_at": updated_at, "reason": "ok"}
    try:
        digest = sha256_file(gedcom_path)
    except OSError:
        return {"exists": True, "count": count, "stale": True, "updated_at": updated_at, "reason": "gedcom_missing"}
    if digest == meta.get("gedcom_sha256"):
        return {"exists": True, "count": count, "stale": False, "updated_at": updated_at, "reason": "ok"}
    return {"exists": True, "count": count, "stale": True, "updated_at": updated_at, "reason": "gedcom_changed"}


def redact_living_text(text: str, *, config: Any = None, state_dir: str | Path | None = None) -> str:
    """Return *text* with every living person's name replaced by its mask.

    Overlap-safe: matches are sorted by ``(start, -end)`` so enclosing spans
    come first; contained spans keep the enclosing mask, while truly
    overlapping distinct masks are joined with ``" / "`` (unique labels, in
    order).  The string is rebuilt once, left to right.  Returns *text*
    unchanged when it is empty, the registry is empty, or nothing matches.
    """

    if not text:
        return text
    entries = load_living_list(config, state_dir=state_dir)
    if not entries:
        return text
    matches = scan_text_for_living(text, entries)
    if not matches:
        return text
    # scan_text_for_living offsets are into the escape-decoded text.
    decoded = _decode_escapes(text)
    ordered = sorted(matches, key=lambda match: (match["start"], -match["end"]))
    intervals: list[list[Any]] = []  # [start, end, [unique masked labels]]
    for match in ordered:
        start, end, label = match["start"], match["end"], str(match["masked_match"])
        if intervals and start < intervals[-1][1]:
            top = intervals[-1]
            if end <= top[1]:
                continue  # contained span: keep the enclosing mask only
            top[1] = end
            if label not in top[2]:
                top[2].append(label)
            continue
        intervals.append([start, end, [label]])
    parts: list[str] = []
    cursor = 0
    for start, end, labels in intervals:
        parts.append(decoded[cursor:start])
        parts.append(" / ".join(labels))
        cursor = end
    parts.append(decoded[cursor:])
    return "".join(parts)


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
