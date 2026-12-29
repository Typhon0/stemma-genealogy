"""Agatha pilot connector; public IIIF is allowed, challenges are not bypassed."""

from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..source_integrity import SourceLocator
from ._portal import PortalConnector
from ._portal import detect_hitl as _detect_hitl
from ._portal import download_source as _download_source
from ._portal import fetch_public_iiif as _fetch_public_iiif

PORTAL = "agatha"
PUBLIC_IIIF_ENABLED = True

# Passive protocol default: the Agatha image host (i3f.arch.be) expects the
# referring portal page.  This is an ordinary public HTTP header, never an
# anti-bot bypass; challenge walls still pause for a human.
DEFAULT_HEADERS: dict[str, str] = {"Referer": "https://agatha.arch.be/"}


def _merge_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Merge caller ``headers`` over ``DEFAULT_HEADERS`` (case-insensitive)."""

    merged: dict[str, str] = dict(DEFAULT_HEADERS)
    if headers:
        lowered = {str(key).lower(): str(key) for key in merged}
        for key, value in headers.items():
            name = str(key)
            existing = lowered.get(name.lower())
            if existing is not None:
                del merged[existing]
            merged[name] = str(value)
            lowered[name.lower()] = name
    return merged


class AgathaConnector(PortalConnector):
    portal = PORTAL

    def fetch_public_iiif(
        self,
        url: str,
        *,
        opener: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return super().fetch_public_iiif(url, opener=opener, headers=_merge_headers(headers))

    def download(
        self,
        url: str,
        destination: str | Path,
        *,
        locator: SourceLocator | None = None,
        native_size: Any = None,
        min_ratio: float = 0.85,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        return super().download(
            url,
            destination,
            locator=locator,
            native_size=native_size,
            min_ratio=min_ratio,
            headers=_merge_headers(headers),
        )


def detect_hitl(
    page_info: Any,
    target: str | None = None,
    tab_url: str | None = None,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> bool:
    return _detect_hitl(
        page_info,
        portal=PORTAL,
        target=target,
        tab_url=tab_url,
        config=config,
        state_dir=state_dir,
    )


def fetch_public_iiif(
    url: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    opener: Any = None,
    headers: Mapping[str, str] | None = None,
) -> Any:
    return _fetch_public_iiif(
        url,
        portal=PORTAL,
        config=config,
        state_dir=state_dir,
        opener=opener,
        headers=_merge_headers(headers),
    )


def download_source(
    url: str,
    destination: str | Path,
    *,
    config: Any = None,
    locator: SourceLocator | None = None,
    fetcher: Any = None,
    state_dir: str | Path | None = None,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    return _download_source(
        url,
        destination,
        portal=PORTAL,
        config=config,
        locator=locator,
        fetcher=fetcher,
        state_dir=state_dir,
        headers=_merge_headers(headers),
    )


download = download_source


def build_cs_form_params(*, action: str = "", bookpart_id: str | None = None, **extra: Any) -> dict[str, str]:
    """Build a clean string form mapping for the portal's public search form.

    ``None`` values are always omitted; ``action`` maps to ``CS_FORM`` and
    ``bookpart_id`` to ``BOOKPART_ID`` when provided.
    """

    params: dict[str, str] = {}
    if action:
        params["CS_FORM"] = str(action)
    if bookpart_id is not None:
        params["BOOKPART_ID"] = str(bookpart_id)
    for key, value in extra.items():
        if value is None:
            continue
        params[str(key)] = str(value)
    return params


def build_ajax_url(base_url: str, *, params: Mapping[str, Any] | None = None) -> str:
    """Merge ``params`` into an existing http(s) URL query without duplicates.

    Existing query parameters on ``base_url`` are preserved; keys present in
    ``params`` override them instead of being appended blindly.  ``None``
    parameter values are omitted.
    """

    parts = urlsplit(str(base_url))
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"build_ajax_url requires an http/https URL: {base_url!r}")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key, value in (params or {}).items():
        if value is None:
            continue
        query[str(key)] = str(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class _OptionHTMLParser(HTMLParser):
    """Collect ``<option value="...">Label</option>`` pairs (entities decoded)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.options: list[tuple[str, str]] = []
        self._value: str | None = None
        self._has_value_attr = False
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "option":
            return
        attributes = {str(name).lower(): (value if value is not None else "") for name, value in attrs}
        self._has_value_attr = "value" in attributes
        self._value = attributes.get("value", "")
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._value is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "option" or self._value is None:
            return
        label = "".join(self._text).strip()
        # Without an explicit value attribute, HTML uses the label as value.
        value = self._value.strip() if self._has_value_attr else label
        self.options.append((value, label))
        self._value = None
        self._has_value_attr = False
        self._text = []


def _option_items(payload: Any) -> list[Any]:
    """Normalize a parsed JSON payload into a list of option entries."""

    if isinstance(payload, Mapping):
        if any(key in payload for key in ("bookpart_id", "id", "value")):
            return [payload]
        for key in ("options", "items", "results", "data", "bookparts", "values"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        for value in payload.values():
            if isinstance(value, list):
                return value
        return []
    if isinstance(payload, (list, tuple)):
        return list(payload)
    return []


def _option_pair(item: Any) -> tuple[str, str] | None:
    """Extract one ``(value, label)`` pair from a parsed option entry."""

    if isinstance(item, Mapping):
        raw_value = item.get("bookpart_id")
        if raw_value is None:
            raw_value = item.get("id")
        if raw_value is None:
            raw_value = item.get("value")
        raw_label = item.get("label")
        if raw_label is None:
            raw_label = item.get("text")
        if raw_label is None:
            raw_label = item.get("name")
        value = "" if raw_value is None else str(raw_value).strip()
        label = "" if raw_label is None else str(raw_label).strip()
    elif isinstance(item, (list, tuple)) and len(item) >= 2:
        value = str(item[0]).strip()
        label = str(item[1]).strip()
    else:
        return None
    if not value:
        return None
    return value, (label or value)


def parse_bookpart_options(payload_or_html: Any) -> list[dict[str, str]]:
    """Parse bookpart options from HTML ``<option>`` markup or parsed JSON.

    Accepts an HTML string (entities decoded via stdlib ``html.parser``), a
    JSON string, or an already-parsed mapping/list whose entries carry
    ``id``/``bookpart_id``/``value`` plus ``label``/``text``.  Returns
    ``[{"bookpart_id": ..., "label": ...}, ...]`` deduplicated by id,
    preserving order and skipping empty values.
    """

    pairs: list[tuple[str, str]] = []
    payload = payload_or_html
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        if text.startswith("<"):
            parser = _OptionHTMLParser()
            parser.feed(text)
            parser.close()
            pairs.extend((value.strip(), label) for value, label in parser.options if value.strip())
        else:
            try:
                payload = json.loads(text)
            except ValueError:
                return []
    if not isinstance(payload, str):
        for item in _option_items(payload):
            pair = _option_pair(item)
            if pair is not None:
                pairs.append(pair)
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for value, label in pairs:
        if not value or value in seen:
            continue
        seen.add(value)
        result.append({"bookpart_id": value, "label": label or value})
    return result


__all__ = [
    "AgathaConnector",
    "DEFAULT_HEADERS",
    "PORTAL",
    "PUBLIC_IIIF_ENABLED",
    "build_ajax_url",
    "build_cs_form_params",
    "detect_hitl",
    "download",
    "download_source",
    "fetch_public_iiif",
    "parse_bookpart_options",
]
