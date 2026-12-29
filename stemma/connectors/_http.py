"""Hardened stdlib-only HTTP transport shared by the public connectors.

Safety properties (all enforced before any byte is trusted):

- Only ``http`` and ``https`` URLs are allowed; literal IP addresses are
  always checked and DNS is resolved pre-connect when the real network is
  used.  This is a *pre-connect IP check*: it is not DNS-rebinding immunity,
  which would require connect-time IP pinning.
- Redirects are followed manually (at most ``MAX_REDIRECTS`` hops) with a
  pre-connect IP check on every hop.  HTTPS->HTTP downgrades and cross-origin
  plaintext HTTP redirects are refused; sensitive headers are stripped
  whenever the origin (scheme, host, port) changes.
- Response bodies are read in chunks and decompressed on the fly, with the
  byte cap enforced on the *decompressed* stream, so gzip bombs, chunked
  encodings, and lying ``Content-Length`` headers cannot exhaust memory.
- ``HTTPError`` bodies are read under the same cap and always closed.
"""

from __future__ import annotations

import ipaddress
import socket
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 100 * 1024 * 1024
MAX_REDIRECTS = 5
_CHUNK_BYTES = 64 * 1024
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_INTERACTIVE_STATUSES = {401, 403, 429, 503}
_STRIP_ALWAYS = {"cookie", "authorization", "proxy-authorization", "x-api-key"}
_STRIP_PARTS = ("token", "auth", "cookie", "key")
_NAT64_WKF = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_SIXTO4 = ipaddress.IPv6Network("2002::/16")
_TEREDO = ipaddress.IPv6Network("2001::/32")


class TransportError(RuntimeError):
    """Raised when a URL or response fails a transport safety check."""

    def __init__(self, message: str, *, code: str = "transport_error"):
        super().__init__(message)
        self.code = code


@dataclass
class TransportResponse:
    """A fully-read, size-capped HTTP response."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str


def header_value(headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup for mappings and email messages."""

    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        if value is not None:
            return str(value)
    items = getattr(headers, "items", None)
    if callable(items):
        lowered = name.lower()
        for key, value in items():
            if str(key).lower() == lowered:
                return str(value)
    return None


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return _ip_is_public(mapped)
        if ip in _NAT64_WKF or ip in _NAT64_LOCAL or ip in _SIXTO4 or ip in _TEREDO:
            return False
    return True


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None


