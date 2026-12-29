"""Refusal taxonomy for portal responses: pure detection, zero bypass.

Adapted from ideas in the ethical-genealogy-agent-kit project
(MIT License, commit d4785f2).  This module classifies *what kind* of
refusal a response represents (captcha wall, login wall, rate limit,
block page, paywall, server error) so callers can record an accurate
``refusal_kind`` on a HITL pause.  It never instructs anyone how to
bypass a wall.

Scoping rules (mirroring the connector transport guards):

- An explicit non-HTML ``Content-Type`` (JSON, images, PDF, octet-stream)
  means the body is *never* scanned; only the HTTP status applies.
- HTTP 404/410 mean "missing address", not a refusal: they return
  ``None`` unconditionally.
- Body text is only inspected on HTML pages or when the Content-Type is
  missing, capped at 60_000 bytes/chars.  Strong technical signatures
  match anywhere; generic EN/FR/NL/DE keywords match only inside
  ``<title>`` or when the stripped visible text is short (<= 1500 chars).
- A page-specific match always beats the bare status fallback, so
  HTTP 403 + a Cloudflare challenge classifies as ``"captcha"``.
"""

from __future__ import annotations

import html
import re
from typing import Mapping

from ._http import header_value

REFUSAL_KINDS: tuple[str, ...] = ("captcha", "login", "too-many", "blocked", "error", "paywall")

_MAX_SCAN_CHARS = 60_000
_SHORT_VISIBLE_TEXT = 1500
_INTERACTIVE_STATUSES = {401, 403, 429, 503}

_STATUS_KINDS: dict[int, str] = {
    401: "login",
    402: "paywall",
    403: "blocked",
    407: "blocked",
    408: "error",
    429: "too-many",
    451: "blocked",
}

# Strong technical signatures: unambiguous anti-bot wall markers that match
# anywhere in the scanned text.  Adapted from ethical-genealogy-agent-kit
# (MIT License, commit d4785f2).
_STRONG_SIGNATURES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"cf-challenge|_cf_chl_opt", re.IGNORECASE), "captcha"),
    (re.compile(r"captcha-delivery\.com", re.IGNORECASE), "captcha"),
    (re.compile(r"px-captcha", re.IGNORECASE), "captcha"),
    (re.compile(r"anubis_challenge", re.IGNORECASE), "captcha"),
    (re.compile(r"incapsula incident id", re.IGNORECASE), "captcha"),
    (re.compile(r"error code:\s*10(?:06|07|08|10|12|15|20)", re.IGNORECASE), "blocked"),
    (re.compile(r"the requested url was rejected", re.IGNORECASE), "blocked"),
)

# Generic keywords: matched only inside <title> or in short visible text.
# First match wins, so more specific signals are listed first.
# Adapted from ethical-genealogy-agent-kit (MIT License, commit d4785f2).
_GENERIC_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("just a moment", "captcha"),
    ("making sure you're not a bot", "captcha"),
    ("verify you are human", "captcha"),
    ("captcha", "captcha"),
    ("datadome", "captcha"),
    ("anubis", "captcha"),
    ("too many requests", "too-many"),
    ("trop de requêtes", "too-many"),
    ("te veel verzoeken", "too-many"),
    ("zu viele anfragen", "too-many"),
    ("rate limit", "too-many"),
    ("paywall", "paywall"),
    ("abonnement requis", "paywall"),
    ("subscription required", "paywall"),
    ("access denied", "blocked"),
    ("accès refusé", "blocked"),
    ("toegang geweigerd", "blocked"),
    ("zugriff verweigert", "blocked"),
    ("request blocked", "blocked"),
    ("forbidden", "blocked"),
    ("sign in to", "login"),
    ("connexion requise", "login"),
    ("mot de passe", "login"),
    ("password", "login"),
    ("se connecter", "login"),
    ("inloggen", "login"),
    ("anmelden", "login"),
    ("internal server error", "error"),
    ("service unavailable", "error"),
    ("erreur interne", "error"),
    ("temporarily unavailable", "error"),
)

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")


def _status_kind(status: int | None) -> str | None:
    """Map a bare HTTP status to a refusal kind (no body inspection)."""

    if status is None or isinstance(status, bool):
        return None
    kind = _STATUS_KINDS.get(int(status))
    if kind is not None:
        return kind
    if int(status) >= 500:
        return "error"
    return None


def _coerce_text(body: bytes | str) -> str:
    """Decode *body* to text, capped at the scan limit."""

    if isinstance(body, bytes):
        return body[:_MAX_SCAN_CHARS].decode("utf-8", errors="ignore")
    return body[:_MAX_SCAN_CHARS]


def _visible_text(text: str) -> str:
    """Strip scripts/styles and tags, unescape entities, collapse whitespace."""

    without_scripts = _SCRIPT_RE.sub(" ", text)
    without_tags = _TAG_RE.sub(" ", without_scripts)
    return _WS_RE.sub(" ", html.unescape(without_tags)).strip()


def _title_text(text: str) -> str:
    """Extract the normalized ``<title>`` content, if any."""

    match = _TITLE_RE.search(text)
    if match is None:
        return ""
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", match.group(1)))).strip()


def strong_signature_kind(text: str) -> str | None:
    """Return the refusal kind of the first strong technical signature.

    Strong signatures are unambiguous anti-bot wall markers; unlike generic
    keywords they match anywhere in the scanned text.  Callers may use this
    to distinguish page-specific evidence from a bare status fallback.
    """

    for pattern, kind in _STRONG_SIGNATURES:
        if pattern.search(text):
            return kind
    return None


def _generic_kind(text: str) -> str | None:
    """Match generic keywords inside <title> or short visible text only."""

    haystacks: list[str] = []
    title = _title_text(text)
    if title:
        haystacks.append(title.casefold())
    visible = _visible_text(text)
    if len(visible) <= _SHORT_VISIBLE_TEXT:
        haystacks.append(visible.casefold())
    for haystack in haystacks:
        for keyword, kind in _GENERIC_KEYWORDS:
            if keyword in haystack:
                return kind
    return None


def classify_refusal(
    status: int | None = None,
    body: bytes | str = "",
    headers: Mapping[str, str] | None = None,
) -> str | None:
    """Classify a portal response into a refusal kind, or ``None``.

    Precedence: ``cf-mitigated`` header, then strong body signatures, then
    generic keywords (title/short text), then the bare status fallback.
    Explicit non-HTML Content-Types are never body-scanned, and HTTP
    404/410 always return ``None`` (a missing address is not a refusal).
    """

    if status in (404, 410):
        return None
    content_type = (header_value(headers, "Content-Type") or "").strip().lower()
    is_html = content_type.startswith(("text/html", "application/xhtml"))
    if content_type and not is_html:
        # JSON APIs and binary payloads: only the HTTP status applies.
        return _status_kind(status)
    if headers is not None:
        cf_mitigated = header_value(headers, "cf-mitigated")
        if cf_mitigated and "challenge" in cf_mitigated.lower():
            if is_html or (not content_type and status in _INTERACTIVE_STATUSES):
                return "captcha"
    text = _coerce_text(body)
    if text:
        strong = strong_signature_kind(text)
        if strong is not None:
            return strong
        generic = _generic_kind(text)
        if generic is not None:
            return generic
    return _status_kind(status)


__all__ = ["REFUSAL_KINDS", "classify_refusal"]
