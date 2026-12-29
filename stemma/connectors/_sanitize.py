"""Deterministic sanitizer for EXTERNAL TEXT FIELDS ONLY.

Adapted from ideas in the ethical-genealogy-agent-kit project
(MIT License, commit d4785f2).  Never call this module on binary image
or PDF payloads: it only ever processes text extracted from external
sources (portal pages, IIIF metadata, API person records).

What it does:

- Strips invisible format chars (Unicode category ``Cf``) except the
  legitimate ``U+200C`` ZWNJ and ``U+200D`` ZWJ, Unicode Tags
  (``U+E0020..U+E007E``), and bidi override/isolate controls
  (``U+202A..U+202E``, ``U+2066..U+2069``).
- Preserves normal French/European diacritics, spaces, newlines,
  punctuation, and ZWJ/ZWNJ sequences.
- ``inspect_text`` additionally audits HTML numeric/named entities and
  percent-encodings, flagging them ONLY when they decode to a dangerous
  codepoint (invisible ``Cf`` except ZWJ/ZWNJ, control char ``Cc``
  except ``\\t\\n\\r``, bidi override/isolate, or a Unicode Tag).
  Normal encodings such as ``%20``, ``%C3%A9``, ``&amp;``, ``&lt;``,
  ``&quot;`` or ``&#233;`` are never flagged.

What it deliberately does NOT do: no heuristic prompt-injection
regexes, no base64 decoding, no network access, no randomness.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote_to_bytes

_ZWNJ = "\u200c"  # ZERO WIDTH NON-JOINER (legitimate)
_ZWJ = "\u200d"  # ZERO WIDTH JOINER (legitimate)
_LEGITIMATE_CF = {_ZWNJ, _ZWJ}
_ALLOWED_CONTROLS = {"\t", "\n", "\r"}

_ENTITY_RE = re.compile(r"&(?:#[xX][0-9a-fA-F]+|#[0-9]+|[a-zA-Z][a-zA-Z0-9]*);")
_PERCENT_RE = re.compile(r"(?:%[0-9a-fA-F]{2})+")


def _char_flag(char: str) -> str | None:
    """Return the flag for a dangerous literal codepoint, else ``None``."""

    code = ord(char)
    if 0xE0020 <= code <= 0xE007E:
        return "unicode_tags"
    if 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
        return "bidi_override"
    if unicodedata.category(char) == "Cf" and char not in _LEGITIMATE_CF:
        return "invisible_cf"
    return None


def _is_dangerous_codepoint(char: str) -> str | None:
    """Flag a decoded codepoint when it is dangerous in encoded form.

    Unlike ``_char_flag`` this also covers control chars (``Cc``) except
    ``\\t\\n\\r``, because encoded controls are never legitimate content.
    """

    flag = _char_flag(char)
    if flag is not None:
        return flag
    if unicodedata.category(char) == "Cc" and char not in _ALLOWED_CONTROLS:
        return "control_char"
    return None


def sanitize_text(text: str) -> dict[str, Any]:
    """Strip dangerous invisible characters from *text*.

    Returns ``{"text": cleaned, "stripped_count": int, "flags": [...]}``
    with flags drawn from ``"invisible_cf"``, ``"unicode_tags"`` and
    ``"bidi_override"``.
    """

    if not isinstance(text, str):
        raise TypeError(f"sanitize_text expects str, got {type(text).__name__}")
    cleaned: list[str] = []
    stripped = 0
    flags: set[str] = set()
    for char in text:
        flag = _char_flag(char)
        if flag is not None:
            stripped += 1
            flags.add(flag)
            continue
        cleaned.append(char)
    return {"text": "".join(cleaned), "stripped_count": stripped, "flags": sorted(flags)}


def sanitize_value(value: Any) -> tuple[Any, int, list[str]]:
    """Recursively sanitize ``str`` values inside dicts/lists.

    Dict keys, ``bytes``, ``int``, ``float``, ``bool`` and ``None`` are
    left untouched.  Returns ``(cleaned_value, stripped_count, flags)``.
    """

    if isinstance(value, str):
        result = sanitize_text(value)
        return result["text"], result["stripped_count"], result["flags"]
    if isinstance(value, Mapping):
        total = 0
        flags: set[str] = set()
        cleaned_dict: dict[Any, Any] = {}
        for key, item in value.items():
            cleaned_item, stripped, item_flags = sanitize_value(item)
            cleaned_dict[key] = cleaned_item
            total += stripped
            flags.update(item_flags)
        return cleaned_dict, total, sorted(flags)
    if isinstance(value, (list, tuple)):
        total = 0
        flags = set()
        cleaned_items = []
        for item in value:
            cleaned_item, stripped, item_flags = sanitize_value(item)
            cleaned_items.append(cleaned_item)
            total += stripped
            flags.update(item_flags)
        return type(value)(cleaned_items), total, sorted(flags)
    return value, 0, []


def _finding(kind: str, token: str, index: int, decoded: str) -> dict[str, Any] | None:
    """Build a finding when *decoded* contains a dangerous codepoint."""

    codepoints: list[str] = []
    flags: set[str] = set()
    for char in decoded:
        flag = _is_dangerous_codepoint(char)
        if flag is not None:
            codepoints.append(f"U+{ord(char):04X}")
            flags.add(flag)
    if not codepoints:
        return None
    return {
        "kind": kind,
        "token": token,
        "index": index,
        "flag": sorted(flags)[0],
        "flags": sorted(flags),
        "codepoints": codepoints,
    }


def _inspect_entities(text: str) -> list[dict[str, Any]]:
    """Flag HTML entities that decode to a dangerous codepoint."""

    findings: list[dict[str, Any]] = []
    for match in _ENTITY_RE.finditer(text):
        token = match.group(0)
        decoded = html.unescape(token)
        if decoded == token:
            continue
        finding = _finding("html_entity", token, match.start(), decoded)
        if finding is not None:
            findings.append(finding)
    return findings


def _inspect_percent_encodings(text: str) -> list[dict[str, Any]]:
    """Flag percent-encodings that decode to a dangerous codepoint."""

    findings: list[dict[str, Any]] = []
    for match in _PERCENT_RE.finditer(text):
        token = match.group(0)
        raw = unquote_to_bytes(token)
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            # Legacy single-byte encodings: inspect each byte as a codepoint.
            decoded = raw.decode("latin-1")
        finding = _finding("percent_encoding", token, match.start(), decoded)
        if finding is not None:
            findings.append(finding)
    return findings


def inspect_text(text: str) -> dict[str, Any]:
    """Deterministic audit of external text, used by ``stemma text-check``.

    Runs ``sanitize_text`` and additionally inspects HTML entities and
    percent-encodings, flagging them only when they decode to a dangerous
    codepoint.  Returns ``{"safe", "text", "stripped_count", "flags",
    "findings"}``; ``safe`` is False when any flag or finding exists.
    """

    base = sanitize_text(text)
    findings = [*_inspect_entities(text), *_inspect_percent_encodings(text)]
    flags = set(base["flags"])
    for finding in findings:
        flags.update(finding["flags"])
    return {
        "safe": not flags,
        "text": base["text"],
        "stripped_count": base["stripped_count"],
        "flags": sorted(flags),
        "findings": findings,
    }


__all__ = ["inspect_text", "sanitize_text", "sanitize_value"]
