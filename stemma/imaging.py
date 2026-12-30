"""Image preprocessing, contact-sheet detection, and verified act crops."""

from __future__ import annotations

import fnmatch
import hashlib
import io
import math
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state_io import atomic_write_json, now_iso

# Decompression-bomb guard: images with more pixels than this are refused
# before ``image.load()``.  PIL's own ``Image.MAX_IMAGE_PIXELS`` guard may
# reject even earlier; both surface as :class:`ImagingError`.  The limit is
# configurable per call (``max_pixels``) or via ``vision.max_image_pixels`` /
# top-level ``max_image_pixels`` in ``stemma.yaml``.
MAX_IMAGE_PIXELS = 120_000_000

# EXIF orientation tag (ExifTags.Base.Orientation), referenced by number so
# no version-specific PIL import is needed.
_EXIF_ORIENTATION_TAG = 0x0112


class ImagingError(ValueError):
    """Raised for invalid image operations."""


class CropVerificationError(ImagingError):
    """Raised when a crop does not match its authenticated sidecar."""


@dataclass(frozen=True)
class UpscalePolicy:
    """One upscale policy shared by crop enhancement and vision calls."""

    automatic_threshold: int = 1600
    automatic_factor: float = 2.0
    max_dimension: int = 4096

    def factor(self, width: int, height: int, requested: float | int | None = None) -> float:
        if requested is not None:
            factor = float(requested)
            if factor < 1:
                raise ImagingError("upscale must be at least 1")
        else:
            factor = self.automatic_factor if max(width, height) < self.automatic_threshold else 1.0
        largest = max(width, height) * factor
        if largest > self.max_dimension:
            factor = max(1.0, self.max_dimension / max(width, height))
        # Avoid surprising floating point factors in sidecars and filenames.
        return round(factor, 3)


DEFAULT_UPSCALE_POLICY = UpscalePolicy()


def _image_module() -> Any:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Install stemma[vision] for image processing") from exc
    return Image


def _max_pixels(config: Any = None) -> int:
    """Resolve the pixel safety limit from config, falling back to the constant."""

    if config is not None:
        for source in (getattr(config, "vision", None), getattr(config, "raw", None)):
            if isinstance(source, Mapping):
                value = source.get("max_image_pixels")
                if value is not None:
                    return int(value)
    return MAX_IMAGE_PIXELS


def _overview_max_dim(config: Any = None, override: int | None = None) -> int | None:
    """Resolve the overview downscale cap; ``None`` keeps full native resolution."""

    if override is not None:
        value = int(override)
        if value <= 0:
            raise ImagingError(f"overview_max_dim must be a positive integer, got {override!r}")
        return value
    if config is not None:
        for source in (getattr(config, "vision", None), getattr(config, "raw", None)):
            if isinstance(source, Mapping):
                raw_value = source.get("overview_max_dim")
                if raw_value is not None:
                    value = int(raw_value)
                    if value <= 0:
                        raise ImagingError(f"overview_max_dim must be a positive integer, got {raw_value!r}")
                    return value
    return None


