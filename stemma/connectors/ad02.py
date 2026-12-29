"""AD02 pilot connector with the shared public/HITL safety policy."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from ..config import StemmaConfig
from ..hitl import HitlPauseError, get_active_pauses, has_active_pause
from ..source_integrity import SourceLocator
from ._portal import PortalConnector
from ._portal import detect_hitl as _detect_hitl
from ._portal import download_source as _download_source
from ._portal import fetch_public_iiif as _fetch_public_iiif

PORTAL = "ad02"
PUBLIC_IIIF_ENABLED = True


class AD02Connector(PortalConnector):
    portal = PORTAL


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
        headers=headers,
    )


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


def fetch_via_cdp(
    cdp_client: Any,
    url: str,
    destination: str | Path,
    *,
    locator: SourceLocator | None = None,
    target_id: str | None = None,
    url_match: str | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
    native_size: Any = None,
    min_ratio: float = 0.85,
) -> dict[str, Any]:
    """Fetch one public source through an attached, human-operated CDP page.

    Zero bypass: an already-active HITL pause raises before any CDP call, the
    current page HTML is inspected for challenge walls (Anubis/CAPTCHA/login)
    before the image fetch, and the image response itself goes through
    :func:`_portal.download_source`, so interactive statuses (401/403/429),
    HTML challenges returned by the image URL, magic/MIME/truncation
    validation, dedup, no-clobber writes, and the download ledger are all
    enforced exactly as on the plain-HTTP path.
    """

    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    target = locator.record if locator else None
    # Pre-check: an active pause blocks everything, before any CDP call.
    if has_active_pause(PORTAL, target=target, config=cfg, state_dir=state_dir):
        active = get_active_pauses(PORTAL, config=cfg, state_dir=state_dir)
        existing = next((pause for pause in active if target is None or pause.get("target") == target), None)
        raise HitlPauseError(
            existing
            or {
                "portal": PORTAL,
                "target": target,
                "message": f"Human intervention required for {PORTAL}; no automatic bypass will be attempted",
            }
        )
    # Inspect the current page HTML for interactive walls (pure detection).
    page_html = cdp_client.eval("document.documentElement.outerHTML", target_id=target_id, url_match=url_match)
    _detect_hitl(
        {"html": page_html, "url": url},
        portal=PORTAL,
        target=target,
        tab_url=url,
        config=cfg,
        state_dir=state_dir,
    )
    # The injected fetcher keeps the historical 1-argument signature; the CDP
    # page supplies its own browser context (cookies, Referer) for the fetch.
    return _download_source(
        url,
        destination,
        portal=PORTAL,
        config=cfg,
        locator=locator,
        fetcher=lambda u: cdp_client.fetch_binary_response(u, target_id=target_id, url_match=url_match),
        state_dir=state_dir,
        native_size=native_size,
        min_ratio=min_ratio,
    )


download = download_source

__all__ = [
    "AD02Connector",
    "PORTAL",
    "PUBLIC_IIIF_ENABLED",
    "detect_hitl",
    "download",
    "download_source",
    "fetch_public_iiif",
    "fetch_via_cdp",
]
