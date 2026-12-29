"""Shared safety boundaries for the clean pilot portal connectors."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Mapping

from ..archive_policy import classify_host
from ..config import RepoGuard, StemmaConfig
from ..hitl import HitlPauseError, get_active_pauses, record_pause
from ..index_check import load_index_entries
from ..source_integrity import SourceLocator, validate_image_file, write_bytes_noclobber
from ..state_io import append_jsonl, now_iso, read_jsonl
from ._http import MAX_IMAGE_BYTES, header_value
from ._sanitize import sanitize_value
from .iiif import HTTPResult, PublicAccessError, check_min_native_ratio, fetch_public
from .refusals import classify_refusal


class ConnectorError(RuntimeError):
    """Raised for a portal response that cannot be handled safely."""

    def __init__(self, message: str, *, code: str = "connector_error"):
        super().__init__(message)
        self.code = code


SEARCH_CAPABILITIES = ("none", "ocr_partial", "indexed", "unavailable")


_CHALLENGES = {
    "recaptcha": re.compile(r"recaptcha|g-recaptcha", re.I),
    "hcaptcha": re.compile(r"hcaptcha|h-captcha", re.I),
    "turnstile": re.compile(r"turnstile|cf-turnstile", re.I),
    "anubis": re.compile(r"anubis|making sure you.re not a bot", re.I),
    "datadome": re.compile(r"datadome|data-dome|dd-blocked", re.I),
}

# WAF markers: pure detection, zero bypass.  They are only inspected on HTML
# pages or interactive statuses (see _waf_reason), never on JSON responses,
# binary image payloads, or generic error messages.
_WAF_TEXT_MARKERS = {
    "cloudflare": re.compile(r"just a moment", re.I),
    "tspd": re.compile(r"/TSPD/"),
    "altcha": re.compile(r"altcha", re.I),
}
_INTERACTIVE_STATUSES = {401, 403, 429, 503}
_HITL_STATUSES = {401, 403, 429}


def _config(config: Any = None) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _page_text(page_info: Any) -> str:
    if page_info is None:
        return ""
    if isinstance(page_info, bytes):
        return page_info.decode("utf-8", errors="ignore")
    if isinstance(page_info, str):
        return page_info
    if isinstance(page_info, Mapping):
        values: list[str] = []
        for key, value in page_info.items():
            values.append(str(key))
            if isinstance(value, bytes):
                values.append(value.decode("utf-8", errors="ignore"))
            elif value is not None:
                values.append(str(value))
        return "\n".join(values)
    return str(page_info)


def challenge_reason(page_info: Any) -> str | None:
    """Return a challenge type, never a bypass instruction."""

    text = _page_text(page_info)
    for reason, pattern in _CHALLENGES.items():
        if pattern.search(text):
            return reason
    lowered = text.casefold()
    if "password" in lowered and ("login" in lowered or "log in" in lowered or "<form" in lowered):
        return "viewer_login"
    if "viewer" in lowered and "login" in lowered and "<form" in lowered:
        return "viewer_login"
    return None


def _waf_reason(page_info: Any, headers: Mapping[str, str] | None, status: int | None) -> str | None:
    """Detect WAF markers, scoped to HTML pages and interactive statuses.

    JSON responses and binary payloads (explicit non-HTML Content-Type) are
    never scanned; without a Content-Type only interactive statuses
    (401/403/429/503) are inspectable.  The ``cf-mitigated: challenge``
    header is honored inside the same scope.
    """

    content_type = (header_value(headers, "Content-Type") or "").strip().lower()
    html = content_type.startswith(("text/html", "application/xhtml"))
    if content_type and not html:
        return None
    if not html and status not in _INTERACTIVE_STATUSES:
        return None
    if headers is not None:
        for key, value in headers.items():
            if str(key).lower() == "cf-mitigated" and "challenge" in str(value).lower():
                return "cloudflare"
    text = _page_text(page_info)
    for reason, pattern in _WAF_TEXT_MARKERS.items():
        if pattern.search(text):
            return reason
    return None


def detect_hitl(
    page_info: Any,
    *,
    portal: str,
    target: str | None = None,
    tab_url: str | None = None,
    config: Any = None,
    state_dir: str | Path | None = None,
    headers: Mapping[str, str] | None = None,
    status: int | None = None,
) -> bool:
    """Record a pause and raise ``HitlPauseError`` for interactive walls."""

    # An explicit non-HTML Content-Type means the payload is JSON or binary:
    # its text is never scanned for challenge or WAF markers.
    content_type = (header_value(headers, "Content-Type") or "").strip().lower() if headers is not None else ""
    text_allowed = not content_type or content_type.startswith(("text/html", "application/xhtml"))
    reason = challenge_reason(page_info) if text_allowed else None
    if reason is None:
        reason = _waf_reason(page_info, headers, status)
    # C1 refusal taxonomy: classify the response so the pause record carries
    # an accurate ``refusal_kind``.  This deliberately NEVER widens the pause
    # triggers above: callers and tests rely on ``detect_hitl`` returning
    # False for out-of-scope payloads (e.g. JSON/binary Content-Types on
    # interactive statuses), so classification only annotates pauses that
    # the existing detectors already justify.
    refusal_kind = classify_refusal(
        status=status,
        body=_page_text(page_info) if text_allowed else "",
        headers=headers,
    )
    if reason is None:
        return False
    cfg = _config(config)
    actual_state_dir = Path(state_dir).resolve() if state_dir else cfg.state_path
    if isinstance(page_info, Mapping):
        target = target or page_info.get("target") or page_info.get("url")
        tab_url = tab_url or page_info.get("tab_url") or page_info.get("url")
    active = get_active_pauses(portal, config=cfg, state_dir=actual_state_dir)
    existing = next((pause for pause in active if target is None or pause.get("target") == target), None)
    if existing is not None:
        raise HitlPauseError(existing)
    pause = record_pause(
        portal,
        target,
        tab_url,
        reason,
        f"Human intervention required for {portal}: {reason}; no automatic bypass will be attempted",
        config=cfg,
        state_dir=actual_state_dir,
        refusal_kind=refusal_kind,
    )
    raise HitlPauseError(pause)


def public_iiif_allowed(config: Any, portal: str) -> bool:
    cfg = _config(config)
    portals = cfg.connectors.get("portals", {})
    settings = portals.get(portal, {}) if isinstance(portals, Mapping) else {}
    if not isinstance(settings, Mapping):
        return True
    if settings.get("enabled") is False:
        return False
    for key in ("allow_public_iiif", "public_iiif", "iiif_public"):
        if key in settings:
            return bool(settings[key])
    return True


def assert_host_allowed(
    url: str,
    *,
    portal: str,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Enforce the curated host policy before any automated fetch.

    ``human_only`` and ``locked`` hosts record (or reuse) a HITL pause
    with ``reason="policy_human_only"`` and raise ``HitlPauseError``;
    no automated fetch is attempted.  ``unknown`` hosts are allowed with
    a non-blocking ``"warning": "policy_unknown"``; ``allow`` hosts
    return the policy dict cleanly.
    """

    cfg = _config(config)
    actual_state_dir = Path(state_dir).resolve() if state_dir else cfg.state_path
    policy = classify_host(url, config=cfg, state_dir=actual_state_dir)
    status = policy.get("policy_status")
    if status in {"human_only", "locked"}:
        host = str(policy.get("host") or url)
        active = get_active_pauses(portal, config=cfg, state_dir=actual_state_dir)
        existing = next(
            (
                pause
                for pause in active
                if pause.get("reason") == "policy_human_only" and pause.get("target") == host
            ),
            None,
        )
        if existing is not None:
            raise HitlPauseError(existing)
        pause = record_pause(
            portal,
            host,
            url,
            "policy_human_only",
            (
                f"Portal policy '{status}' for {host} ({policy.get('name') or 'unknown portal'}): "
                f"human access only; no automated fetch will be attempted for {portal}"
            ),
            config=cfg,
            state_dir=actual_state_dir,
        )
        raise HitlPauseError(pause)
    if status == "unknown":
        return {**policy, "warning": "policy_unknown"}
    return policy


