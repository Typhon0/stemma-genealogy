"""Vision entry points with strict readings, crop proof, and bounded escalation."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from .config import USER_AGENT, StemmaConfig
from .imaging import (
    ImagingError,
    _normalise_box,
    _open_image,
    crop_sidecar_status,
    detect_contact_sheet,
    enhance_crop,
    prepare_image,
    verify_crop_sidecar,
)
from .source_integrity import sha256_file
from .state_io import now_iso
from .vision_budget import VisionBudget


class VisionError(RuntimeError):
    """A clean, machine-readable vision failure."""

    def __init__(self, code: str, message: str, *, result: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.result = result


class VisionResponseError(VisionError):
    """Raised when a backend response does not satisfy the reading schema."""


SCREEN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["doc_type", "zones_floues", "needs_escalation"],
    "properties": {
        "doc_type": {"type": "string"},
        "zones_floues": {"type": "array", "items": {"type": "string"}},
        "needs_escalation": {"type": "boolean"},
    },
}
TRANSCRIBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["text", "zones_floues", "needs_escalation"],
    "properties": {
        "text": {"type": "string"},
        "zones_floues": {"type": "array", "items": {"type": "string"}},
        "needs_escalation": {"type": "boolean"},
    },
}


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return True


def validate_json_schema(payload: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the small JSON-schema subset used by vision responses."""

    if not isinstance(payload, dict):
        raise VisionResponseError("invalid_json", "Vision response must be a JSON object")
    required = schema.get("required", [])
    missing = [key for key in required if key not in payload]
    if missing:
        raise VisionResponseError("missing_keys", f"Vision response is missing required keys: {', '.join(missing)}")
    properties = schema.get("properties", {})
    for key, definition in properties.items():
        if key not in payload:
            continue
        expected = definition.get("type") if isinstance(definition, Mapping) else None
        if expected and not _type_matches(payload[key], expected):
            raise VisionResponseError("invalid_type", f"Vision response key {key} must be {expected}")
    if schema.get("additionalProperties") is False:
        extra = sorted(key for key in payload if key not in properties)
        if extra:
            raise VisionResponseError(
                "unexpected_keys", f"Vision response has unexpected keys: {', '.join(extra)}"
            )
    return dict(payload)


def _decode_payload(payload: Any) -> Any:
    if isinstance(payload, (dict, list)):
        return payload
    if not isinstance(payload, str):
        raise VisionResponseError("invalid_json", "Vision backend returned a non-JSON value")
    text = payload.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Be liberal about prose around a single JSON object, but never about
        # the object schema itself.
        decoder = json.JSONDecoder()
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                value, _ = decoder.raw_decode(text[index:])
                return value
            except json.JSONDecodeError:
                continue
        raise VisionResponseError("invalid_json", "Vision backend did not return valid JSON")


