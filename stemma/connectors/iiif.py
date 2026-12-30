"""Generic, non-bypassing IIIF manifest and canvas resolution."""

from __future__ import annotations

import inspect
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError

from ..config import USER_AGENT
from ..source_integrity import SourceLocator
from ._http import (
    MAX_JSON_BYTES,
    TransportError,
    TransportResponse,
    assert_public_url,
    fetch_url,
    header_value,
    inspectable_text,
)
from ._sanitize import sanitize_text


class IIIFError(RuntimeError):
    """Base class for IIIF resolution failures."""


class PublicAccessError(IIIFError):
    """Raised for non-public responses or an interactive challenge."""

    def __init__(self, message: str, *, reason: str = "http_error", status_code: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


class AmbiguousCanvasError(IIIFError):
    """Raised when a canvas selector does not identify exactly one canvas."""


@dataclass
class HTTPResult:
    """Small transport-neutral HTTP result used by connectors and tests."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str

    @property
    def status_code(self) -> int:
        return self.status

    @property
    def content(self) -> bytes:
        return self.body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)


_CHALLENGE_MARKERS = ("recaptcha", "hcaptcha", "turnstile", "anubis", "datadome", "viewer login")
_WAF_TEXT_MARKERS = ("just a moment", "/tspd/", "altcha")


def _challenge_detected(result: HTTPResult) -> bool:
    """Detect challenge/WAF markers, only on inspectable (HTML-ish) responses.

    JSON APIs and binary image payloads are never scanned; the ``cf-mitigated``
    response header is honored on inspectable responses.  Pure detection:
    no bypass is ever attempted.
    """

    if not inspectable_text(result.headers, result.status):
        return False
    cf_mitigated = header_value(result.headers, "cf-mitigated")
    if cf_mitigated and "challenge" in cf_mitigated.lower():
        return True
    lowered = result.text.casefold()
    return any(marker in lowered for marker in (*_CHALLENGE_MARKERS, *_WAF_TEXT_MARKERS))


def call_opener(opener: Any, url: str, *, headers: Mapping[str, str], timeout: float) -> Any:
    """Call an injected opener with only the keyword arguments it accepts."""

    try:
        parameters = inspect.signature(opener).parameters
    except (TypeError, ValueError):
        return opener(url, headers=headers, timeout=timeout)
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return opener(url, headers=headers, timeout=timeout)
    available = {"headers": headers, "timeout": timeout}
    kwargs = {
        name: value
        for name, value in available.items()
        if name in parameters and parameters[name].kind != inspect.Parameter.POSITIONAL_ONLY
    }
    return opener(url, **kwargs)


def _coerce_result(response: Any, url: str) -> HTTPResult:
    if isinstance(response, HTTPResult):
        return response
    if isinstance(response, Mapping):
        if not any(key in response for key in ("status", "status_code", "body", "content", "headers", "json")):
            return HTTPResult(200, {}, json.dumps(response).encode("utf-8"), url)
        body = response.get("body", response.get("content", response.get("json", b"")))
        if not isinstance(body, bytes):
            body = (
                json.dumps(body).encode("utf-8")
                if isinstance(body, (dict, list))
                else str(body).encode()
            )
        return HTTPResult(
            int(response.get("status", response.get("status_code", 200))),
            response.get("headers", {}),
            body,
            str(response.get("url", url)),
        )
    status = int(getattr(response, "status", getattr(response, "status_code", 200)))
    body = getattr(response, "body", getattr(response, "content", b""))
    if isinstance(body, str):
        body = body.encode()
    return HTTPResult(status, getattr(response, "headers", {}), body, str(getattr(response, "url", url)))


def fetch_public(
    url: str,
    *,
    timeout: float = 30.0,
    opener: Any = None,
    headers: Mapping[str, str] | None = None,
    throttle: Any = None,
    max_bytes: int = MAX_JSON_BYTES,
) -> HTTPResult:
    """Fetch a public URL only when it returns an unchallenged HTTP 200.

    Scheme and literal-IP checks always run; DNS pre-connect checks run on
    every redirect hop when the real network is used (an injected ``opener``
    skips DNS so offline tests keep working).  ``throttle.wait(url)`` is
    called before the request when a throttle is supplied.  Challenge markers
    are only inspected on HTML-ish responses, never on JSON or binary image
    payloads.
    """

    request_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, image/*, */*;q=0.1",
        **dict(headers or {}),
    }
    if throttle is not None:
        throttle.wait(url)
    try:
        if opener is not None:
            assert_public_url(url, resolve_dns=False)
            response = call_opener(opener, url, headers=request_headers, timeout=timeout)
            result = _coerce_result(response, url)
        else:
            transported: TransportResponse = fetch_url(
                url,
                headers=request_headers,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            result = HTTPResult(transported.status, transported.headers, transported.body, transported.url)
    except HTTPError as exc:
        try:
            body = exc.read(MAX_JSON_BYTES + 1)
        finally:
            exc.close()
        result = HTTPResult(exc.code, dict(exc.headers or {}), body[:MAX_JSON_BYTES], url)
    except TransportError as exc:
        raise PublicAccessError(f"Public HTTP request failed: {exc}", reason=exc.code) from exc
    except PublicAccessError:
        raise
    except Exception as exc:
        raise PublicAccessError(f"Public HTTP request failed: {exc}", reason="transport_error") from exc
    if result.status != 200:
        if result.status in {401, 403, 429, 503} and _challenge_detected(result):
            raise PublicAccessError(
                f"Public endpoint returned HTTP {result.status} with an interactive challenge; human help is required",
                reason="challenge",
                status_code=result.status,
            )
        raise PublicAccessError(
            f"Public endpoint returned HTTP {result.status}", reason="http_error", status_code=result.status
        )
    if _challenge_detected(result):
        raise PublicAccessError(
            "Public endpoint returned an interactive challenge; human help is required",
            reason="challenge",
            status_code=result.status,
        )
    return result


def _manifest_canvases(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = manifest.get("items")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, Mapping)]
    sequences = manifest.get("sequences")
    if isinstance(sequences, list):
        result: list[Mapping[str, Any]] = []
        for sequence in sequences:
            if isinstance(sequence, Mapping) and isinstance(sequence.get("canvases"), list):
                result.extend(item for item in sequence["canvases"] if isinstance(item, Mapping))
        return result
    return []


def _label(value: Any) -> str:
    """Extract label text from a manifest node.

    External string leaves are sanitized (invisible/bidi characters
    stripped) because labels are external text metadata.  Identifiers
    and URLs (canvas ids, image URLs) never pass through here and are
    never altered; binary payloads are never sanitized either.
    """

    if isinstance(value, str):
        return sanitize_text(value)["text"]
    if isinstance(value, Mapping):
        return " ".join(_label(item) for item in value.values())
    if isinstance(value, list):
        return " ".join(_label(item) for item in value)
    return str(value or "")


def _canvas_matches(canvas: Mapping[str, Any], needle: str) -> bool:
    identifier = str(canvas.get("id", canvas.get("@id", ""))).casefold()
    label = _label(canvas.get("label")).casefold()
    return needle in identifier or needle == label or (len(needle) >= 3 and needle in label)


def _service_image_url(service: Any) -> str | None:
    """Build the full-image URL from an Image API service (dict or list).

    Image API 3 services (``ImageService3``, v3 context, or a bare ``levelN``
    profile) use ``/full/max/0/default.jpg``; Image API 2.x services
    (``ImageService2`` or an ``iiif.io/api/image/2`` profile) use
    ``/full/full/0/default.jpg``.  Unknown versions keep the historical
    ``/full/max/0/default.jpg`` form.
    """

    candidates = service if isinstance(service, list) else [service]
    fallback: str | None = None
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        service_id = item.get("@id", item.get("id"))
        if not service_id:
            continue
        base = str(service_id).rstrip("/")
        service_type = str(item.get("type", item.get("@type", "")))
        profile = str(item.get("profile", "")).strip()
        context = str(item.get("@context", ""))
        haystack = f"{service_type} {profile} {context}"
        if "ImageService3" in haystack or "/image/3" in haystack or re.fullmatch(r"level\d", profile):
            return f"{base}/full/max/0/default.jpg"
        if "ImageService2" in haystack or "iiif.io/api/image/2" in haystack:
            return f"{base}/full/full/0/default.jpg"
        if fallback is None:
            fallback = f"{base}/full/max/0/default.jpg"
    return fallback


def _image_body_url(body: Any) -> str | None:
    """Resolve an image URL from an annotation body/resource (dict or list).

    An ``AnnotationPage`` or ``Annotation`` id is never returned as an image
    URL; the direct ``id``/``@id`` fallback applies only to Image-typed (or
    untyped) bodies.
    """

    items = body if isinstance(body, list) else [body]
    for item in items:
        if not isinstance(item, Mapping):
            continue
        # Services are honored on bodies, resources, and image entries alike.
        url = _service_image_url(item.get("service"))
        if url:
            return url
        item_type = str(item.get("type", item.get("@type", "")))
        if "AnnotationPage" in item_type or item_type.rsplit("/", 1)[-1] == "Annotation":
            continue
        if item_type and "Image" not in item_type:
            continue
        for candidate in (item.get("id"), item.get("@id")):
            if candidate and str(candidate).startswith(("http://", "https://")):
                return str(candidate)
    return None


def _canvas_image_url(canvas: Mapping[str, Any]) -> str | None:
    # Presentation 2.x: images[].resource(.service).
    images = canvas.get("images")
    if isinstance(images, list):
        for image in images:
            if not isinstance(image, Mapping):
                continue
            for candidate in (image.get("resource"), image):
                if not isinstance(candidate, Mapping):
                    continue
                url = _image_body_url(candidate)
                if url:
                    return url
    # Presentation 3.0: items[AnnotationPage].items[Annotation].body.
    items = canvas.get("items")
    if isinstance(items, list):
        for page in items:
            if not isinstance(page, Mapping):
                continue
            page_type = str(page.get("type", page.get("@type", "")))
            nested = page.get("items")
            if isinstance(nested, list):
                for annotation in nested:
                    if not isinstance(annotation, Mapping):
                        continue
                    url = _image_body_url(annotation.get("body"))
                    if url is None:
                        url = _service_image_url(annotation.get("service"))
                    if url:
                        return url
            elif "AnnotationPage" not in page_type:
                url = _image_body_url(page)
                if url:
                    return url
    return None


def resolve_manifest(
    manifest: Mapping[str, Any] | str,
    canvas: str | int | None = None,
    *,
    portal: str | None = None,
    record: str | None = None,
    collection: str | None = None,
    bookpart: str | None = None,
    opener: Any = None,
    final_url: str | None = None,
) -> SourceLocator:
    """Resolve exactly one canvas and return its portable source coordinates."""

    if isinstance(manifest, str):
        response = fetch_public(manifest, opener=opener)
        loaded = response.json()
        final_url = response.url
    else:
        loaded = manifest
    if not isinstance(loaded, Mapping):
        raise IIIFError("IIIF manifest must be a JSON object")
    canvases = _manifest_canvases(loaded)
    if not canvases:
        raise IIIFError("IIIF manifest contains no canvases")
    matches: list[tuple[int, Mapping[str, Any]]] = []
    if canvas is None:
        if len(canvases) != 1:
            raise AmbiguousCanvasError("Canvas selector is required for a multi-canvas manifest")
        matches = [(0, canvases[0])]
    elif isinstance(canvas, int):
        if 0 <= canvas < len(canvases):
            matches = [(canvas, canvases[canvas])]
    else:
        needle = canvas.casefold()
        matches = [
            (index, item)
            for index, item in enumerate(canvases)
            if _canvas_matches(item, needle)
        ]
    if len(matches) != 1:
        raise AmbiguousCanvasError(f"Canvas selector matched {len(matches)} canvases; exactly one is required")
    index, selected = matches[0]
    canvas_id = str(selected.get("id", selected.get("@id", "")))
    ark = None
    for part in canvas_id.split("/"):
        if part.startswith("ark:"):
            ark = part
            break
    image_url = _canvas_image_url(selected)
    return SourceLocator(
        portal=portal,
        record=record,
        collection=collection,
        bookpart=bookpart,
        idx_0=index,
        idx_1=index + 1,
        canvas_id=canvas_id,
        ark=ark,
        final_url=image_url or final_url or canvas_id,
    )


def resolve_canvas(manifest: Mapping[str, Any] | str, canvas: str | int | None = None, **kwargs: Any) -> SourceLocator:
    return resolve_manifest(manifest, canvas, **kwargs)


_YEAR_RE = re.compile(r"\b(1[6-9]\d{2}|20\d{2})\b")
_MANIFEST_QUERY_KEYS = (
    "bookpart_id",
    "type",
    "date_min",
    "date_max",
    "n_views",
    "idx_start",
    "idx_end",
    "canvas_first",
    "canvas_last",
)


def _range_canvas_ids(node: Mapping[str, Any], depth: int = 0) -> list[str]:
    """Collect canvas identifiers referenced by a range, recursing into nested ranges."""

    ids: list[str] = []
    if depth > 8:
        return ids
    for key in ("canvases", "items", "members", "ranges"):
        values = node.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str):
                ids.append(value)
                continue
            if not isinstance(value, Mapping):
                continue
            nested_id = value.get("id", value.get("@id"))
            nested_type = str(value.get("type", value.get("@type", "")))
            if "Range" in nested_type and any(k in value for k in ("items", "canvases", "members", "ranges")):
                ids.extend(_range_canvas_ids(value, depth + 1))
            elif nested_id:
                ids.append(str(nested_id))
    return ids


def manifest_query(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return a compact ranges table for a manifest, never the raw manifest JSON.

    Each row carries exactly the keys in ``_MANIFEST_QUERY_KEYS``: one row per
    top-level range (bookpart) with its date span extracted from the label and
    its canvas index span resolved against the manifest canvases.
    """

    if not isinstance(manifest, Mapping):
        raise IIIFError("IIIF manifest must be a JSON object")
    canvases = _manifest_canvases(manifest)
    canvas_index: dict[str, int] = {}
    for index, canvas in enumerate(canvases):
        identifier = str(canvas.get("id", canvas.get("@id", "")))
        if identifier:
            canvas_index[identifier] = index
    structures = manifest.get("structures")
    if not isinstance(structures, list):
        return []
    rows: list[dict[str, Any]] = []
    for structure in structures:
        if not isinstance(structure, Mapping):
            continue
        raw_type = str(structure.get("type", structure.get("@type", "Range")))
        range_type = raw_type.rsplit("/", 1)[-1].rsplit(":", 1)[-1] or "Range"
        years = sorted(int(year) for year in _YEAR_RE.findall(_label(structure.get("label"))))
        ordered: list[str] = []
        for canvas_id in _range_canvas_ids(structure):
            if canvas_id in canvas_index and canvas_id not in ordered:
                ordered.append(canvas_id)
        indexes = [canvas_index[canvas_id] for canvas_id in ordered]
        row = {
            "bookpart_id": str(structure.get("id", structure.get("@id", ""))),
            "type": range_type,
            "date_min": years[0] if years else None,
            "date_max": years[-1] if years else None,
            "n_views": len(ordered),
            "idx_start": min(indexes) if indexes else None,
            "idx_end": max(indexes) if indexes else None,
            "canvas_first": ordered[0] if ordered else None,
            "canvas_last": ordered[-1] if ordered else None,
        }
        rows.append({key: row[key] for key in _MANIFEST_QUERY_KEYS})
    return rows


def check_min_native_ratio(
    actual_size: tuple[int, int],
    native_size: tuple[int, int] | None,
    min_ratio: float = 0.85,
) -> dict[str, Any]:
    """Flag a silent resolution downgrade hidden behind an HTTP 200.

    Compares the actually downloaded image size with the native dimensions
    advertised by the portal (``ol``/``oh`` or IIIF canvas width/height).
    ``native_size=None`` means the check could not run, which is reported as a
    warning rather than a failure.
    """

    actual = (int(actual_size[0]), int(actual_size[1]))
    result: dict[str, Any] = {
        "actual_size": list(actual),
        "native_size": [int(native_size[0]), int(native_size[1])] if native_size is not None else None,
        "min_ratio": float(min_ratio),
        "checked": native_size is not None,
        "ratio": None,
        "ok": True,
        "downgraded": False,
        "warnings": [],
    }
    if native_size is None:
        result["warnings"].append(
            {"code": "native_size_unknown", "message": "Native dimensions unavailable; ratio not checked"}
        )
        return result
    native = (int(native_size[0]), int(native_size[1]))
    if min(native) <= 0 or min(actual) <= 0:
        result["ok"] = False
        result["warnings"].append({"code": "invalid_dimensions", "message": "Dimensions must be positive integers"})
        return result
    ratio = min(actual[0] / native[0], actual[1] / native[1])
    result["ratio"] = round(ratio, 4)
    if ratio < float(min_ratio):
        result["ok"] = False
        result["downgraded"] = True
        result["warnings"].append(
            {
                "code": "resolution_downgrade",
                "message": (
                    f"Actual size {actual} is below {float(min_ratio):.0%} of native {native} "
                    f"(ratio {ratio:.3f}); possible silent HTTP 200 resolution downgrade"
                ),
            }
        )
    return result


# Explicit public-helper alias used by pilot connectors.
fetch_public_200 = fetch_public


def _validate_percent_box(box_xywh_percent: Any) -> tuple[float, float, float, float]:
    """Validate an ``(x, y, w, h)`` percent box and return it as finite floats."""

    if isinstance(box_xywh_percent, Mapping):
        missing = [key for key in ("x", "y", "w", "h") if key not in box_xywh_percent]
        if missing:
            raise ValueError(f"box_xywh_percent mapping is missing keys: {', '.join(missing)}")
        values = [box_xywh_percent[key] for key in ("x", "y", "w", "h")]
    elif isinstance(box_xywh_percent, Sequence) and not isinstance(box_xywh_percent, (str, bytes)):
        values = list(box_xywh_percent)
    else:
        raise ValueError("box_xywh_percent must be a sequence of 4 floats or a mapping with x/y/w/h keys")
    if len(values) != 4:
        raise ValueError("box_xywh_percent must contain exactly 4 values (x, y, w, h)")
    try:
        x, y, w, h = (float(value) for value in values)
    except (TypeError, ValueError) as exc:
        raise ValueError("box_xywh_percent values must be numbers") from exc
    if not all(math.isfinite(value) for value in (x, y, w, h)):
        raise ValueError("box_xywh_percent values must be finite")
    if not (0.0 <= x <= 100.0 and 0.0 <= y <= 100.0 and 0.0 < w <= 100.0 and 0.0 < h <= 100.0):
        raise ValueError(f"box_xywh_percent out of bounds: {(x, y, w, h)}")
    if x + w > 100.01 or y + h > 100.01:
        raise ValueError(f"box_xywh_percent exceeds the image bounds: {(x, y, w, h)}")
    # ``+ 0.0`` normalizes negative zero so formatting never yields "-0.00".
    return (x + 0.0, y + 0.0, w + 0.0, h + 0.0)


def build_word_annotation(
    iiif_image_service_url: str,
    box_xywh_percent: Sequence[float] | Mapping[str, float],
    reading: str,
    *,
    status: str = "tentative",
    source_sha256: str | None = None,
    crop_sha256: str | None = None,
    entry_id: str | None = None,
) -> dict[str, Any]:
    """Build a W3C Web Annotation for one word region on a IIIF Image API 3 service.

    Pure helper: it performs zero network requests.  ``box_xywh_percent`` is
    an ``(x, y, w, h)`` sequence or a mapping with ``x``/``y``/``w``/``h``
    keys, expressed in percent of the full image; values must be finite and
    lie within the image bounds (``x + w <= 100.01``, ``y + h <= 100.01``)
    and are formatted to two decimal places.  The returned dict follows the
    W3C Web Annotation Data Model with a ``FragmentSelector`` target, plus
    the IIIF region URL and optional provenance hashes.
    """

    service_url = str(iiif_image_service_url).rstrip("/")
    x, y, w, h = _validate_percent_box(box_xywh_percent)
    formatted = f"{x:.2f},{y:.2f},{w:.2f},{h:.2f}"
    annotation: dict[str, Any] = {
        "@context": "http://www.w3.org/ns/anno.jsonld",
        "type": "Annotation",
        "motivation": "commenting",
        "body": {"type": "TextualBody", "value": str(reading), "format": "text/plain"},
        "target": {
            "source": service_url,
            "selector": {
                "type": "FragmentSelector",
                "conformsTo": "http://www.w3.org/TR/media-frags/",
                "value": f"xywh=percent:{formatted}",
            },
        },
        "region_url": f"{service_url}/pct:{formatted}/max/0/default.jpg",
        "status": str(status),
    }
    if source_sha256 is not None:
        annotation["source_sha256"] = str(source_sha256)
    if crop_sha256 is not None:
        annotation["crop_sha256"] = str(crop_sha256)
    if entry_id is not None:
        annotation["entry_id"] = str(entry_id)
    return annotation


__all__ = [
    "AmbiguousCanvasError",
    "HTTPResult",
    "IIIFError",
    "PublicAccessError",
    "build_word_annotation",
    "check_min_native_ratio",
    "fetch_public",
    "fetch_public_200",
    "manifest_query",
    "resolve_canvas",
    "resolve_manifest",
]