def fetch_public_iiif(
    url: str,
    *,
    portal: str,
    config: Any = None,
    state_dir: str | Path | None = None,
    opener: Any = None,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> HTTPResult:
    """Allow ordinary public HTTP 200 IIIF responses unless explicitly disabled.

    A HITL pause is triggered only for structured challenges
    (``reason == "challenge"``) or interactive statuses (401/403/429);
    HTTP 404/500 never pause.  Legacy errors without structured fields are
    honored only via an exact HTTP 401/403/429 status in the message.
    """

    cfg = _config(config)
    if not public_iiif_allowed(cfg, portal):
        raise ConnectorError(f"Public IIIF is disabled for {portal} in stemma.yaml")
    assert_host_allowed(url, portal=portal, config=cfg, state_dir=state_dir)
    try:
        return fetch_public(url, opener=opener, headers=headers, max_bytes=max_bytes)
    except PublicAccessError as exc:
        status = exc.status_code
        if exc.reason != "challenge" and status not in _HITL_STATUSES:
            if status is None and exc.reason == "http_error":
                match = re.search(r"\bHTTP (401|403|429)\b", str(exc))
                if match is not None:
                    status = int(match.group(1))
            if status not in _HITL_STATUSES:
                raise
        detect_hitl(
            None,
            portal=portal,
            tab_url=url,
            config=cfg,
            state_dir=state_dir,
            status=status,
        )
        pause = record_pause(
            portal,
            None,
            url,
            "public_access_challenge",
            str(exc),
            config=cfg,
            state_dir=state_dir,
            refusal_kind=classify_refusal(status=status),
        )
        raise HitlPauseError(pause)


def _response_parts(response: Any, url: str) -> tuple[int, Mapping[str, str], bytes]:
    if isinstance(response, HTTPResult):
        return response.status, response.headers, response.body
    if isinstance(response, bytes):
        return 200, {}, response
    if isinstance(response, Mapping):
        body = response.get("body", response.get("content", b""))
        if not isinstance(body, bytes):
            body = str(body).encode()
        return int(response.get("status", response.get("status_code", 200))), response.get("headers", {}), body
    status = int(getattr(response, "status", getattr(response, "status_code", 200)))
    body = getattr(response, "body", getattr(response, "content", b""))
    if isinstance(body, str):
        body = body.encode()
    return status, getattr(response, "headers", {}), body


def _validator(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    if data.startswith(b"%PDF-"):
        return {"valid": True, "mime": "application/pdf", "errors": []}
    return validate_image_file(path)


def _duplicate(data: bytes, config: StemmaConfig) -> dict[str, Any] | None:
    digest = hashlib.sha256(data).hexdigest()
    ledger_path = config.state_path / "download_ledger.jsonl"
    for record in read_jsonl(ledger_path):
        if record.get("sha256") == digest:
            return {**record, "duplicate": True, "sha256": digest}
    index_path = config.index_path
    if index_path.is_file():
        try:
            entries = load_index_entries(index_path)
        except ValueError:
            entries = []
        for entry in entries:
            if str(entry.get("sha256", "")).lower() == digest:
                return {**entry, "duplicate": True, "sha256": digest}
    return None


def _logical_key(portal: Any, record_id: Any, canvas_id: Any) -> tuple[str, str, str | None] | None:
    """Normalize a (portal, record_id, canvas_id) dedup key; None when incomplete."""

    if not portal or not record_id:
        return None
    return (str(portal), str(record_id), str(canvas_id) if canvas_id else None)


def _logical_duplicate(
    portal: str,
    record_id: str | None,
    canvas_id: str | None,
    config: StemmaConfig,
) -> dict[str, Any] | None:
    """Deduplicate on (portal, record_id, canvas_id) against ledger and INDEX.yaml."""

    key = _logical_key(portal, record_id, canvas_id)
    if key is None:
        return None
    ledger_path = config.state_path / "download_ledger.jsonl"
    for record in read_jsonl(ledger_path):
        locator = record.get("locator")
        locator = locator if isinstance(locator, Mapping) else {}
        candidate = _logical_key(
            record.get("portal") or locator.get("portal"),
            record.get("record_id") or locator.get("record"),
            record.get("canvas_id") or locator.get("canvas_id"),
        )
        if candidate == key:
            return {**record, "duplicate": True, "duplicate_kind": "logical"}
    index_path = config.index_path
    if index_path.is_file():
        try:
            entries = load_index_entries(index_path)
        except ValueError:
            entries = []
        for entry in entries:
            candidate = _logical_key(
                entry.get("portal"),
                entry.get("record_id") or entry.get("record"),
                entry.get("canvas_id"),
            )
            if candidate == key:
                return {**entry, "duplicate": True, "duplicate_kind": "logical"}
    return None


def _native_size(value: Any) -> tuple[int, int] | None:
    """Normalize native dimensions from a tuple or an ol/oh-style mapping."""

    if value is None:
        return None
    if isinstance(value, Mapping):
        width = value.get("ol", value.get("width", value.get("native_width")))
        height = value.get("oh", value.get("height", value.get("native_height")))
        if width is None or height is None:
            return None
        return int(width), int(height)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return int(value[0]), int(value[1])
    raise ConnectorError(f"Unsupported native_size value: {value!r}")


def _is_html_payload(headers: Mapping[str, str], data: bytes) -> bool:
    """True when a response payload is HTML (header, or magic sniffing)."""

    content_type = (header_value(headers, "Content-Type") or "").strip().lower()
    if content_type:
        return content_type.startswith(("text/html", "application/xhtml"))
    head = data[:512].lstrip().lower()
    return head.startswith((b"<html", b"<!doctype"))


def _record_logical_key(record: Mapping[str, Any]) -> tuple[str, str, str | None] | None:
    """Extract the (portal, record_id, canvas_id) key from a ledger/index record."""

    locator = record.get("locator")
    locator = locator if isinstance(locator, Mapping) else {}
    return _logical_key(
        record.get("portal") or locator.get("portal"),
        record.get("record_id") or locator.get("record"),
        record.get("canvas_id") or locator.get("canvas_id"),
    )


def _placeholder_signals(data: bytes, headers: Mapping[str, str]) -> list[str]:
    """Corroborating signals that a payload is a block placeholder, not an act."""

    signals: list[str] = []
    if len(data) < 2048:
        signals.append("abnormal_small_size")
    content_type = (header_value(headers, "Content-Type") or "").strip().lower()
    head = data[:512].lstrip().lower()
    if content_type.startswith("text/html") or head.startswith((b"<html", b"<!doctype")):
        signals.append("html_disguised_as_image")
    elif any(
        keyword in data[:4096].lower()
        for keyword in (b"access denied", b"request blocked", b"rate limit", b"error code", b"not found")
    ):
        signals.append("error_content")
    if _single_color_or_low_entropy(data):
        signals.append("low_entropy_blank")
    return signals


def _single_color_or_low_entropy(data: bytes) -> bool:
    """Detect single-color blank images (via lazy PIL) or degenerate bytes."""

    if not data:
        return True
    distinct = len(set(data[:65536]))
    if distinct <= 2:
        return True
    try:
        import io

        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            extrema = image.convert("L").getextrema()
    except Exception:
        return False
    return bool(extrema) and extrema[0] == extrema[1]


def build_search_result(
    results: Any,
    *,
    portal: str,
    query: str = "",
    search_capability: str = "none",
    status: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Wrap portal search results with the mandatory ``search_capability`` field.

    An ``unavailable`` search (blocked/401/403/429/503 or a HITL pause) is
    never ``verified_empty`` and never closable; only an ``indexed`` search
    returning zero items earns ``verified_empty``.  Returned item text is
    external metadata, so string values are sanitized (invisible/bidi
    characters stripped); binary payloads are never passed through the
    sanitizer.
    """

    if search_capability not in SEARCH_CAPABILITIES:
        raise ConnectorError(f"search_capability must be one of {SEARCH_CAPABILITIES}, got {search_capability!r}")
    items, _, _ = sanitize_value(list(results))
    result: dict[str, Any] = {
        "portal": str(portal),
        "query": str(query),
        "search_capability": search_capability,
        "count": len(items),
        "results": items,
    }
    if search_capability == "unavailable" or status == "unavailable":
        result.update(status="unavailable", verified_empty=False, can_close=False)
        if reason:
            result["reason"] = str(reason)
    elif not items and search_capability == "indexed":
        result.update(status="verified_empty", verified_empty=True, can_close=True)
    elif not items:
        result.update(status="incomplete", verified_empty=False, can_close=False)
    else:
        result.update(status="ok", verified_empty=False, can_close=True)
    return result


def download_source(
    url: str,
    destination: str | Path,
    *,
    portal: str,
    config: Any = None,
    locator: SourceLocator | None = None,
    fetcher: Any = None,
    state_dir: str | Path | None = None,
    native_size: Any = None,
    min_ratio: float = 0.85,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Download one public source into staging with dedup and validation.

    Deduplication runs on SHA-256 (download ledger and ``INDEX.yaml``) and, when
    the locator identifies a record, on the logical key ``(portal, record_id,
    canvas_id)`` — checked *before* any network call, so already-downloaded
    items cost zero fetches.  Interactive statuses (401/403/429) record a HITL
    pause and raise ``HitlPauseError``; other non-200 statuses raise
    ``ConnectorError`` without pausing.  Challenge markers are only inspected
    on HTML payloads, never on binary images.  When a byte-identical payload
    appears under a *different* ``(record_id, canvas_id)``, corroborating
    placeholder signals (abnormal size, low entropy/blank, HTML/error
    content) raise a blocking ``ConnectorError``; without corroboration the
    duplicate is returned with a ``suspected_block_placeholder`` warning.
    Perceptual (dhash) similarity alone never blocks and never dedups:
    blank pages and register dividers happen legitimately.
    """

    cfg = _config(config)
    if state_dir is not None:
        # A state_dir override is useful for isolated offline tests; keep the
        # configuration's staging boundary unchanged.
        cfg = StemmaConfig(
            root=cfg.root,
            paths={**cfg.paths, "state": Path(state_dir)},
            vision=cfg.vision,
            connectors=cfg.connectors,
            gedcom=cfg.gedcom,
            registry=cfg.registry,
        )
    if not public_iiif_allowed(cfg, portal):
        raise ConnectorError(f"Public IIIF is disabled for {portal} in stemma.yaml")
    assert_host_allowed(url, portal=portal, config=cfg, state_dir=state_dir)
    guard = RepoGuard(cfg)
    target = Path(destination)
    if not target.is_absolute():
        target = cfg.staging_path / target
    target = guard.assert_staging_write(target)
    # Pre-download logical dedup: zero network calls for known (record, canvas).
    if locator is not None:
        duplicate = _logical_duplicate(portal, locator.record, locator.canvas_id, cfg)
        if duplicate is not None:
            return duplicate
    try:
        # An injected ``fetcher`` keeps its historical 1-argument call
        # signature ``fetcher(url)``; ``headers`` only apply to the built-in
        # public fetch path.
        response = fetcher(url) if fetcher is not None else fetch_public_iiif(
            url,
            portal=portal,
            config=cfg,
            state_dir=state_dir,
            headers=headers,
        )
        status, headers, data = _response_parts(response, url)
    except PublicAccessError:
        raise
    if status in _HITL_STATUSES:
        # Interactive wall or rate limit: pause for a human, never bypass.
        snippet = data[:4096] if _is_html_payload(headers, data) else b""
        detect_hitl(
            {"html": snippet},
            portal=portal,
            target=locator.record if locator else None,
            tab_url=url,
            config=cfg,
            state_dir=state_dir,
            headers=headers,
            status=status,
        )
        pause = record_pause(
            portal,
            locator.record if locator else None,
            url,
            f"http_{status}",
            f"Portal returned HTTP {status}; human review is required before retrying",
            config=cfg,
            state_dir=state_dir,
            refusal_kind=classify_refusal(status=status, body=snippet, headers=headers),
        )
        raise HitlPauseError(pause)
    if status != 200:
        raise ConnectorError(f"Portal returned HTTP {status}")
    # Inspect textual challenges only on HTML payloads, never binary images.
    if _is_html_payload(headers, data):
        detect_hitl(
            {"html": data[:200000], "url": url},
            portal=portal,
            target=locator.record if locator else None,
            tab_url=url,
            config=cfg,
            state_dir=state_dir,
            headers=headers,
            status=status,
        )
    duplicate = _duplicate(data, cfg)
    if duplicate is not None:
        if locator is not None:
            key = _logical_key(portal, locator.record, locator.canvas_id)
            other = _record_logical_key(duplicate)
            if key is not None and other is not None and other != key:
                signals = _placeholder_signals(data, headers)
                if signals:
                    raise ConnectorError(
                        f"Byte-identical payload across distinct records {other} and {key} "
                        f"with placeholder signals: {', '.join(signals)}",
                        code="suspected_block_placeholder",
                    )
                return {
                    **duplicate,
                    "suspected_block_placeholder": True,
                    "warnings": [
                        {
                            "code": "suspected_block_placeholder",
                            "message": (
                                f"Byte-identical payload also recorded for {other}; "
                                "verify this is not a portal block placeholder"
                            ),
                        }
                    ],
                }
        return duplicate
    written = write_bytes_noclobber(target, data, allowed_root=cfg.staging_path, validator=_validator)
    record = {
        "event": "download",
        "portal": portal,
        "url": url,
        "final_url": getattr(response, "url", url),
        "path": str(written),
        "sha256": hashlib.sha256(data).hexdigest(),
        "headers": dict(headers),
        "locator": locator.to_dict() if locator else None,
        "created_at": now_iso(),
    }
    native = _native_size(native_size)
    if native is not None:
        validation = validate_image_file(written)
        actual_width, actual_height = validation.get("width"), validation.get("height")
        if actual_width and actual_height:
            ratio_check = check_min_native_ratio((actual_width, actual_height), native, min_ratio)
            record["native_ratio_check"] = ratio_check
            if ratio_check["downgraded"]:
                record.setdefault("warnings", []).append(
                    {
                        "code": "resolution_downgrade",
                        "message": ratio_check["warnings"][-1]["message"],
                    }
                )
    append_jsonl(cfg.state_path / "download_ledger.jsonl", record)
    return {**record, "duplicate": False, "written_path": str(written)}


class PortalConnector:
    """Configured facade shared by Agatha, AD02, and AD60."""

    portal = "portal"

    def __init__(self, config: Any = None, *, state_dir: str | Path | None = None, fetcher: Any = None):
        self.config = _config(config)
        self.state_dir = state_dir
        self.fetcher = fetcher

    def detect_hitl(self, page_info: Any, *, target: str | None = None, tab_url: str | None = None) -> bool:
        return detect_hitl(
            page_info,
            portal=self.portal,
            target=target,
            tab_url=tab_url,
            config=self.config,
            state_dir=self.state_dir,
        )

    def fetch_public_iiif(
        self,
        url: str,
        *,
        opener: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> HTTPResult:
        return fetch_public_iiif(
            url,
            portal=self.portal,
            config=self.config,
            state_dir=self.state_dir,
            opener=opener,
            headers=headers,
        )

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
        return download_source(
            url,
            destination,
            portal=self.portal,
            config=self.config,
            locator=locator,
            fetcher=self.fetcher,
            state_dir=self.state_dir,
            native_size=native_size,
            min_ratio=min_ratio,
            headers=headers,
        )


__all__ = [
    "ConnectorError",
    "PortalConnector",
    "SEARCH_CAPABILITIES",
    "assert_host_allowed",
    "build_search_result",
    "challenge_reason",
    "detect_hitl",
    "download_source",
    "fetch_public_iiif",
    "public_iiif_allowed",
]
