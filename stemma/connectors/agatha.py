"""Agatha pilot connector; public IIIF is allowed, challenges are not bypassed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..source_integrity import SourceLocator
from ._portal import PortalConnector
from ._portal import detect_hitl as _detect_hitl
from ._portal import download_source as _download_source
from ._portal import fetch_public_iiif as _fetch_public_iiif

PORTAL = "agatha"
PUBLIC_IIIF_ENABLED = True


class AgathaConnector(PortalConnector):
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
) -> dict[str, Any]:
    return _download_source(
        url,
        destination,
        portal=PORTAL,
        config=config,
        locator=locator,
        fetcher=fetcher,
        state_dir=state_dir,
    )


download = download_source

__all__ = [
    "AgathaConnector",
    "PORTAL",
    "PUBLIC_IIIF_ENABLED",
    "detect_hitl",
    "download",
    "download_source",
    "fetch_public_iiif",
]