def _open_image(image_path: str | Path, *, max_pixels: int | None = None) -> Any:
    """Open and fully load an image, applying EXIF orientation and pixel caps.

    The pixel check runs after ``Image.open()`` but before ``image.load()``,
    so a decompression bomb is refused without decoding; PIL's own
    ``DecompressionBombError`` is converted to :class:`ImagingError`.  No
    global PIL state is mutated.  EXIF-rotated JPEGs are transposed so crop
    boxes address the displayed orientation.
    """

    Image = _image_module()
    from PIL import ImageOps

    limit = MAX_IMAGE_PIXELS if max_pixels is None else int(max_pixels)
    try:
        image = Image.open(image_path)
    except Image.DecompressionBombError as exc:
        raise ImagingError(f"Cannot read image {image_path}: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise ImagingError(f"Cannot read image {image_path}: {exc}") from exc
    try:
        pixels = image.width * image.height
        if pixels > limit:
            raise ImagingError(
                f"Image {image_path} has {pixels} pixels, above the {limit} pixel safety limit"
            )
        image.load()
    except ImagingError:
        image.close()
        raise
    except (OSError, ValueError) as exc:
        image.close()
        raise ImagingError(f"Cannot read image {image_path}: {exc}") from exc
    if image.getexif().get(_EXIF_ORIENTATION_TAG, 1) != 1:
        transposed = ImageOps.exif_transpose(image)
        image.close()
        return transposed
    return image


def resolve_upscale(
    width: int,
    height: int,
    requested: float | int | None = None,
    *,
    policy: UpscalePolicy = DEFAULT_UPSCALE_POLICY,
) -> float:
    """Resolve the one upscale factor used by all vision entry points."""

    return policy.factor(width, height, requested)


def _manuscript_irongall(image: Any) -> Any:
    """Flat-field an iron-gall manuscript scan (Beer-Lambert, per channel).

    Sequence: (1) RGB uint8 array at the exact ``(height, width)``, then BGR
    for OpenCV; (2) dark outer scanner borders connected to the image edges
    are masked via ``cv2.floodFill`` seeded at edge pixels with luminance
    < 45, keeping a copy of the original grayscale for verbatim restore;
    (3) the local background is estimated independently per channel, with
    masked border pixels replaced by the interior median (so dark borders
    never bleed into the estimate), then morphological closing + a large
    Gaussian blur whose odd kernel scales with the image size;
    (4) each channel is divided by its own background
    (``I'_c = clip(I_c / max(BG_c, 1.0), 0, 1.25)``), so yellowed paper
    becomes neutral white while rusty iron-gall ink keeps maximum absorption
    in the blue channel; (5) only then are the channels combined into a
    blue-weighted luminance; (6) gentle CLAHE; (7) masked border pixels are
    restored verbatim so no white halo appears at book bindings; (8) the
    result returns to PIL at the exact same width and height.

    ``cv2`` and ``numpy`` are imported lazily inside this helper only; when
    either is missing, :class:`ImagingError` points at the ``stemma[vision]``
    extra.  There is deliberately no Pillow fallback for this preset.
    """

    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ImagingError("Install stemma[vision] to use manuscript_irongall") from exc
    from PIL import Image

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    height, width = rgb.shape[:2]
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    # Dark outer borders connected to the image edges (scanner frame, binding
    # shadow); interior dark ink is never connected to an edge seed.
    luminance = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    dark = np.where(luminance < 45, 255, 0).astype(np.uint8)
    flood_mask = np.zeros((height + 2, width + 2), np.uint8)
    flags = cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE | (2 << 8)
    seeds = (
        [(x, 0) for x in range(width) if dark[0, x]]
        + [(x, height - 1) for x in range(width) if dark[height - 1, x]]
        + [(0, y) for y in range(height) if dark[y, 0]]
        + [(width - 1, y) for y in range(height) if dark[y, width - 1]]
    )
    for seed_x, seed_y in seeds:
        if flood_mask[seed_y + 1, seed_x + 1] == 0:
            cv2.floodFill(dark, flood_mask, (seed_x, seed_y), 0, loDiff=0, upDiff=0, flags=flags)
    border_mask = flood_mask[1:-1, 1:-1] == 2
    original_gray = np.asarray(image.convert("L"), dtype=np.uint8)

    kernel_size = max(21, min(201, (min(height, width) // 12) | 1))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
    backgrounds = []
    for channel_index in range(3):
        channel = bgr[:, :, channel_index]
        interior = channel[~border_mask]
        median = float(np.median(interior)) if interior.size else float(np.median(channel))
        filled = channel.copy()
        filled[border_mask] = median
        closed = cv2.morphologyEx(filled, cv2.MORPH_CLOSE, kernel)
        backgrounds.append(cv2.GaussianBlur(closed, (kernel_size, kernel_size), 0))

    ratios = []
    for channel_index in range(3):
        channel = bgr[:, :, channel_index].astype(np.float32)
        background = backgrounds[channel_index].astype(np.float32)
        ratios.append(np.clip(channel / np.maximum(background, 1.0), 0.0, 1.25))
    blue_ratio, green_ratio, red_ratio = ratios

    gray = np.clip(
        (0.15 * red_ratio + 0.35 * green_ratio + 0.50 * blue_ratio) * 255.0, 0, 255
    ).astype(np.uint8)
    gray = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8)).apply(gray)

    # Verbatim border restore: the scanner frame stays exactly as dark as the
    # original scan, so no white halo appears at book bindings.
    gray[border_mask] = original_gray[border_mask]
    return Image.fromarray(gray, mode="L")


def prepare_image(
    image: Any,
    *,
    preset: str = "paleo_auto",
    upscale: float | int | None = None,
    policy: UpscalePolicy = DEFAULT_UPSCALE_POLICY,
) -> tuple[Any, float]:
    """Apply a named preprocessing preset and the shared upscale policy.

    Presets: ``paleo_auto``, ``high_contrast``, ``raw_crop``, and
    ``manuscript_irongall`` (per-channel Beer-Lambert flat-fielding for
    iron-gall ink on yellowed paper; requires the ``stemma[vision]`` extra).
    """

    if preset not in {"paleo_auto", "high_contrast", "raw_crop", "manuscript_irongall"}:
        raise ImagingError(f"Unknown preprocessing preset: {preset}")
    Image = _image_module()
    from PIL import ImageEnhance, ImageFilter, ImageOps

    factor = resolve_upscale(image.width, image.height, upscale, policy=policy)
    result = image
    if preset == "manuscript_irongall":
        result = _manuscript_irongall(result)
    if preset in {"paleo_auto", "high_contrast"}:
        result = ImageOps.grayscale(result)
        if preset == "paleo_auto":
            # cutoff=0 preserves pale iron-gall ink on black-bordered scans;
            # a gentle unsharp mask replaces the harsh SHARPEN filter.
            result = ImageOps.autocontrast(result, cutoff=0)
            result = result.filter(ImageFilter.UnsharpMask(radius=1.0, percent=60, threshold=6))
        else:
            result = ImageOps.autocontrast(result, cutoff=1)
            result = ImageEnhance.Contrast(result).enhance(2.0)
    if factor != 1:
        width = max(1, round(result.width * factor))
        height = max(1, round(result.height * factor))
        result = result.resize((width, height), Image.Resampling.LANCZOS)
    # Keep a common RGB-capable mode for backend encoders.
    if result.mode not in {"RGB", "L"}:
        result = result.convert("RGB")
    return result, factor


def preprocess_image(
    image: Any,
    *,
    preset: str = "paleo_auto",
    upscale: float | int | None = None,
) -> Any:
    """Public preprocessing helper returning only the processed image."""

    return prepare_image(image, preset=preset, upscale=upscale)[0]


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _normalise_box(box: Any, width: int, height: int) -> tuple[int, int, int, int] | None:
    if box is None:
        return None
    if isinstance(box, dict):
        box = [
            box.get("left", box.get("x0")),
            box.get("top", box.get("y0")),
            box.get("right", box.get("x1")),
            box.get("bottom", box.get("y1")),
        ]
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ImagingError("box must contain left, top, right, bottom")
    try:
        left, top, right, bottom = (int(value) for value in box)
    except (TypeError, ValueError) as exc:
        raise ImagingError("box coordinates must be integers") from exc
    if left < 0 or top < 0 or right > width or bottom > height or left >= right or top >= bottom:
        raise ImagingError(f"box {(left, top, right, bottom)} is outside image {(width, height)}")
    return left, top, right, bottom


def _resolve_pad(value: int | float, dimension: int, *, name: str) -> int:
    """Resolve a safety padding: int pixels, or a fraction of the dimension."""

    if isinstance(value, bool):
        raise ImagingError(f"{name} must be an int or a float fraction")
    if isinstance(value, float):
        if not 0 < value < 1:
            raise ImagingError(f"{name} float must be a fraction between 0 and 1")
        return min(dimension, max(0, round(value * dimension)))
    if isinstance(value, int):
        return min(dimension, max(0, value))
    raise ImagingError(f"{name} must be an int or a float fraction")


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_overview_marked(
    source: Path,
    destination: Path,
    crop_box: tuple[int, int, int, int],
    source_width: int,
    source_height: int,
    *,
    max_dim: int | None = None,
) -> Path:
    """Write the source page with the crop rectangle drawn on it.

    The overview keeps the native full resolution unless ``max_dim`` caps the
    long edge.  The image is converted to RGB before drawing so the outline is
    genuinely bright red even on grayscale, bilevel, or CMYK scans.
    """

    from PIL import ImageDraw

    Image = _image_module()
    overview = _open_image(source)
    try:
        if max_dim is not None and max(overview.width, overview.height) > max_dim:
            overview.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        if overview.mode != "RGB":
            rgb = overview.convert("RGB")
            overview.close()
            overview = rgb
        scale_x = overview.width / source_width if source_width else 1.0
        scale_y = overview.height / source_height if source_height else 1.0
        left, top, right, bottom = crop_box
        stroke_width = max(3, round(max(overview.width, overview.height) / 400))
        draw = ImageDraw.Draw(overview)
        draw.rectangle(
            (left * scale_x, top * scale_y, right * scale_x, bottom * scale_y),
            outline=(220, 30, 30),
            width=stroke_width,
        )
        overview_path = destination.with_name(f"{destination.stem}_overview.png")
        buffer = io.BytesIO()
        overview.save(buffer, format="PNG")
        _atomic_bytes(overview_path, buffer.getvalue())
        return overview_path
    finally:
        overview.close()


def _check_output_symlinks(raw: Path, config: Any) -> None:
    """Reject symlinked output components before ``.resolve()`` hides them.

    The final component is always checked (dangling symlinks included).  When
    a config is present, existing parent components are walked up to the
    lexical crops root, so a symlinked directory inside the crop root cannot
    redirect the write; without a config only the final component is checked
    (the caller chose the path explicitly).
    """

    if raw.is_symlink():
        raise ImagingError(f"Refusing to write a crop through a symlink: {raw}")
    if config is None:
        return
    try:
        root = Path(config.crops_path).expanduser()
    except Exception:
        return
    current = raw.parent
    while current != current.parent:
        try:
            current.relative_to(root)
        except ValueError:
            break
        if current.is_symlink():
            raise ImagingError(f"Refusing to write a crop through a symlinked directory: {current}")
        if current == root:
            break
        current = current.parent


def _resolve_crop_destination(
    output_path: str | Path | None,
    clean_slug: str,
    *,
    config: Any,
    enforce_crop_root: bool,
    overwrite: bool,
) -> Path:
    """Resolve the crop destination with symlink, confinement, and no-clobber checks."""

    if output_path is None:
        root = Path(config.crops_path) if config is not None else Path("/tmp/stemma_crops")
        destination = root / clean_slug / f"{clean_slug}.png"
    else:
        raw = Path(output_path).expanduser()
        _check_output_symlinks(raw, config)
        destination = raw.resolve()
    if not destination.suffix:
        destination = destination.with_suffix(".png")
    if enforce_crop_root:
        if config is None:
            raise ImagingError("enforce_crop_root requires a config")
        from .config import RepoGuard

        destination = RepoGuard(config).assert_crop_write(destination)
    if not overwrite and os.path.lexists(destination):
        raise FileExistsError(f"Refusing to overwrite an existing crop: {destination}")
    return destination


def enhance_crop(
    image_path: str | Path,
    box: Any = None,
    output_path: str | Path | None = None,
    *,
    slug: str | None = None,
    preset: str = "paleo_auto",
    upscale: float | int | None = None,
    is_act_crop: bool = True,
    config: Any = None,
    pad_right: int | float = 60,
    pad_bottom: int | float = 60,
    pad_left: int | float = 0,
    pad_top: int | float = 0,
    overview_marked: bool = True,
    save_raw_crop: bool = True,
    overview_max_dim: int | None = None,
    source_locator: Any = None,
    truncated_by_crop: bool = False,
    truncated_by_binding: bool = False,
    enforce_crop_root: bool = False,
    overwrite: bool = False,
    max_pixels: int | None = None,
) -> dict[str, Any]:
    """Create an enhanced crop and its SHA-256 ``.meta.json`` sidecar.

    ``pad_right``/``pad_bottom`` extend the requested box towards the source
    edges (int pixels, or a float fraction of the source dimension), clamped
    to the source dimensions, so edge content is not silently truncated.
    ``pad_left``/``pad_top`` extend the box towards the top-left corner with
    the same rules; they default to 0 so existing callers are unaffected.
    ``overview_marked`` writes the full source page with the effective crop
    rectangle drawn on it, next to the crop as ``<crop_stem>_overview.png``;
    it stays at native resolution unless ``overview_max_dim`` (or the
    ``vision.overview_max_dim`` / top-level ``overview_max_dim`` config key)
    caps the long edge.  Unless ``save_raw_crop`` is false and the crop is
    not the full page, the untouched native-resolution crop is also saved
    losslessly as ``<crop_stem>_raw.png``.

    Unless ``overwrite`` is true, an existing destination (or dangling
    symlink) is refused with :class:`FileExistsError`.  With
    ``enforce_crop_root`` (used by the MCP server), the destination must pass
    ``RepoGuard.assert_crop_write`` and symlinked output components are
    rejected before resolution.  ``max_pixels`` overrides the
    ``MAX_IMAGE_PIXELS`` decompression-bomb guard.
    """

    source = Path(image_path).expanduser().resolve()
    image = _open_image(source, max_pixels=max_pixels if max_pixels is not None else _max_pixels(config))
    source_width, source_height = image.width, image.height
    normalised_box = _normalise_box(box, source_width, source_height)
    resolved_pad_right = _resolve_pad(pad_right, source_width, name="pad_right")
    resolved_pad_bottom = _resolve_pad(pad_bottom, source_height, name="pad_bottom")
    resolved_pad_left = _resolve_pad(pad_left, source_width, name="pad_left")
    resolved_pad_top = _resolve_pad(pad_top, source_height, name="pad_top")
    if normalised_box is not None:
        left, top, right, bottom = normalised_box
        effective_box = (
            max(0, left - resolved_pad_left),
            max(0, top - resolved_pad_top),
            min(right + resolved_pad_right, source_width),
            min(bottom + resolved_pad_bottom, source_height),
        )
    else:
        effective_box = (0, 0, source_width, source_height)
    full_page = effective_box == (0, 0, source_width, source_height)
    raw_crop_image: Any = None
    if normalised_box is not None:
        image = image.crop(effective_box)
        if save_raw_crop and not full_page:
            # Capture the untouched native-resolution crop before processing.
            raw_crop_image = image
    processed, factor = prepare_image(image, preset=preset, upscale=upscale)
    clean_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", slug or source.stem).strip(".-")
    if not clean_slug:
        raise ImagingError("A safe crop slug is required")
    destination = _resolve_crop_destination(
        output_path,
        clean_slug,
        config=config,
        enforce_crop_root=enforce_crop_root,
        overwrite=overwrite,
    )
    raw_crop_path: Path | None = None
    raw_crop_sha256: str | None = None
    if raw_crop_image is not None:
        raw_crop_path = destination.with_name(f"{destination.stem}_raw.png")
        if not overwrite and os.path.lexists(raw_crop_path):
            raise FileExistsError(f"Refusing to overwrite an existing raw crop: {raw_crop_path}")
    save_kwargs: dict[str, Any] = {}
    if destination.suffix.lower() in {".jpg", ".jpeg"}:
        if processed.mode not in {"RGB", "L"}:
            processed = processed.convert("RGB")
        save_kwargs["quality"] = 95
    elif destination.suffix.lower() == ".png":
        save_kwargs["format"] = "PNG"
    # Encode once so the sidecar hashes the exact bytes on disk.
    buffer = io.BytesIO()
    processed.save(buffer, **save_kwargs)
    data = buffer.getvalue()
    _atomic_bytes(destination, data)
    if raw_crop_image is not None and raw_crop_path is not None:
        try:
            raw_buffer = io.BytesIO()
            raw_crop_image.save(raw_buffer, format="PNG")
            raw_bytes = raw_buffer.getvalue()
            _atomic_bytes(raw_crop_path, raw_bytes)
            raw_crop_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        finally:
            raw_crop_image.close()
    overview_path: Path | None = None
    if overview_marked:
        overview_path = _write_overview_marked(
            source,
            destination,
            effective_box,
            source_width,
            source_height,
            max_dim=_overview_max_dim(config, overview_max_dim),
        )
    sidecar = destination.with_name(destination.name + ".meta.json")
    ex1, ey1, ex2, ey2 = effective_box
    metadata = {
        "crop_sha256": hashlib.sha256(data).hexdigest(),
        "source_path": str(source),
        "source_sha256": _sha256_path(source),
        "source_size": {"width": source_width, "height": source_height},
        "source_locator": dict(source_locator) if isinstance(source_locator, Mapping) else None,
        "box": list(normalised_box) if normalised_box is not None else None,
        "crop_rect": {"x": ex1, "y": ey1, "w": ex2 - ex1, "h": ey2 - ey1},
        "pad_right": resolved_pad_right,
        "pad_bottom": resolved_pad_bottom,
        "pad_left": resolved_pad_left,
        "pad_top": resolved_pad_top,
        "overview_marked": str(overview_path) if overview_path is not None else None,
        "raw_crop_path": str(raw_crop_path) if raw_crop_path is not None else None,
        "raw_crop_sha256": raw_crop_sha256,
        "truncated_by_crop": bool(truncated_by_crop),
        "truncated_by_binding": bool(truncated_by_binding),
        "living_neighbors_checked": False,
        "preset": preset,
        "upscale": factor,
        "is_act_crop": bool(is_act_crop) and not full_page,
        "created_at": now_iso(),
    }
    atomic_write_json(sidecar, metadata)
    return {**metadata, "output_path": str(destination), "sidecar_path": str(sidecar)}


def crop_sidecar_path(crop_path: str | Path) -> Path:
    path = Path(crop_path)
    return path if path.name.endswith(".meta.json") else path.with_name(path.name + ".meta.json")


def crop_sidecar_status(crop_path: str | Path) -> dict[str, Any]:
    """Return detailed sidecar verification status without raising."""

    crop = Path(crop_path)
    sidecar = crop_sidecar_path(crop)
    try:
        import json

        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        actual = hashlib.sha256(crop.read_bytes()).hexdigest()
        expected = metadata.get("crop_sha256")
        # When the sidecar records a source hash, the source file on disk must
        # still match it; a missing/unreadable/tampered source fails cleanly.
        source_matches = False
        source_expected = metadata.get("source_sha256")
        if source_expected:
            source_path = metadata.get("source_path")
            if source_path:
                try:
                    source_matches = _sha256_path(Path(source_path)) == str(source_expected).lower()
                except OSError:
                    source_matches = False
        checks = {
            "sidecar_present": True,
            "sha256_matches": bool(expected) and actual == expected,
            "is_act_crop": metadata.get("is_act_crop") is True,
            "source_sha256_matches": source_matches,
        }
        return {"valid": all(checks.values()), "checks": checks, "metadata": metadata, "actual_sha256": actual}
    except (OSError, ValueError, TypeError) as exc:
        return {"valid": False, "checks": {"sidecar_present": sidecar.exists()}, "error": str(exc)}


def verify_crop_sidecar(crop_path: str | Path, *, raise_on_error: bool = False) -> bool:
    """Confirm exact crop bytes and the ``is_act_crop: true`` assertion."""

    status = crop_sidecar_status(crop_path)
    valid = bool(status["valid"])
    if not valid and raise_on_error:
        raise CropVerificationError(f"Crop sidecar verification failed: {status}")
    return valid


def _line_statistics(image: Any) -> tuple[list[float], list[float], list[float], list[float], float]:
    """Return column/row means and standard deviations plus global deviation."""

    width, height = image.size
    gray = image.convert("L")
    pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
    global_mean = sum(pixels) / len(pixels)
    global_variance = sum((value - global_mean) ** 2 for value in pixels) / len(pixels)
    column_means: list[float] = []
    column_stds: list[float] = []
    for x in range(width):
        values = [pixels[y * width + x] for y in range(height)]
        mean = sum(values) / height
        column_means.append(mean)
        column_stds.append(math.sqrt(sum((value - mean) ** 2 for value in values) / height))
    row_means: list[float] = []
    row_stds: list[float] = []
    for y in range(height):
        values = pixels[y * width : (y + 1) * width]
        mean = sum(values) / width
        row_means.append(mean)
        row_stds.append(math.sqrt(sum((value - mean) ** 2 for value in values) / width))
    return column_means, column_stds, row_means, row_stds, math.sqrt(global_variance)


def _gutter_runs(means: list[float], stds: list[float], global_std: float) -> list[tuple[int, int]]:
    """Find narrow, internal, high-contrast uniform runs in one projection."""

    length = len(means)
    if length < 9:
        return []
    uniform_limit = max(2.0, global_std * 0.06)
    uniform = [std <= uniform_limit for std in stds]
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, flag in enumerate([*uniform, False]):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            end = index - 1
            width = end - start + 1
            # Panel interiors are broad; gutters are narrow lines.  Edge
            # margins are not evidence of a multi-panel grid.
            if (
                width <= max(2, int(length * 0.12))
                and start >= max(1, int(length * 0.03))
                and end < length - max(1, int(length * 0.03))
            ):
                before = means[max(0, start - 1)]
                after = means[min(length - 1, end + 1)]
                mean = sum(means[start : end + 1]) / width
                contrast = max(abs(mean - before), abs(mean - after))
                if contrast >= max(12.0, global_std * 0.15):
                    runs.append((start, end))
            start = None
    return runs


def detect_contact_sheet_details(image_path: str | Path) -> dict[str, Any]:
    """Explain filename and orthogonal-gutter contact-sheet detection."""

    path = Path(image_path)
    name = path.name.lower()
    if any(fnmatch.fnmatch(name, pattern) for pattern in ("grid_*", "planche*", "contact*")):
        return {"is_contact_sheet": True, "reason": "filename", "vertical_gutters": [], "horizontal_gutters": []}
    try:
        image = _open_image(path)
    except (ImagingError, RuntimeError) as exc:
        return {
            "is_contact_sheet": False,
            "reason": f"unreadable: {exc}",
            "vertical_gutters": [],
            "horizontal_gutters": [],
        }
    # Nearest-neighbor sampling preserves one-pixel gutter lines while the
    # bounded projection keeps the check deterministic and inexpensive.
    image.thumbnail((512, 512), resample=_image_module().Resampling.NEAREST)
    column_means, column_stds, row_means, row_stds, global_std = _line_statistics(image)
    image.close()
    vertical = _gutter_runs(column_means, column_stds, global_std)
    horizontal = _gutter_runs(row_means, row_stds, global_std)
    is_grid = bool(vertical and horizontal)
    return {
        "is_contact_sheet": is_grid,
        "reason": "orthogonal_gutters" if is_grid else "not_a_grid",
        "vertical_gutters": vertical,
        "horizontal_gutters": horizontal,
        # Aspect ratio is intentionally not an input to the decision.
        "aspect_ratio_used": False,
    }


def detect_contact_sheet(image_path: str | Path) -> bool:
    """Reject explicit contact sheets or actual >=2x2 gutter grids only.

    Wide double-page book spreads have no horizontal orthogonal gutter and are
    therefore not rejected merely because they are wide.
    """

    return bool(detect_contact_sheet_details(image_path)["is_contact_sheet"])


# Short alias used by connector code.
is_contact_sheet = detect_contact_sheet

__all__ = [
    "DEFAULT_UPSCALE_POLICY",
    "CropVerificationError",
    "ImagingError",
    "UpscalePolicy",
    "crop_sidecar_path",
    "crop_sidecar_status",
    "detect_contact_sheet",
    "detect_contact_sheet_details",
    "enhance_crop",
    "is_contact_sheet",
    "prepare_image",
    "preprocess_image",
    "resolve_upscale",
    "verify_crop_sidecar",
]
