"""Vision entry points with strict readings, crop proof, and bounded escalation."""

from __future__ import annotations

import base64
import io
import json
import os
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
    detect_contact_sheet,
    enhance_crop,
    prepare_image,
    verify_crop_sidecar,
)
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
    "required": ["doc_type", "zones_floues", "needs_escalation"],
    "properties": {
        "doc_type": {"type": "string"},
        "zones_floues": {"type": "array"},
        "needs_escalation": {"type": "boolean"},
    },
}
TRANSCRIBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["text", "zones_floues", "needs_escalation"],
    "properties": {
        "text": {"type": "string"},
        "zones_floues": {"type": "array"},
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
    selected_schema = schema or (SCREEN_SCHEMA if kind == "screen" else TRANSCRIBE_SCHEMA)
    validated = validate_json_schema(reading, selected_schema)
    if kind == "screen":
        # vision_screen is navigation only: it must never carry promotable
        # genealogical claims (parents, events, dates).
        leaked = [key for key in PROMOTABLE_KEYS if key in validated]
        if leaked:
            raise VisionResponseError(
                "screen_navigation_only",
                f"vision_screen is navigation only; promotable keys are forbidden: {', '.join(leaked)}",
            )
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


def _encoded_image(image_path: str | Path, preprocess: str, box: Any = None) -> tuple[bytes, float]:
    image = _open_image(image_path)
    normalised = _normalise_box(box, image.width, image.height)
    if normalised is not None:
        image = image.crop(normalised)
    processed, factor = prepare_image(image, preset=preprocess)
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
) -> Any:
    try:
        import httpx
    except ImportError as exc:
        raise VisionError("http_missing", "Install stemma[vision] for the OpenAI-compatible backend") from exc
    data, _ = _encoded_image(image_path, preprocess, box)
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


def _agy_dispatch(
    image_path: str | Path,
    prompt: str,
    *,
    preprocess: str,
    box: Any = None,
    cwd: str | Path | None = None,
) -> Any:
    data, _ = _encoded_image(image_path, preprocess, box)
    working_directory = Path(cwd or Path(image_path).resolve().parent)
    working_directory.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="stemma-vision-",
            suffix=".png",
            dir=working_directory,
            delete=False,
        ) as handle:
            handle.write(data)
            temporary_name = handle.name
        command = ["agy", "--headless", "--effort", "low", "--prompt", prompt, temporary_name]
        try:
            completed = subprocess.run(
                command,
                cwd=working_directory,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except FileNotFoundError as exc:
            raise VisionError("agy_missing", "The opt-in agy executable was not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise VisionError("agy_timeout", "The agy backend timed out") from exc
        if completed.returncode != 0:
            raise VisionError("agy_failed", f"agy exited {completed.returncode}: {completed.stderr.strip()}")
        return completed.stdout
    finally:
        if temporary_name:
            try:
                Path(temporary_name).unlink()
            except OSError:
                pass


def _dispatch(
    image_path: str | Path,
    prompt: str,
    *,
    backend_name: str,
    model_name: str,
    preprocess: str,
    box: Any = None,
    cwd: str | Path | None = None,
) -> Any:
    """Dispatch one call; tests can replace this function without network."""

    if backend_name == "openai":
        return _openai_dispatch(image_path, prompt, model_name=model_name, preprocess=preprocess, box=box)
    if backend_name == "agy":
        return _agy_dispatch(image_path, prompt, preprocess=preprocess, box=box, cwd=cwd)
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
) -> dict[str, Any]:
    reservation = None
    try:
        if budget is not None:
            reservation = budget.reserve(budget_mode, metadata={"kind": kind, "escalation": escalation})
        backend_name = _backend_name(config)
        engine = _model_name(config, escalation=escalation)
        attempt["backend"] = backend_name
        attempt["engine"] = engine
        request = {
            "image_path": str(image_path),
            "prompt": prompt,
            "kind": kind,
            "preprocess": preprocess,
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
                cwd=image_path.parent,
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
    if (right - left) * (bottom - top) >= width * height:
        raise VisionError("crop_required", "The transcription box must be strictly smaller than the full page")
    # Materialize the sub-image through the same enhancement/sidecar path as
    # other act crops, so the backend never receives an unverified full page.
    # Safety padding is disabled here: the box was already validated as
    # strictly smaller, and padding must not silently grow it back to full page.
    crop = enhance_crop(
        source,
        normalised,
        slug=f"{source.stem}-crop",
        preset="raw_crop",
        config=config,
        pad_right=0,
        pad_bottom=0,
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
    try:
        if box is None and verify_crop_sidecar(source):
            # A verified crop is already a deliberate act-level input.
            pass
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
            preprocess=preprocess,
            box=dispatch_box,
            config=cfg,
            budget=budget_tool,
            budget_mode="transcribe",
            backend=backend,
            attempt=first_attempt,
        )
    except VisionError as exc:
        exc.result = _result(attempts)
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
                preprocess=preprocess,
                box=dispatch_box,
                config=cfg,
                budget=budget_tool,
                budget_mode="carbon",
                backend=backend,
                attempt=second_attempt,
                escalation=True,
            )
        except VisionError as exc:
            # The first reading remains authoritative and preserved.
            escalation_error = str(exc)
    return _result(attempts, escalation_error=escalation_error)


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
