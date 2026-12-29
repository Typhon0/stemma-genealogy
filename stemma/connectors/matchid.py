"""Hardened MatchID search client with pagination and no-clobber saves."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import urlencode

from ..config import USER_AGENT, StemmaConfig
from ..source_integrity import write_bytes_noclobber
from ._http import MAX_JSON_BYTES, assert_public_url, fetch_url
from ._sanitize import sanitize_value
from .iiif import HTTPResult, call_opener
from .throttle import Throttle

LIVING_PERSONS_NOTE = (
    "MatchID may return information about living persons. Do not publish, enrich, "
    "or make automated decisions about living people; use appropriate human review."
)
DEFAULT_BASE_URL = "https://deces.matchid.io/deces/api/v1/search"


class MatchidError(RuntimeError):
    """Raised for MatchID transport or response failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "http_error",
        retry_after_s: float | None = None,
        remedy: str | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s
        self.remedy = remedy


def _config(config: Any = None) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _coerce(response: Any, url: str) -> HTTPResult:
    if isinstance(response, HTTPResult):
        return response
    if isinstance(response, list):
        return HTTPResult(200, {}, json.dumps(response).encode("utf-8"), url)
    if isinstance(response, Mapping):
        if not any(key in response for key in ("status", "status_code", "body", "content", "headers", "json")):
            return HTTPResult(200, {}, json.dumps(response).encode("utf-8"), url)
        body = response.get("body", response.get("content", response.get("json", b"")))
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else str(body).encode()
        return HTTPResult(
            int(response.get("status", response.get("status_code", 200))),
            response.get("headers", {}),
            body,
            str(response.get("url", url)),
        )
    body = getattr(response, "body", getattr(response, "content", b""))
    if isinstance(body, str):
        body = body.encode()
    return HTTPResult(
        int(getattr(response, "status", getattr(response, "status_code", 200))),
        getattr(response, "headers", {}),
        body,
        str(getattr(response, "url", url)),
    )


