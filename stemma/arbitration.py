"""Append-only human arbitration for competing vision readings.

Lot 1 extends the historical ``reading`` entries with an optional
``word_crop`` kind: one uncertain word on a scan image, pinned by a
normalized/pixel ``bbox``, an image SHA-256, an optional IIIF service URL
(region computed through :func:`stemma.connectors.iiif.build_word_annotation`,
never reimplemented), and a ``line_text`` that must carry explicit
uncertainty markup.  Every existing signature, alias, ID format and
append-only JSONL behavior is preserved; legacy records without ``kind``
are surfaced as ``kind == "reading"``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import StemmaConfig
from .reading_qa import UNCERTAIN_TOKEN_RE
from .search_links import validate_https_url
from .source_integrity import sha256_file
from .state_io import append_jsonl, now_iso, read_jsonl

_ENTRY_ID = re.compile(r"^V\d{1,2}-C\d{1,2}$")
_ARBITRATION_KINDS = ("reading", "word_crop")
_NORMALIZED_EPSILON = 1e-6

MAX_EXAMPLES = 12
_MAX_EXAMPLE_LABEL = 80
_MAX_EXAMPLE_NOTE = 500


class ArbitrationError(ValueError):
    """Raised for invalid or conflicting arbitration records."""


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _log_path(config: Any = None, state_dir: str | Path | None = None) -> Path:
    return _state_dir(config, state_dir) / "arbitration.jsonl"


def _assert_no_symlink(path: str | Path) -> Path:
    """Resolve *path* after refusing EVERY symlink component (dangling included).

    The lexical walk runs before ``.resolve()`` so a symlink can never hide
    behind resolution; the resolved path is returned for hashing/cropping.
    """

    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    current = raw
    while True:
        if current.is_symlink():
            raise ArbitrationError(f"Refusing a symlinked image path component: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent
    return raw.resolve()


def _normalize_bbox(bbox: Sequence[float] | Mapping[str, float]) -> dict[str, Any]:
    """Validate an ``(x, y, w, h)`` box and return it with its unit.

    A mapping may declare ``unit`` explicitly (``"normalized"`` or
    ``"pixel"``); otherwise a box whose values all lie in 0..1 and fit
    inside the image is ``normalized``, anything else is ``pixel``.  An
    ambiguous box (all values in 0..1 but overflowing the image) is
    refused instead of being silently misinterpreted.
    """

    if isinstance(bbox, Mapping):
        missing = [key for key in ("x", "y", "w", "h") if key not in bbox]
        if missing:
            raise ArbitrationError(f"bbox mapping is missing keys: {', '.join(missing)}")
        raw_values = [bbox[key] for key in ("x", "y", "w", "h")]
        declared_unit = bbox.get("unit")
    elif isinstance(bbox, Sequence) and not isinstance(bbox, (str, bytes)):
        raw_values = list(bbox)
        declared_unit = None
    else:
        raise ArbitrationError("bbox must be a sequence of 4 floats or a mapping with x/y/w/h keys")
    if len(raw_values) != 4:
        raise ArbitrationError("bbox must contain exactly 4 values (x, y, w, h)")
    try:
        x, y, w, h = (float(value) for value in raw_values)
    except (TypeError, ValueError) as exc:
        raise ArbitrationError("bbox values must be numbers") from exc
    if not all(math.isfinite(value) for value in (x, y, w, h)):
        raise ArbitrationError("bbox values must be finite")
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise ArbitrationError(f"bbox requires x >= 0, y >= 0, w > 0, h > 0: {(x, y, w, h)}")
    if declared_unit is not None:
        unit = str(declared_unit).strip().lower()
        if unit not in {"normalized", "pixel"}:
            raise ArbitrationError(f"bbox unit must be 'normalized' or 'pixel', got {declared_unit!r}")
    elif all(0.0 <= value <= 1.0 for value in (x, y, w, h)):
        if x + w > 1.0 + _NORMALIZED_EPSILON or y + h > 1.0 + _NORMALIZED_EPSILON:
            raise ArbitrationError(
                f"bbox looks normalized (0..1) but exceeds the image bounds: {(x, y, w, h)}; "
                "pass unit='pixel' explicitly for pixel boxes"
            )
        unit = "normalized"
    else:
        unit = "pixel"
    if unit == "normalized" and (x + w > 1.0 + _NORMALIZED_EPSILON or y + h > 1.0 + _NORMALIZED_EPSILON):
        raise ArbitrationError(f"normalized bbox exceeds the image bounds: {(x, y, w, h)}")
    return {"x": x, "y": y, "w": w, "h": h, "unit": unit}


def _normalize_example(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one handwriting example: label + image (+ optional bbox/note).

    The image path refuses every symlink component before resolution, must
    be an existing file, and is persisted as the resolved path string plus
    its SHA-256 — same contract as the entry-level ``image_path``.
    """

    if not isinstance(raw, Mapping):
        raise ArbitrationError("each example must be a mapping")
    label = raw.get("label")
    if not isinstance(label, str) or not label.strip():
        raise ArbitrationError("example label must be a non-empty string")
    label_text = label.strip()
    if len(label_text) > _MAX_EXAMPLE_LABEL:
        raise ArbitrationError(f"example label must be at most {_MAX_EXAMPLE_LABEL} characters, got {len(label_text)}")
    image_path = raw.get("image_path")
    if image_path is None or not str(image_path).strip():
        raise ArbitrationError("example image_path is required")
    resolved = _assert_no_symlink(str(image_path))
    if not resolved.is_file():
        raise ArbitrationError(f"example image_path is not an existing file: {resolved}")
    example: dict[str, Any] = {
        "label": label_text,
        "image_path": str(resolved),
        "image_sha256": sha256_file(resolved),
    }
    bbox = raw.get("bbox")
    if bbox is not None:
        example["bbox"] = _normalize_bbox(bbox)
    note = raw.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise ArbitrationError("example note must be a string")
    note_text = note.strip()
    if len(note_text) > _MAX_EXAMPLE_NOTE:
        raise ArbitrationError(f"example note must be at most {_MAX_EXAMPLE_NOTE} characters, got {len(note_text)}")
    example["note"] = note_text
    return example