def validate_reading(
    payload: Any,
    kind: str = "transcribe",
    *,
    schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Decode and strictly validate one reading, then enforce escalation.

    A one-key partial object is rejected.  ``transcription`` is accepted as an
    input alias for ``text`` and normalized before validation; all original
    attempt payloads remain available in the attempt history.
    """

    decoded = _decode_payload(payload)
    if not isinstance(decoded, dict):
        raise VisionResponseError("invalid_json", "Vision response must be a JSON object")
    reading = dict(decoded)
    if kind == "transcribe" and "text" not in reading and isinstance(reading.get("transcription"), str):
        reading["text"] = reading["transcription"]
    if kind not in {"screen", "transcribe"} and schema is None:
        raise ValueError("kind must be 'screen' or 'transcribe'")
    if kind == "screen":
        # vision_screen is navigation only: it must never carry promotable
        # genealogical claims (parents, events, dates).  This semantic rule
        # fires before schema closedness so its error code stays stable.
        leaked = [key for key in PROMOTABLE_KEYS if key in reading]
        if leaked:
            raise VisionResponseError(
                "screen_navigation_only",
                f"vision_screen is navigation only; promotable keys are forbidden: {', '.join(leaked)}",
            )
    selected_schema = schema or (SCREEN_SCHEMA if kind == "screen" else TRANSCRIBE_SCHEMA)
    validated = validate_json_schema(reading, selected_schema)
    if validated["zones_floues"] and validated["needs_escalation"] is False:
        validated["needs_escalation"] = True
    return validated


# A descriptive alias for callers that use response terminology.
validate_response = validate_reading

# Keys that may only ever come from a verified transcription crop, never from
# a navigation-only screen reading.
PROMOTABLE_KEYS = ("parents", "events", "dates")


def _config(value: Any = None) -> StemmaConfig:
    return value if isinstance(value, StemmaConfig) else StemmaConfig.load(value)


def _budget(value: Any, config: StemmaConfig) -> Any:
    if value is not None and value is not False:
        return value if hasattr(value, "reserve") else VisionBudget(config)
    candidate = VisionBudget(config)
    return candidate if candidate.budget_path.is_file() else None


def _preflight_reject(budget: Any, mode: str, reason: str, **metadata: Any) -> None:
    if budget is not None:
        budget.record_preflight_rejection(mode, reason, metadata=metadata)


def _request_prompt(kind: str, doc_type: str, targets: Any) -> str:
    if kind == "screen":
        required = '"doc_type": string, "zones_floues": array, "needs_escalation": boolean'
        instruction = "Classify this single genealogy page and identify blurry zones."
    else:
        required = '"text": string, "zones_floues": array, "needs_escalation": boolean'
        instruction = "Transcribe the act literally; do not invent missing text."
    return (
        f"{instruction}\nDocument type: {doc_type}\nTargets: {json.dumps(targets, ensure_ascii=False)}\n"
        f"Return only one complete JSON object with {required}. "
        "If zones_floues is non-empty, needs_escalation must be true."
    )


def _encoded_image(
    image_path: str | Path,
    preprocess: str,
    box: Any = None,
    upscale: float | int | None = None,
) -> tuple[bytes, float]:
    image = _open_image(image_path)
    normalised = _normalise_box(box, image.width, image.height)
    if normalised is not None:
        image = image.crop(normalised)
    processed, factor = prepare_image(image, preset=preprocess, upscale=upscale)
    buffer = io.BytesIO()
    processed.save(buffer, format="PNG")
    return buffer.getvalue(), factor


def _openai_dispatch(
    image_path: str | Path,
    prompt: str,
    *,
    model_name: str,
    preprocess: str,
    box: Any = None,
    upscale: float | int | None = None,
) -> Any:
    try:
        import httpx
    except ImportError as exc:
        raise VisionError("http_missing", "Install stemma[vision] for the OpenAI-compatible backend") from exc
    data, _ = _encoded_image(image_path, preprocess, box, upscale=upscale)
    encoded = base64.b64encode(data).decode("ascii")
    base_url = os.environ.get("STEMMA_VISION_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    api_key = os.environ.get("STEMMA_VISION_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}},
                ],
            }
        ],
    }
    try:
        with httpx.Client(timeout=120.0, headers=headers) as client:
            response = client.post(f"{base_url}/chat/completions", json=payload)
            response.raise_for_status()
            body = response.json()
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise VisionError("invalid_backend_response", f"Unexpected OpenAI-compatible response: {exc}") from exc
    except Exception as exc:
        if isinstance(exc, VisionError):
            raise
        raise VisionError("backend_http_error", f"Vision backend request failed: {exc}") from exc


_AGY_READING_KEYS = ("structured_output", "response", "result", "output", "text", "content")
_AGY_OK_STATUSES = {"SUCCESS", "OK", "COMPLETE", "COMPLETED"}
_AGY_AUTH_MARKERS = ("auth", "login", "sign in", "credential")
_AGY_PERMISSION_MARKERS = ("permission", "denied", "not allowed")


def _strip_code_fences(text: str) -> str:
    """Remove one optional markdown code fence wrapping a JSON payload."""

    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


def _parse_agy_output(stdout: str) -> str:
    """Recover one JSON reading string from agy's stdout envelope.

    Always returns a JSON string so callers can ``json.loads`` it directly.
    Raises :class:`VisionError` with a machine-readable English code when the
    envelope reports a failure status or no valid JSON object can be recovered.
    """

    text = stdout.strip()
    envelope: Any = None
    if text:
        try:
            envelope = json.loads(text)
        except json.JSONDecodeError:
            envelope = None
    if isinstance(envelope, dict):
        status = envelope.get("status")
        if status is not None and str(status).strip().upper() not in _AGY_OK_STATUSES:
            raise VisionError("agy_status_error", f"agy reported an unsuccessful status: {status!r}")
        if ("text" in envelope or "doc_type" in envelope) and "zones_floues" in envelope:
            # The envelope already is the reading itself.
            return json.dumps(envelope, ensure_ascii=False)
        for key in _AGY_READING_KEYS:
            if key not in envelope:
                continue
            value = envelope[key]
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            if isinstance(value, str):
                candidate = _strip_code_fences(value)
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return json.dumps(parsed, ensure_ascii=False)
    # Fallback: the raw stdout itself may be the reading (optionally fenced).
    candidate = _strip_code_fences(text)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise VisionError("agy_invalid_json", f"agy did not return valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise VisionError("agy_invalid_json", "agy output is not a JSON object")
    return json.dumps(parsed, ensure_ascii=False)


def _agy_dispatch(
    image_path: str | Path,
    prompt: str,
    *,
    preprocess: str,
    box: Any = None,
    model_name: str = "",
    schema: Mapping[str, Any] | None = None,
    upscale: float | int | None = None,
    cwd: str | Path | None = None,
) -> Any:
    data, _ = _encoded_image(image_path, preprocess, box, upscale=upscale)
    selected_schema = schema or TRANSCRIBE_SCHEMA
    # Every temporary artifact lives inside this directory, never next to the
    # source image; the context manager removes them on success and on error.
    with tempfile.TemporaryDirectory(prefix="stemma-agy-") as temp_dir:
        temp_path = Path(temp_dir)
        crop_path = temp_path / "crop.png"
        schema_path = temp_path / "schema.json"
        crop_path.write_bytes(data)
        schema_path.write_text(json.dumps(selected_schema, ensure_ascii=False), encoding="utf-8")
        working_directory = Path(cwd) if cwd is not None else temp_path
        full_prompt = (
            f"The single image to analyze is at this absolute path: {crop_path}\n"
            "Read that image only (read-only: do not modify, move, or delete it), "
            "then follow the instruction below.\n\n"
            f"{prompt}"
        )
        command = [
            "agy",
            "-p",
            full_prompt,
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--effort",
            "low",
            "--print-timeout",
            "180s",
        ]
        if model_name and model_name != "server-default":
            command.extend(["--model", model_name])
        try:
            # 15s of grace above --print-timeout 180s so agy's own timeout
            # fires first and its partial output remains inspectable.
            completed = subprocess.run(
                command,
                cwd=working_directory,
                capture_output=True,
                text=True,
                timeout=195,
                check=False,
            )
        except FileNotFoundError as exc:
            raise VisionError("agy_missing", "The opt-in agy executable was not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise VisionError("agy_timeout", "The agy backend timed out") from exc
        if completed.returncode != 0:
            combined = f"{completed.stderr or ''}\n{completed.stdout or ''}".lower()
            detail = (completed.stderr or completed.stdout or "").strip()
            if any(marker in combined for marker in _AGY_AUTH_MARKERS):
                raise VisionError("agy_auth_required", f"agy requires authentication before use: {detail}")
            if any(marker in combined for marker in _AGY_PERMISSION_MARKERS):
                raise VisionError("agy_permission_denied", f"agy was refused permission: {detail}")
            raise VisionError("agy_failed", f"agy exited {completed.returncode}: {detail}")
        return _parse_agy_output(completed.stdout or "")


def _dispatch(
    image_path: str | Path,
    prompt: str,
    *,
    backend_name: str,
    model_name: str,
    preprocess: str,
    box: Any = None,
    kind: str = "transcribe",
    upscale: float | int | None = None,
    cwd: str | Path | None = None,
) -> Any:
    """Dispatch one call; tests can replace this function without network."""

    if backend_name == "openai":
        return _openai_dispatch(
            image_path,
            prompt,
            model_name=model_name,
            preprocess=preprocess,
            box=box,
            upscale=upscale,
        )
    if backend_name == "agy":
        return _agy_dispatch(
            image_path,
            prompt,
            preprocess=preprocess,
            box=box,
            model_name=model_name,
            schema=SCREEN_SCHEMA if kind == "screen" else TRANSCRIBE_SCHEMA,
            upscale=upscale,
            cwd=cwd,
        )
    raise VisionError("unknown_backend", f"Unsupported vision backend: {backend_name}")


def _custom_dispatch(backend: Callable[..., Any], request: dict[str, Any]) -> Any:
    """Invoke an injected offline backend using its documented request mapping."""

    return backend(request)


def _backend_name(config: StemmaConfig) -> str:
    return str(os.environ.get("STEMMA_VISION_BACKEND", config.vision.get("backend", "openai"))).lower()


def _model_name(config: StemmaConfig, escalation: bool = False) -> str:
    if escalation:
        return os.environ.get("STEMMA_VISION_ESCALATION_MODEL", "")
    return os.environ.get("STEMMA_VISION_MODEL", "server-default")


def _new_attempt(number: int, backend_name: str, engine: str) -> dict[str, Any]:
    return {
        "attempt": number,
        "backend": backend_name,
        "engine": engine,
        "status": "pending",
        "created_at": now_iso(),
    }


def _finish_attempt(
    attempt: dict[str, Any],
    *,
    reading: dict[str, Any] | None = None,
    raw: Any = None,
    error: str | None = None,
) -> None:
    attempt["status"] = "ok" if reading is not None else "failed"
    attempt["reading"] = reading
    attempt["raw_response"] = raw
    if error:
        attempt["error"] = error
    # Also expose reading fields directly for compact MCP consumers.
    if reading:
        for key, value in reading.items():
            attempt.setdefault(key, value)
    attempt["finished_at"] = now_iso()


def _result(attempts: list[dict[str, Any]], *, escalation_error: str | None = None) -> dict[str, Any]:
    successful = [attempt["reading"] for attempt in attempts if attempt.get("reading") is not None]
    first = successful[0] if successful else {}
    latest = successful[-1] if successful else {}
    diverged = len(successful) > 1 and any(reading != first for reading in successful[1:])
    result = dict(first)
    result.update(
        {
            "attempts": attempts,
            "reading": first,
            "first_reading": first,
            "latest_reading": latest,
            "readings": successful,
            "readings_diverged": diverged,
            "needs_escalation": bool(latest.get("needs_escalation", first.get("needs_escalation", False))),
            "zones_floues": latest.get("zones_floues", first.get("zones_floues", [])),
        }
    )
    if escalation_error:
        result["escalation_error"] = escalation_error
    return result


def _run_call(
    *,
    image_path: Path,
    prompt: str,
    kind: str,
    preprocess: str,
    box: Any,
    config: StemmaConfig,
    budget: Any,
    budget_mode: str,
    backend: Callable[..., Any] | None,
    attempt: dict[str, Any],
    escalation: bool = False,
    upscale: float | int | None = None,
) -> dict[str, Any]:
    reservation = None
    try:
        if budget is not None:
            reservation = budget.reserve(budget_mode, metadata={"kind": kind, "escalation": escalation})
        backend_name = _backend_name(config)
        engine = _model_name(config, escalation=escalation)
        attempt["backend"] = backend_name
        attempt["engine"] = engine
        attempt["effective_preprocess"] = preprocess
        attempt["effective_upscale"] = upscale
        request = {
            "image_path": str(image_path),
            "prompt": prompt,
            "kind": kind,
            "preprocess": preprocess,
            "upscale": upscale,
            "box": box,
            "backend": backend_name,
            "engine": engine,
            "escalation": escalation,
        }
        if backend is not None:
            raw = _custom_dispatch(backend, request)
        else:
            raw = _dispatch(
                image_path,
                prompt,
                backend_name=backend_name,
                model_name=engine,
                preprocess=preprocess,
                box=box,
                kind=kind,
                upscale=upscale,
            )
        reading = validate_reading(raw, kind)
        _finish_attempt(attempt, reading=reading, raw=raw)
        if budget is not None and reservation is not None:
            budget.finalize(reservation, "ok", result={"attempt": attempt["attempt"]})
        return reading
    except Exception as exc:
        _finish_attempt(attempt, raw=locals().get("raw"), error=str(exc))
        if budget is not None and reservation is not None:
            budget.finalize(reservation, "failed", error=str(exc))
        if isinstance(exc, VisionError):
            raise
        raise VisionError("vision_call_failed", str(exc)) from exc


def vision_screen(
    image_path: str | Path,
    targets: Any = None,
    doc_type: str = "auto",
    preprocess: str = "paleo_auto",
    *,
    config: Any = None,
    budget: Any = None,
    backend: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Screen one HD page once; this entry point never escalates."""

    cfg = _config(config)
    budget_tool = _budget(budget, cfg)
    source = Path(image_path).expanduser().resolve()
    try:
        if detect_contact_sheet(source):
            raise VisionError("contact_sheet_rejected", "Contact sheets and multi-panel grids are not accepted")
        _open_image(source).close()
    except VisionError as exc:
        _preflight_reject(budget_tool, "screen", exc.code, image=str(source))
        raise
    except (ImagingError, RuntimeError, OSError) as exc:
        _preflight_reject(budget_tool, "screen", "invalid_image", image=str(source))
        raise VisionError("invalid_image", str(exc)) from exc
    attempt = _new_attempt(1, _backend_name(cfg), _model_name(cfg))
    try:
        _run_call(
            image_path=source,
            prompt=_request_prompt("screen", doc_type, targets),
            kind="screen",
            preprocess=preprocess,
            box=None,
            config=cfg,
            budget=budget_tool,
            budget_mode="screen",
            backend=backend,
            attempt=attempt,
        )
    except VisionError as exc:
        exc.result = _result([attempt])
        exc.result["promotable"] = False
        raise
    result = _result([attempt])
    # A screen reading is navigation only and can never be promoted into the
    # tree; phase2 apply rejects manifest items carrying this marker.
    result["promotable"] = False
    return result


def _validate_transcribe_crop(source: Path, box: Any, config: StemmaConfig) -> tuple[Path, Any]:
    if box is None:
        if not verify_crop_sidecar(source):
            raise VisionError(
                "crop_required",
                "vision_transcribe requires a strictly smaller box or a verified enhance_crop sidecar",
            )
        return source, None
    image = _open_image(source)
    try:
        width, height = image.width, image.height
        normalised = _normalise_box(box, width, height)
    finally:
        image.close()
    assert normalised is not None
    left, top, right, bottom = normalised
    # Pre-padding check: the requested box itself must be strictly smaller
    # than the full page, before any safety padding is added.
    if (right - left) * (bottom - top) >= width * height:
        raise VisionError("crop_required", "The transcription box must be strictly smaller than the full page")
    # Safety padding, clamped to the source dimensions.
    pad_right = min(60, width)
    pad_bottom = min(60, height)
    effective = (left, top, min(right + pad_right, width), min(bottom + pad_bottom, height))
    if effective == (0, 0, width, height):
        # The padded box would cover the full page; shrink the padding so the
        # effective crop stays strictly smaller and enhance_crop never marks
        # the sidecar with full_page=True (is_act_crop=False).
        if right < width:
            pad_right = min(pad_right, width - right - 1)
        elif bottom < height:
            pad_bottom = min(pad_bottom, height - bottom - 1)
    # Collision-free slug bound to the source bytes, the box, and the padding.
    source_sha256 = sha256_file(source)
    box_hash = hashlib.sha256(
        f"{source_sha256}|{left},{top},{right},{bottom}|{pad_right},{pad_bottom}".encode()
    ).hexdigest()[:8]
    # Keep the slug filesystem-safe so config.crop_dir(slug) and the
    # enhance_crop destination always agree on the same path.
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{source.stem}-{box_hash}").strip(".-") or f"crop-{box_hash}"
    candidate = config.crop_dir(slug) / f"{slug}.png"
    if candidate.is_file():
        status = crop_sidecar_status(candidate)
        if status.get("valid"):
            meta = status.get("metadata") or {}
            if (
                meta.get("source_sha256") == source_sha256
                and meta.get("box") == [left, top, right, bottom]
                and meta.get("pad_right") == pad_right
                and meta.get("pad_bottom") == pad_bottom
            ):
                # Exact same (source, box, padding): reuse the verified crop
                # instead of failing on the no-clobber write.
                return candidate, None
    # Materialize the sub-image through the same enhancement/sidecar path as
    # other act crops, so the backend never receives an unverified full page.
    crop = enhance_crop(
        source,
        normalised,
        slug=slug,
        preset="raw_crop",
        config=config,
        pad_right=pad_right,
        pad_bottom=pad_bottom,
    )
    return Path(crop["output_path"]), None


def vision_transcribe(
    image_path: str | Path,
    box: Any = None,
    doc_type: str = "auto",
    preprocess: str = "paleo_auto",
    *,
    config: Any = None,
    budget: Any = None,
    backend: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Transcribe a verified act crop, with at most one server escalation."""

    cfg = _config(config)
    budget_tool = _budget(budget, cfg)
    source = Path(image_path).expanduser().resolve()
    dispatch_preprocess = preprocess
    dispatch_upscale: float | int | None = None
    try:
        if box is None and verify_crop_sidecar(source):
            # A verified crop is already a deliberate act-level input.
            status = crop_sidecar_status(source)
            sidecar_preset = (status.get("metadata") or {}).get("preset")
            if sidecar_preset not in (None, "raw_crop"):
                # enhance_crop already preprocessed (and possibly upscaled)
                # this crop; dispatch raw bytes at 1.0 so the image is never
                # preprocessed or upscaled a second time.
                dispatch_preprocess = "raw_crop"
                dispatch_upscale = 1.0
        elif detect_contact_sheet(source):
            raise VisionError("contact_sheet_rejected", "Contact sheets and multi-panel grids are not accepted")
        dispatch_path, dispatch_box = _validate_transcribe_crop(source, box, cfg)
    except VisionError as exc:
        _preflight_reject(budget_tool, "transcribe", exc.code, image=str(source))
        raise
    except (ImagingError, RuntimeError, OSError) as exc:
        _preflight_reject(budget_tool, "transcribe", "invalid_image", image=str(source))
        raise VisionError("invalid_image", str(exc)) from exc
    attempts: list[dict[str, Any]] = []
    first_attempt = _new_attempt(1, _backend_name(cfg), _model_name(cfg))
    attempts.append(first_attempt)
    try:
        first = _run_call(
            image_path=dispatch_path,
            prompt=_request_prompt("transcribe", doc_type, None),
            kind="transcribe",
            preprocess=dispatch_preprocess,
            box=dispatch_box,
            config=cfg,
            budget=budget_tool,
            budget_mode="transcribe",
            backend=backend,
            attempt=first_attempt,
            upscale=dispatch_upscale,
        )
    except VisionError as exc:
        exc.result = _result(attempts)
        exc.result["effective_preprocess"] = dispatch_preprocess
        exc.result["effective_upscale"] = dispatch_upscale
        raise
    escalation_engine = os.environ.get("STEMMA_VISION_ESCALATION_MODEL", "")
    escalation_error: str | None = None
    if first.get("needs_escalation") and escalation_engine:
        second_attempt = _new_attempt(2, _backend_name(cfg), escalation_engine)
        attempts.append(second_attempt)
        try:
            _run_call(
                image_path=dispatch_path,
                prompt=_request_prompt("transcribe", doc_type, None),
                kind="transcribe",
                preprocess=dispatch_preprocess,
                box=dispatch_box,
                config=cfg,
                budget=budget_tool,
                budget_mode="carbon",
                backend=backend,
                attempt=second_attempt,
                escalation=True,
                upscale=dispatch_upscale,
            )
        except VisionError as exc:
            # The first reading remains authoritative and preserved.
            escalation_error = str(exc)
    result = _result(attempts, escalation_error=escalation_error)
    result["effective_preprocess"] = dispatch_preprocess
    result["effective_upscale"] = dispatch_upscale
    return result


__all__ = [
    "PROMOTABLE_KEYS",
    "SCREEN_SCHEMA",
    "TRANSCRIBE_SCHEMA",
    "VisionError",
    "VisionResponseError",
    "validate_json_schema",
    "validate_reading",
    "validate_response",
    "vision_screen",
    "vision_transcribe",
]