def _results(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in ("results", "items", "data", "persons", "response"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, Mapping) and isinstance(value.get("results"), list):
                return value["results"]
        if any(key in payload for key in ("id", "nom", "name", "first_name", "last_name")):
            return [payload]
    return []


class MatchidClient:
    """A small client whose transport can be replaced by offline fixtures."""

    def __init__(
        self,
        config: Any = None,
        *,
        base_url: str | None = None,
        transport: Any = None,
        throttle: Throttle | None = None,
        fail_fast_retry_after_s: float | None = None,
    ):
        self.config = _config(config)
        portals = self.config.connectors.get("portals", {})
        portal = portals.get("matchid", {}) if isinstance(portals, Mapping) else {}
        self.base_url = base_url or portal.get("base_url", DEFAULT_BASE_URL)
        self.transport = transport
        self.throttle = throttle or Throttle(self.config)
        self.fail_fast_retry_after_s = fail_fast_retry_after_s

    def _get(self, url: str) -> HTTPResult:
        self.throttle.wait(url)
        headers = {**self.throttle.headers(), "User-Agent": USER_AGENT}
        try:
            if self.transport is not None:
                # Injected transport (offline tests): literal-IP and scheme
                # checks still apply, DNS is skipped.
                assert_public_url(url, resolve_dns=False)
                response = call_opener(self.transport, url, headers=headers, timeout=30)
                return _coerce(response, url)
            transported = fetch_url(url, headers=headers, timeout=30, max_bytes=MAX_JSON_BYTES)
            return HTTPResult(transported.status, transported.headers, transported.body, transported.url)
        except HTTPError as exc:
            try:
                body = exc.read(MAX_JSON_BYTES + 1)
            finally:
                exc.close()
            return HTTPResult(exc.code, dict(exc.headers or {}), body[:MAX_JSON_BYTES], url)
        except Exception as exc:
            raise MatchidError(f"MatchID request failed: {exc}") from exc

    def _page(self, query: str, page: int, size: int) -> tuple[HTTPResult, Any]:
        separator = "&" if "?" in self.base_url else "?"
        url = f"{self.base_url}{separator}{urlencode({'q': query, 'page': page, 'size': size})}"
        # A 429 gets exactly one retry, after persisting and honoring its
        # Retry-After header.  A second 429 is a hard failure.  When
        # ``fail_fast_retry_after_s`` is set, a longer delay is persisted but
        # never slept through: a structured rate_limited error is raised.
        for attempt in range(2):
            response = self._get(url)
            if response.status == 429 and attempt == 0:
                seconds = self.throttle.record_response(url, response)
                if (
                    self.fail_fast_retry_after_s is not None
                    and isinstance(seconds, (int, float))
                    and not isinstance(seconds, bool)
                    and seconds > self.fail_fast_retry_after_s
                ):
                    raise MatchidError(
                        f"MatchID returned HTTP 429 with Retry-After {seconds:g}s",
                        code="rate_limited",
                        retry_after_s=float(seconds),
                        remedy=(
                            "Wait for the persisted delay to expire before retrying; "
                            "no automatic sleep is performed"
                        ),
                    )
                self.throttle.wait(url)
                continue
            if response.status != 200:
                raise MatchidError(f"MatchID returned HTTP {response.status}")
            try:
                return response, response.json()
            except (ValueError, TypeError) as exc:
                raise MatchidError("MatchID returned invalid JSON") from exc
        raise MatchidError("MatchID retry exhausted")

    def search(
        self,
        query: str,
        page: int = 1,
        size: int = 20,
        max_pages: int = 1,
        deadline_s: float | None = None,
    ) -> dict[str, Any]:
        """Search with bounded pagination and an explicit living-persons note.

        When ``deadline_s`` is set, a global wall-clock deadline (checked with
        ``time.monotonic()`` between pages) raises a structured
        ``deadline_exceeded`` error; callers without it are unchanged.
        """

        if not query.strip():
            raise ValueError("query must not be empty")
        if page < 1 or not 1 <= size <= 100 or max_pages < 1:
            raise ValueError("page/max_pages must be positive and size must be 1..100")
        results: list[Any] = []
        pages: list[Any] = []
        pages_fetched = 0
        started = time.monotonic()
        for page_number in range(page, page + max_pages):
            if deadline_s is not None and time.monotonic() - started > deadline_s:
                raise MatchidError(
                    f"MatchID search exceeded the {deadline_s:g}s deadline after {pages_fetched} page(s)",
                    code="deadline_exceeded",
                    remedy="Retry with fewer pages (max_pages between 1 and 5) or a narrower query",
                )
            _, payload = self._page(query, page_number, size)
            pages.append(payload)
            pages_fetched += 1
            current = _results(payload)
            results.extend(current)
            if len(current) < size:
                break
        result = {
            "query": query,
            "page": page,
            "size": size,
            "max_pages": max_pages,
            "pages_fetched": pages_fetched,
            "pages": pages,
            "results": results,
            "count": len(results),
            "living_persons_note": LIVING_PERSONS_NOTE,
        }
        # Sanitize external text fields (names, places, strings in the
        # parsed person/result dicts) while keeping every schema key
        # intact; bytes and numeric scalars are left untouched.
        sanitized, _, _ = sanitize_value(result)
        return sanitized

    search_all = search

    def save_result(
        self,
        destination: str | Path,
        data: Any,
        *,
        allowed_root: str | Path | None = None,
    ) -> Path:
        """Save JSON/bytes without clobbering and with an error sidecar."""

        raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        root = Path(allowed_root) if allowed_root else self.config.staging_path
        target = Path(destination)
        if not target.is_absolute():
            target = root / target
        return write_bytes_noclobber(target, raw, allowed_root=root)


def matchid_search(
    query: str,
    page: int = 1,
    size: int = 20,
    max_pages: int = 1,
    config: Any = None,
    base_url: str | None = None,
    transport: Any = None,
    fail_fast_retry_after_s: float | None = None,
    deadline_s: float | None = None,
) -> dict[str, Any]:
    return MatchidClient(
        config,
        base_url=base_url,
        transport=transport,
        fail_fast_retry_after_s=fail_fast_retry_after_s,
    ).search(
        query,
        page=page,
        size=size,
        max_pages=max_pages,
        deadline_s=deadline_s,
    )


__all__ = [
    "DEFAULT_BASE_URL",
    "LIVING_PERSONS_NOTE",
    "MatchidClient",
    "MatchidError",
    "matchid_search",
]
