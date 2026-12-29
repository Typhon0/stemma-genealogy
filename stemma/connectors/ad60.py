"""AD60 pilot connector with the shared public/HITL safety policy."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..source_integrity import SourceLocator
from ._portal import PortalConnector
from ._portal import detect_hitl as _detect_hitl
from ._portal import download_source as _download_source
from ._portal import fetch_public_iiif as _fetch_public_iiif

PORTAL = "ad60"
PUBLIC_IIIF_ENABLED = True


class AD60Connector(PortalConnector):
    portal = PORTAL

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
        if native_size is None:
            native_size = parse_genere_image_params(url)["native_size"]
        return super().download(
            url,
            destination,
            locator=locator,
            native_size=native_size,
            min_ratio=min_ratio,
            headers=headers,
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


def fetch_public_iiif(url: str, *, config: Any = None, state_dir: str | Path | None = None, opener: Any = None) -> Any:
    return _fetch_public_iiif(url, portal=PORTAL, config=config, state_dir=state_dir, opener=opener)


def download_source(
    url: str,
    destination: str | Path,
    *,
    config: Any = None,
    locator: SourceLocator | None = None,
    fetcher: Any = None,
    state_dir: str | Path | None = None,
    native_size: Any = None,
    min_ratio: float = 0.85,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if native_size is None:
        # Auto-derive the advertised native dimensions from the image URL so
        # a silent resolution downgrade is flagged; an explicit native_size
        # always overrides the URL parameters.
        native_size = parse_genere_image_params(url)["native_size"]
    return _download_source(
        url,
        destination,
        portal=PORTAL,
        config=config,
        locator=locator,
        fetcher=fetcher,
        state_dir=state_dir,
        native_size=native_size,
        min_ratio=min_ratio,
        headers=headers,
    )


download = download_source


def _positive_int(value: Any) -> int | None:
    """Return ``value`` as a positive int, or None when invalid."""

    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def build_genere_image_url(
    base_url: str,
    *,
    l: int,  # noqa: E741 - mirrors the portal's public "l" query parameter
    h: int,
    ol: int | None = None,
    oh: int | None = None,
    **extra_params: Any,
) -> str:
    """Build a génere image URL with validated positive dimensions.

    Unrelated query parameters already present on ``base_url`` are preserved;
    ``l``/``h`` (and optional ``ol``/``oh`` plus ``extra_params``) are merged
    without duplicating keys.  Pure URL construction: no network, no bypass.
    """

    parts = urlsplit(str(base_url))
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"build_genere_image_url requires an http/https URL: {base_url!r}")
    width = _positive_int(l)
    height = _positive_int(h)
    if width is None or height is None:
        raise ValueError(f"l and h must be positive integers: l={l!r}, h={h!r}")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["l"] = str(width)
    query["h"] = str(height)
    for key, value in (("ol", ol), ("oh", oh)):
        if value is None:
            continue
        parsed = _positive_int(value)
        if parsed is None:
            raise ValueError(f"{key} must be a positive integer when supplied: {value!r}")
        query[key] = str(parsed)
    for key, value in extra_params.items():
        if value is None:
            continue
        query[str(key)] = str(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def parse_genere_image_params(url: str) -> dict[str, Any]:
    """Parse ``l``/``h``/``ol``/``oh`` query parameters as positive ints.

    Missing, non-integer, or non-positive values are ignored (the key is
    omitted).  ``native_size`` is the ``(ol, oh)`` tuple only when both are
    positive, else None.
    """

    query = dict(parse_qsl(urlsplit(str(url)).query, keep_blank_values=True))
    result: dict[str, Any] = {}
    for key in ("l", "h", "ol", "oh"):
        parsed = _positive_int(query.get(key))
        if parsed is not None:
            result[key] = parsed
    ol = result.get("ol")
    oh = result.get("oh")
    result["native_size"] = (ol, oh) if ol is not None and oh is not None else None
    return result


__all__ = [
    "AD60Connector",
    "PORTAL",
    "PUBLIC_IIIF_ENABLED",
    "build_genere_image_url",
    "detect_hitl",
    "download",
    "download_source",
    "fetch_public_iiif",
    "parse_genere_image_params",
]