def _normalize_examples(examples: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Validate an optional examples sequence (cap: ``MAX_EXAMPLES``)."""

    if examples is None:
        return []
    if isinstance(examples, (str, bytes)) or not isinstance(examples, Sequence):
        raise ArbitrationError("examples must be a sequence of mappings")
    if len(examples) > MAX_EXAMPLES:
        raise ArbitrationError(f"at most {MAX_EXAMPLES} examples are allowed, got {len(examples)}")
    return [_normalize_example(raw) for raw in examples]


def _reading_text(reading: Any) -> str:
    """Render one competing reading as plain text for annotations."""

    if isinstance(reading, Mapping):
        for key in ("text", "reading", "value"):
            value = reading.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return str(dict(reading))
    return str(reading)


def _iiif_region_url(
    service_url: str,
    bbox: Mapping[str, Any],
    readings: Sequence[Any],
    identifier: str,
    image_sha256: str | None,
) -> str:
    """Compute the IIIF ``pct:`` region URL through connectors.iiif.

    The 0..1 normalized box is converted to 0..100 percent floats here;
    all ``pct:`` math itself lives in
    :func:`stemma.connectors.iiif.build_word_annotation`.
    """

    from .connectors.iiif import build_word_annotation

    percent = [float(bbox["x"]) * 100.0, float(bbox["y"]) * 100.0, float(bbox["w"]) * 100.0, float(bbox["h"]) * 100.0]
    annotation = build_word_annotation(
        service_url,
        percent,
        _reading_text(readings[0]),
        source_sha256=image_sha256,
        entry_id=identifier,
    )
    return str(annotation["region_url"])


def _generate_word_crops(
    identifier: str,
    image_path: Path,
    bbox: Mapping[str, Any],
    crops_dir: Path,
) -> tuple[list[str], str, str | None]:
    """Attempt the word + line-strip Pillow crops for one word_crop entry.

    Returns ``(paths, status, error)``.  Pillow absence is a clean
    ``"no_pillow"`` queue state, never an exception; unreadable images
    yield ``"error"`` with the message.  Invalid input (pixel-limit
    exceeded, box outside the image) raises :class:`ArbitrationError`.
    """

    try:
        from PIL import Image, ImageOps
    except ImportError:
        return [], "no_pillow", None
    from .imaging import MAX_IMAGE_PIXELS

    try:
        image = Image.open(image_path)
    except Image.DecompressionBombError as exc:
        raise ArbitrationError(f"Cannot read image {image_path}: {exc}") from exc
    except (OSError, ValueError) as exc:
        return [], "error", str(exc)
    try:
        pixels = image.width * image.height
        if pixels > MAX_IMAGE_PIXELS:
            raise ArbitrationError(
                f"Image {image_path} has {pixels} pixels, above the {MAX_IMAGE_PIXELS} pixel safety limit"
            )
        try:
            image.load()
            transposed = ImageOps.exif_transpose(image)
        except (OSError, ValueError) as exc:
            return [], "error", str(exc)
    finally:
        image.close()
    try:
        width, height = transposed.size
        x, y, w, h = (float(bbox[key]) for key in ("x", "y", "w", "h"))
        if bbox.get("unit") == "normalized":
            left, top = x * width, y * height
            right, bottom = (x + w) * width, (y + h) * height
        else:
            left, top, right, bottom = x, y, x + w, y + h
        left = min(max(left, 0.0), float(width))
        top = min(max(top, 0.0), float(height))
        right = min(max(right, 0.0), float(width))
        bottom = min(max(bottom, 0.0), float(height))
        if right <= left or bottom <= top:
            raise ArbitrationError(f"bbox {(x, y, w, h)} is outside image {image_path} size {(width, height)}")
        word = transposed.crop((round(left), round(top), round(right), round(bottom)))
        line_top = max(0.0, top - (bottom - top))
        line_bottom = min(float(height), bottom + (bottom - top))
        line = transposed.crop((0, round(line_top), width, round(line_bottom)))
        crops_dir.mkdir(parents=True, exist_ok=True)
        word_path = crops_dir / f"{identifier}-word.png"
        line_path = crops_dir / f"{identifier}-line.png"
        try:
            word.save(word_path, format="PNG")
            line.save(line_path, format="PNG")
        except (OSError, ValueError) as exc:
            return [], "error", str(exc)
        finally:
            word.close()
            line.close()
        return [str(word_path), str(line_path)], "generated", None
    finally:
        transposed.close()


def add_entry(
    entry_id: str | Mapping[str, Any],
    field: str | None = None,
    question: str | None = None,
    readings: Sequence[Any] | None = None,
    crop_paths: Sequence[str] | None = None,
    gedcom_consequence: str = "",
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    reference: str | None = None,
    independence_group: str | None = None,
    independence_note: str | None = None,
    kind: str = "reading",
    bbox: Sequence[float] | Mapping[str, float] | None = None,
    image_path: str | Path | None = None,
    iiif_service_url: str | None = None,
    line_text: str | None = None,
    generate_crops: bool = True,
    examples: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Open one atomic field question; existing IDs are never overwritten.

    ``kind`` is ``"reading"`` (the historical behavior, record shape
    unchanged) or ``"word_crop"`` (one uncertain word on a scan).  A word
    crop may carry a validated ``bbox`` (normalized 0..1, or pixel floats),
    an ``image_path`` (every symlink component refused before resolution,
    SHA-256 persisted), an ``iiif_service_url`` (strict ``https://``;
    paired with a normalized bbox it yields an honest IIIF ``pct:``
    region), and a ``line_text`` that MUST carry explicit uncertainty
    markup (``[?word]``, ``[a|b]``, ``[illegible]``).  When Pillow is
    available and ``generate_crops`` is true, word + line-strip crops are
    written under ``state/arbitration-crops/``; without Pillow the entry
    is queued with ``crop_status: "no_pillow"`` and the core operation
    never fails.  ``examples`` optionally attaches up to ``MAX_EXAMPLES``
    handwriting examples (label + image + optional bbox/note); the key is
    omitted from the record entirely when none are given, so existing
    records keep their exact shape.
    """

    if isinstance(entry_id, Mapping):
        data = dict(entry_id)
        entry_id = str(data.get("entry_id", data.get("id", "")))
        field = data.get("field", field)
        question = data.get("question", question)
        readings = data.get("readings", readings)
        crop_paths = data.get("crop_paths", crop_paths)
        gedcom_consequence = data.get("gedcom_consequence", gedcom_consequence)
        reference = data.get("reference", reference)
        independence_group = data.get("independence_group", independence_group)
        independence_note = data.get("independence_note", independence_note)
        kind = data.get("kind", kind)
        bbox = data.get("bbox", bbox)
        image_path = data.get("image_path", image_path)
        iiif_service_url = data.get("iiif_service_url", iiif_service_url)
        line_text = data.get("line_text", line_text)
        generate_crops = data.get("generate_crops", generate_crops)
        examples = data.get("examples", examples)
    identifier = str(entry_id)
    if not _ENTRY_ID.fullmatch(identifier):
        raise ArbitrationError("Arbitration ID must look like V01-C01")
    kind_value = str(kind).strip().lower()
    if kind_value not in _ARBITRATION_KINDS:
        raise ArbitrationError(f"kind must be one of {_ARBITRATION_KINDS}, got {kind!r}")
    if not isinstance(field, str) or not field.strip() or isinstance(field, (list, tuple)):
        raise ArbitrationError("One non-empty atomic field is required")
    if not isinstance(question, str) or not question.strip():
        raise ArbitrationError("One atomic question is required")
    if readings is None or isinstance(readings, (str, bytes)) or not isinstance(readings, Sequence) or not readings:
        raise ArbitrationError("Competing readings must be a non-empty sequence")
    normalized_bbox = _normalize_bbox(bbox) if bbox is not None else None
    resolved_image: Path | None = None
    image_sha256: str | None = None
    if image_path is not None:
        resolved_image = _assert_no_symlink(image_path)
        if not resolved_image.is_file():
            raise ArbitrationError(f"image_path is not an existing file: {resolved_image}")
        image_sha256 = sha256_file(resolved_image)
    service_url: str | None = None
    if iiif_service_url is not None:
        try:
            service_url = validate_https_url(str(iiif_service_url))
        except ValueError as exc:
            raise ArbitrationError(f"iiif_service_url is invalid: {exc}") from exc
    tokens: list[str] = []
    if line_text is not None:
        if not isinstance(line_text, str) or not line_text.strip():
            raise ArbitrationError("line_text must be a non-empty string when provided")
        tokens = UNCERTAIN_TOKEN_RE.findall(line_text)
        if kind_value == "word_crop" and not tokens:
            raise ArbitrationError(
                "word_crop line_text must carry explicit uncertainty markup: [?word], [a|b], or [illegible]"
            )
    normalized_examples = _normalize_examples(examples)
    path = _log_path(config, state_dir)
    existing = read_jsonl(path)
    if any(record.get("event") == "open" and record.get("id") == identifier for record in existing):
        raise ArbitrationError(f"Arbitration entry already exists: {identifier}")
    record = {
        "event": "open",
        "id": identifier,
        "entry_id": identifier,
        "field": field.strip(),
        "question": question.strip(),
        "readings": list(readings),
        "crop_paths": list(crop_paths or []),
        "gedcom_consequence": gedcom_consequence,
        "reference": reference,
        "independence_group": independence_group,
        "independence_note": independence_note,
        "status": "open",
        "created_at": now_iso(),
    }
    if kind_value != "reading":
        record["kind"] = kind_value
    if normalized_bbox is not None:
        record["bbox"] = normalized_bbox
    if resolved_image is not None:
        record["image_path"] = str(resolved_image)
        record["image_sha256"] = image_sha256
    if service_url is not None:
        record["iiif_service_url"] = service_url
        if normalized_bbox is not None and normalized_bbox["unit"] == "normalized":
            record["iiif_region"] = _iiif_region_url(service_url, normalized_bbox, readings, identifier, image_sha256)
    if line_text is not None:
        record["line_text"] = line_text
        record["tokens"] = tokens
    if normalized_examples:
        record["examples"] = normalized_examples
    if kind_value == "word_crop":
        crop_status, crop_error = _apply_crops(
            record, identifier, resolved_image, normalized_bbox, generate_crops, config, state_dir
        )
        record["crop_status"] = crop_status
        if crop_error:
            record["crop_error"] = crop_error
    append_jsonl(path, record)
    return dict(record)


def _apply_crops(
    record: dict[str, Any],
    identifier: str,
    resolved_image: Path | None,
    normalized_bbox: Mapping[str, Any] | None,
    generate_crops: bool,
    config: Any,
    state_dir: str | Path | None,
) -> tuple[str, str | None]:
    """Generate word/line crops when possible; return ``(crop_status, error)``."""

    if resolved_image is None or normalized_bbox is None:
        return "pending", None
    if not generate_crops:
        return "skipped", None
    crops_dir = _state_dir(config, state_dir) / "arbitration-crops"
    paths, status, error = _generate_word_crops(identifier, resolved_image, normalized_bbox, crops_dir)
    if paths:
        record["crop_paths"] = [*record.get("crop_paths", []), *paths]
    return status, error


def _current_records(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    current: dict[str, dict[str, Any]] = {}
    for record in records:
        identifier = str(record.get("id", record.get("entry_id", "")))
        if not identifier:
            continue
        if record.get("event") == "open" or record.get("status") == "open":
            entry = dict(record)
            if isinstance(entry.get("examples"), list):
                entry["examples"] = [dict(example) for example in entry["examples"]]
            current[identifier] = entry
        elif record.get("event") == "example_added":
            entry = current.get(identifier)
            example = record.get("example")
            if entry is None or not isinstance(example, Mapping):
                continue
            examples = entry.get("examples")
            if not isinstance(examples, list):
                examples = []
                entry["examples"] = examples
            examples.append(dict(example))
        elif record.get("event") in {"resolve", "resolution"} or record.get("status") == "resolved":
            previous = current.get(identifier, {"id": identifier, "entry_id": identifier})
            previous.update(record)
            previous["id"] = identifier
            previous["entry_id"] = identifier
            previous["status"] = "resolved"
            current[identifier] = previous
    return current


def list_entries(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return current entries, optionally filtered by open/resolved status.

    Every entry carries ``kind``: legacy records without the key are
    surfaced as ``"reading"``.
    """

    if status is not None and status not in {"open", "resolved"}:
        raise ValueError("status must be 'open' or 'resolved'")
    records = read_jsonl(_log_path(config, state_dir))
    current = _current_records(records)
    entries: list[dict[str, Any]] = []
    for entry in current.values():
        if status is not None and entry.get("status") != status:
            continue
        entry.setdefault("kind", "reading")
        entries.append(entry)
    return entries


def image_changed(entry: Mapping[str, Any]) -> bool:
    """True when the scan image changed since the entry pinned its hash.

    Compares the current ``sha256_file()`` of ``image_path`` against
    ``resolved_image_sha256`` (when the entry was resolved) or else
    ``image_sha256``.  Returns False when no hash is pinned or the file is
    missing/unreadable — absence of evidence is not evidence of change.
    """

    image_path = entry.get("image_path")
    expected = entry.get("resolved_image_sha256") or entry.get("image_sha256")
    if not image_path or not expected:
        return False
    path = Path(str(image_path))
    try:
        if not path.is_file():
            return False
        current = sha256_file(path)
    except OSError:
        return False
    return current != str(expected).strip().lower()


def resolve_entry(
    entry_id: str,
    decision: str,
    reference: str,
    *,
    note: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
    image_changed_ok: bool = False,
) -> dict[str, Any]:
    """Append a human decision and reference without editing the open record.

    For ``kind == "word_crop"`` entries the scan image is re-hashed: when
    it changed since the entry pinned its hash, resolution is refused
    unless the human explicitly passes ``image_changed_ok=True``.  The
    resolve record persists ``resolved_image_sha256`` (the image as it was
    at resolution time) so later :func:`image_changed` checks compare
    against the resolved state.
    """

    if not decision.strip() or not reference.strip():
        raise ArbitrationError("A human decision and reference are required")
    path = _log_path(config, state_dir)
    current = _current_records(read_jsonl(path))
    entry = current.get(entry_id)
    if entry is None:
        raise ArbitrationError(f"Unknown arbitration entry: {entry_id}")
    if entry.get("status") == "resolved":
        raise ArbitrationError(f"Arbitration entry is already resolved: {entry_id}")
    entry_kind = str(entry.get("kind", "reading"))
    resolved_image_sha256: str | None = None
    if entry_kind == "word_crop":
        if image_changed(entry) and not image_changed_ok:
            raise ArbitrationError(
                f"The scan image for {entry_id} changed since the entry was opened; "
                "re-verify the crop and pass image_changed_ok=True to resolve anyway"
            )
        image_path = entry.get("image_path")
        if image_path:
            candidate = Path(str(image_path))
            try:
                if candidate.is_file():
                    resolved_image_sha256 = sha256_file(candidate)
            except OSError:
                resolved_image_sha256 = None
    record = {
        "event": "resolve",
        "id": entry_id,
        "entry_id": entry_id,
        "status": "resolved",
        "decision": decision,
        "reference": reference,
        "note": note,
        "resolved_at": now_iso(),
    }
    if entry_kind == "word_crop":
        record["resolved_image_sha256"] = resolved_image_sha256
    append_jsonl(path, record)
    return dict(record)


def add_example(
    entry_id: str,
    label: str,
    image_path: str | Path,
    *,
    bbox: Sequence[float] | Mapping[str, float] | None = None,
    note: str = "",
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append one handwriting example to an OPEN entry (append-only event).

    Refuses unknown entries, already-resolved entries, and entries that
    already hold ``MAX_EXAMPLES`` examples.  The projected entry exposes
    the examples in append order under ``entry["examples"]`` (stable
    indices ``0..N-1``).
    """

    identifier = str(entry_id)
    path = _log_path(config, state_dir)
    entry = _current_records(read_jsonl(path)).get(identifier)
    if entry is None:
        raise ArbitrationError(f"Unknown arbitration entry: {identifier}")
    if entry.get("status") == "resolved":
        raise ArbitrationError(f"Arbitration entry is already resolved: {identifier}")
    existing = entry.get("examples")
    count = len(existing) if isinstance(existing, list) else 0
    if count >= MAX_EXAMPLES:
        raise ArbitrationError(f"Entry {identifier} already has {count} examples (the maximum is {MAX_EXAMPLES})")
    example = _normalize_example({"label": label, "image_path": image_path, "bbox": bbox, "note": note})
    record = {
        "event": "example_added",
        "id": identifier,
        "entry_id": identifier,
        "example": example,
        "created_at": now_iso(),
    }
    append_jsonl(path, record)
    return dict(record)


def export_word_annotation(
    entry_id: str,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Rebuild the W3C word annotation for one entry via connectors.iiif.

    Requires an ``iiif_service_url`` and a normalized 0..1 ``bbox`` on the
    entry; the reading is the resolved ``decision`` when present, else the
    first competing reading.  Pure local computation, zero network.
    """

    entry = next(
        (item for item in list_entries(config, state_dir=state_dir) if str(item.get("id")) == str(entry_id)),
        None,
    )
    if entry is None:
        raise ArbitrationError(f"Unknown arbitration entry: {entry_id}")
    service_url = entry.get("iiif_service_url")
    bbox = entry.get("bbox")
    if not isinstance(service_url, str) or not service_url.strip():
        raise ArbitrationError(f"Entry {entry_id} has no iiif_service_url to export")
    if not isinstance(bbox, Mapping) or bbox.get("unit") != "normalized":
        raise ArbitrationError(f"Entry {entry_id} has no normalized 0..1 bbox; a IIIF pct: region cannot be computed")
    from .connectors.iiif import build_word_annotation

    percent = [
        float(bbox["x"]) * 100.0,
        float(bbox["y"]) * 100.0,
        float(bbox["w"]) * 100.0,
        float(bbox["h"]) * 100.0,
    ]
    decision = entry.get("decision")
    readings = entry.get("readings")
    if isinstance(decision, str) and decision.strip():
        reading = decision.strip()
    elif isinstance(readings, Sequence) and not isinstance(readings, (str, bytes)) and readings:
        reading = _reading_text(readings[0])
    else:
        reading = str(entry.get("question", ""))
    annotation = build_word_annotation(
        service_url.strip(),
        percent,
        reading,
        status="confirmed" if entry.get("status") == "resolved" else "tentative",
        source_sha256=entry.get("resolved_image_sha256") or entry.get("image_sha256"),
        entry_id=str(entry_id),
    )
    return dict(annotation)


def resolved_entries(config: Any = None, *, state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    return list_entries(config, state_dir=state_dir, status="resolved")


# Functional aliases matching the CLI vocabulary.
add_arbitration = add_entry
list_arbitration = list_entries
resolve_arbitration = resolve_entry
add = add_entry
resolve = resolve_entry

__all__ = [
    "MAX_EXAMPLES",
    "ArbitrationError",
    "add",
    "add_arbitration",
    "add_entry",
    "add_example",
    "export_word_annotation",
    "image_changed",
    "list_arbitration",
    "list_entries",
    "resolve",
    "resolve_arbitration",
    "resolve_entry",
    "resolved_entries",
]