def assert_public_url(url: str, *, resolve_dns: bool = True) -> None:
    """Reject non-http(s) schemes and non-public literal or resolved addresses.

    Literal IPs are checked unconditionally (even with an injected test
    transport); DNS resolution only runs when ``resolve_dns`` is true, i.e.
    when the real network will be used.  This is a pre-connect check, not
    DNS-rebinding immunity.
    """

    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise TransportError(f"Unsupported URL scheme: {scheme or '(none)'}", code="scheme_not_allowed")
    host = parts.hostname
    if not host:
        raise TransportError(f"URL has no host: {url}", code="missing_host")
    literal = _literal_ip(host)
    if literal is not None:
        if not _ip_is_public(literal):
            raise TransportError(f"Non-public literal IP is refused: {host}", code="non_public_ip")
        return
    if not resolve_dns:
        return
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise TransportError(f"Invalid port in URL: {url}", code="invalid_url") from exc
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise TransportError(f"DNS resolution failed for {host}: {exc}", code="dns_failed") from exc
    addresses = {str(info[4][0]) for info in infos}
    if not addresses:
        raise TransportError(f"DNS resolution returned no address for {host}", code="dns_failed")
    for address in addresses:
        ip = _literal_ip(address)
        if ip is None or not _ip_is_public(ip):
            raise TransportError(f"Host {host} resolves to a non-public address: {address}", code="non_public_ip")


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    default = {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port or default


def _check_redirect(current_url: str, next_url: str) -> None:
    scheme = urlsplit(next_url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise TransportError(f"Redirect to a forbidden scheme: {next_url}", code="scheme_not_allowed")
    current_scheme, current_host, current_port = _origin(current_url)
    next_scheme, next_host, next_port = _origin(next_url)
    if current_scheme == "https" and next_scheme == "http":
        raise TransportError(f"HTTPS->HTTP downgrade redirect is refused: {next_url}", code="downgrade_refused")
    if next_scheme == "http" and (next_host, next_port) != (current_host, current_port):
        raise TransportError(
            f"Cross-origin plaintext HTTP redirect is refused: {next_url}", code="plaintext_redirect_refused"
        )


def _redirect_headers(headers: Mapping[str, str], current_url: str, next_url: str) -> dict[str, str]:
    """Strip credential headers whenever the origin changes."""

    if _origin(current_url) == _origin(next_url):
        return dict(headers)
    stripped: dict[str, str] = {}
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in _STRIP_ALWAYS or any(part in lowered for part in _STRIP_PARTS):
            continue
        stripped[name] = value
    return stripped


def _content_length(headers: Any) -> int | None:
    raw = header_value(headers, "Content-Length")
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _read_bounded(response: Any, max_bytes: int, headers: Any, *, truncate_ok: bool = False) -> bytes:
    """Read a response in chunks, decompressing on the fly under a byte cap.

    The cap applies to the decompressed stream.  When ``truncate_ok`` is true
    (error bodies), reading stops at the cap instead of raising, and the
    ``Content-Length`` truncation check is skipped.
    """

    encoding = (header_value(headers, "Content-Encoding") or "").strip().lower()
    decoder: Any = None
    if encoding in {"gzip", "x-gzip"}:
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decoder = zlib.decompressobj()
    chunks: list[bytes] = []
    total = 0
    raw_total = 0
    while True:
        chunk = response.read(_CHUNK_BYTES)
        if not chunk:
            break
        raw_total += len(chunk)
        data = decoder.decompress(chunk) if decoder is not None else chunk
        if not data:
            continue
        total += len(data)
        if total > max_bytes:
            if truncate_ok:
                return b"".join(chunks)
            raise TransportError(f"Response exceeds the {max_bytes} byte cap", code="response_too_large")
        chunks.append(data)
    if decoder is not None:
        tail = decoder.flush()
        if tail:
            total += len(tail)
            if total > max_bytes and not truncate_ok:
                raise TransportError(f"Response exceeds the {max_bytes} byte cap", code="response_too_large")
            chunks.append(tail)
    if not truncate_ok and decoder is None:
        declared = _content_length(headers)
        if declared is not None and raw_total != declared:
            raise TransportError(
                f"Truncated response: declared {declared} bytes but read {raw_total}", code="truncated_response"
            )
    return b"".join(chunks)


class _NoRedirect(HTTPRedirectHandler):
    """Return redirect responses as errors so the caller loops manually."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_DEFAULT_OPENER: Any = None


def _default_connect(request: Request, timeout: float) -> Any:
    global _DEFAULT_OPENER
    if _DEFAULT_OPENER is None:
        _DEFAULT_OPENER = build_opener(_NoRedirect)
    return _DEFAULT_OPENER.open(request, timeout=timeout)


def fetch_url(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    max_bytes: int = MAX_JSON_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    connect: Callable[[Request, float], Any] | None = None,
) -> TransportResponse:
    """Fetch *url* with scheme/IP confinement, manual redirects, and byte caps.

    ``connect`` defaults to a real urllib opener with automatic redirects
    disabled; tests may inject a fake.  DNS pre-connect checks run on every
    hop only when the real network is used (``connect is None``); literal IPs
    are always checked.  Non-2xx statuses are returned, not raised.
    """

    connect_fn = connect or _default_connect
    resolve_dns = connect is None
    current_url = url
    current_headers = dict(headers or {})
    for hop in range(max_redirects + 1):
        assert_public_url(current_url, resolve_dns=resolve_dns)
        request = Request(current_url, headers=current_headers)
        try:
            response = connect_fn(request, timeout)
        except HTTPError as exc:
            exc_headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None) or {}
            location = header_value(exc_headers, "Location")
            if exc.code in _REDIRECT_CODES and location:
                exc.close()
                if hop >= max_redirects:
                    raise TransportError(
                        f"Too many redirects (more than {max_redirects})", code="too_many_redirects"
                    ) from exc
                next_url = urljoin(current_url, location)
                _check_redirect(current_url, next_url)
                current_headers = _redirect_headers(current_headers, current_url, next_url)
                current_url = next_url
                continue
            try:
                body = _read_bounded(exc, max_bytes, exc_headers, truncate_ok=True)
            finally:
                exc.close()
            return TransportResponse(exc.code, dict(exc_headers), body, current_url)
        try:
            status = int(getattr(response, "status", None) or response.getcode())
            response_headers = getattr(response, "headers", None) or {}
            body = _read_bounded(response, max_bytes, response_headers)
            final_url = str(getattr(response, "url", None) or current_url)
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
        return TransportResponse(status, dict(response_headers), body, final_url)
    raise TransportError(f"Too many redirects (more than {max_redirects})", code="too_many_redirects")


def inspectable_text(headers: Any, status: int) -> bool:
    """True when response text may be scanned for challenge/WAF markers.

    JSON APIs and binary payloads (images, PDFs, octet-stream) are never
    scanned.  HTML pages are always inspectable; responses without a
    ``Content-Type`` keep legacy inspection for OK and interactive statuses
    only, so HTTP 404/500 error pages never trigger a challenge classification.
    """

    content_type = (header_value(headers, "Content-Type") or "").strip().lower()
    if content_type:
        return content_type.startswith(("text/html", "application/xhtml"))
    return status == 200 or status in _INTERACTIVE_STATUSES


__all__ = [
    "MAX_IMAGE_BYTES",
    "MAX_JSON_BYTES",
    "MAX_REDIRECTS",
    "TransportError",
    "TransportResponse",
    "assert_public_url",
    "fetch_url",
    "header_value",
    "inspectable_text",
]
