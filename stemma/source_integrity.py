"""Source locators, magic-byte validation, and no-clobber file writes."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .state_io import atomic_write_json, now_iso


@dataclass(frozen=True)
class SourceLocator:
    """Portable coordinates for a source image or record."""

    portal: str | None = None
    record: str | None = None
    collection: str | None = None
    bookpart: str | None = None
    idx_0: int | None = None
    idx_1: int | None = None
    canvas_id: str | None = None
    ark: str | None = None
    final_url: str | None = None
    independence_group: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> SourceLocator:
        known = {field: value.get(field) for field in cls.__dataclass_fields__}
        return cls(**known)


def audit_independence_groups(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Audit records that are claimed as independent evidence.

    Counts distinct non-empty ``independence_group`` values and warns when two
    or more claimed-independent records share the same ``independence_group``
    or the same ``sha256``: shared identifiers mean the records are not
    actually independent of each other.
    """

    materialized = [dict(record) for record in records]
    groups: dict[str, list[int]] = {}
    hashes: dict[str, list[int]] = {}
    for index, record in enumerate(materialized):
        group = record.get("independence_group")
        if isinstance(group, str) and group.strip():
            groups.setdefault(group.strip(), []).append(index)
        digest = str(record.get("sha256", "")).strip().lower()
        if digest:
            hashes.setdefault(digest, []).append(index)
    warnings: list[dict[str, Any]] = []
    for group, indexes in sorted(groups.items()):
        if len(indexes) > 1:
            warnings.append(
                {
                    "code": "shared_independence_group",
                    "message": f"{len(indexes)} records claimed as independent share independence_group {group!r}",
                    "independence_group": group,
                    "records": indexes,
                }
            )
    for digest, indexes in sorted(hashes.items()):
        if len(indexes) > 1:
            warnings.append(
                {
                    "code": "shared_sha256",
                    "message": f"{len(indexes)} records claimed as independent share SHA-256 {digest}",
                    "sha256": digest,
                    "records": indexes,
                }
            )
    return {
        "record_count": len(materialized),
        "distinct_independence_groups": len(groups),
        "independence_groups": sorted(groups),
        "warnings": warnings,
        "independent": not warnings,
    }


def detect_mime_magic(data: bytes) -> str:
    """Detect common source formats from bytes, not from a filename."""

    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        return "application/zip"
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or b"<svg" in head:
        return "image/svg+xml"
    return "application/octet-stream"


def _read_regular_file_bounded(path: Path, max_bytes: int) -> bytes:
    """Read a regular file safely: no symlinks, no FIFOs/devices, bounded size.

    Opens with ``O_NOFOLLOW`` (final-component symlinks fail) and
    ``O_NONBLOCK`` (FIFOs never block), verifies ``S_ISREG`` via ``fstat``,
    refuses files larger than ``max_bytes``, reads at most ``max_bytes + 1``
    bytes, and re-verifies the file identity ``(st_dev, st_ino)`` afterwards.
    """

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Not a regular file: {path}")
        if st.st_size > max_bytes:
            raise OSError(f"File exceeds the {max_bytes} byte limit: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise OSError(f"File exceeds the {max_bytes} byte limit: {path}")
            chunks.append(chunk)
        after = os.fstat(fd)
        if (after.st_dev, after.st_ino) != (st.st_dev, st.st_ino):
            raise OSError(f"File changed identity while reading: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _png_has_iend(data: bytes) -> bool:
    """True when the PNG chunk walk reaches a well-formed IEND chunk."""

    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset : offset + 4], "big")
        chunk_type = data[offset + 4 : offset + 8]
        end = offset + 12 + length
        if end > len(data):
            return False
        if chunk_type == b"IEND":
            return True
        offset = end
    return False


def _jpeg_has_eoi_after_sos(data: bytes) -> bool:
    """True when a JPEG has a Start-Of-Scan followed by an End-Of-Image.

    Header segments are skipped by marker length, so an EXIF thumbnail's
    ``FF D9`` inside APP1 never masks a truncated main scan.  After the SOS
    marker, an EOI (``FF D9``) must appear, with only padding bytes after it.
    """

    if not data.startswith(b"\xff\xd8"):
        return False
    offset = 2
    size = len(data)
    while offset < size:
        if data[offset] != 0xFF:
            return False
        while offset < size and data[offset] == 0xFF:
            offset += 1
        if offset >= size:
            return False
        marker = data[offset]
        offset += 1
        if marker == 0x00:
            continue
        if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9:
            return False
        if marker == 0xDA:
            scan = data[offset:]
            index = scan.rfind(b"\xff\xd9")
            if index < 0:
                return False
            trailing = scan[index + 2 :]
            return not trailing.strip(b"\x00\xff \t\r\n")
        if offset + 2 > size:
            return False
        length = int.from_bytes(data[offset : offset + 2], "big")
        if length < 2 or offset + length > size:
            return False
        offset += length
    return False


def sha256_file(path: str | Path) -> str:
    """Hash a file in bounded chunks."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dhash(image: Any) -> str:
    from PIL import Image

    gray = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
    bits: list[str] = []
    for row in range(8):
        values = pixels[row * 9 : (row + 1) * 9]
        bits.extend("1" if values[column] > values[column + 1] else "0" for column in range(8))
    value = int("".join(bits), 2)
    return f"{value:016x}"


def validate_image_file(
    path: str | Path,
    *,
    blur: bool = False,
    blur_threshold: float | None = None,
    check_blur: bool | None = None,
    max_bytes: int = 100 * 1024 * 1024,
) -> dict[str, Any]:
    """Validate magic bytes, Pillow structure, dimensions, and optional signals.

    The returned dictionary is intentionally non-throwing for bad input so a
    connector can record a useful rejection.  Missing optional dependencies are
    reported as errors rather than causing an import-time failure.  The file is
    read through :func:`_read_regular_file_bounded` (no symlinks/FIFOs, capped
    at ``max_bytes``), and PNG/JPEG payloads are checked for truncation
    (missing IEND, or no EOI after the scan).
    """

    source = Path(path)
    result: dict[str, Any] = {
        "path": str(source),
        "valid": False,
        "ok": False,
        "mime": "application/octet-stream",
        "width": None,
        "height": None,
        "blur_score": None,
        "dhash": None,
        "phash": None,
        "sha256": None,
        "errors": [],
        "warnings": [],
    }
    try:
        data = _read_regular_file_bounded(source, max_bytes)
    except OSError as exc:
        result["errors"].append({"code": "read_error", "message": str(exc)})
        return result
    result["sha256"] = hashlib.sha256(data).hexdigest()
    mime = detect_mime_magic(data)
    result["mime"] = mime
    if not mime.startswith("image/") or mime == "image/svg+xml":
        result["errors"].append({"code": "magic_mime", "message": f"Unsupported image magic/MIME: {mime}"})
        return result
    if mime == "image/png" and not _png_has_iend(data):
        result["errors"].append(
            {"code": "truncated_image", "message": "PNG is missing its IEND chunk (truncated download)"}
        )
        return result
    if mime == "image/jpeg" and not _jpeg_has_eoi_after_sos(data):
        result["errors"].append(
            {"code": "truncated_image", "message": "JPEG has no EOI marker after the scan (truncated download)"}
        )
        return result
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:
        result["errors"].append({"code": "pillow_missing", "message": f"Install stemma[vision]: {exc}"})
        return result
    try:
        with Image.open(source) as image:
            image.verify()
        with Image.open(source) as image:
            image.load()
            result["width"], result["height"] = image.size
            if not result["width"] or not result["height"]:
                result["errors"].append({"code": "empty_dimensions", "message": "Image has zero dimensions"})
            result["dhash"] = _dhash(image)
            should_blur = blur if check_blur is None else check_blur
            if should_blur or blur_threshold is not None:
                try:
                    import cv2
                    import numpy as np

                    array = np.asarray(image.convert("L"))
                    result["blur_score"] = float(cv2.Laplacian(array, cv2.CV_64F).var())
                except ImportError:
                    result["warnings"].append(
                        {"code": "blur_unavailable", "message": "Install stemma[vision] for Laplacian blur scoring"}
                    )
                if blur_threshold is not None and result["blur_score"] is not None:
                    if result["blur_score"] < blur_threshold:
                        result["errors"].append(
                            {
                                "code": "blurry_image",
                                "message": f"Blur score {result['blur_score']:.2f} is below {blur_threshold}",
                            }
                        )
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        result["errors"].append({"code": "pillow_verify", "message": str(exc)})
    result["valid"] = not result["errors"]
    result["ok"] = result["valid"]
    result["phash"] = result["dhash"]
    return result


def _error_sidecar_path(destination: Path, error_sidecar: str | Path | None) -> Path:
    return Path(error_sidecar) if error_sidecar else destination.with_name(destination.name + ".error.json")


def write_bytes_noclobber(
    dest: str | Path,
    data: bytes,
    *,
    allowed_root: str | Path,
    error_sidecar: str | Path | None = None,
    validator: Any = None,
) -> Path:
    """Write bytes through ``.part`` and never overwrite an existing file.

    Any failure removes the partial file, writes an ``.error.json`` sidecar,
    and re-raises the original exception.  ``allowed_root`` is resolved before
    the destination check to prevent ``..`` and symlink escapes.
    """

    root = Path(allowed_root).expanduser().resolve()
    raw_destination = Path(dest).expanduser()
    # Reject symlinked destination components BEFORE .resolve() can hide
    # them (a dangling symlink inside the root must not redirect the write).
    if raw_destination.is_symlink():
        raise PermissionError(f"Refusing to write through a symlink: {raw_destination}")
    walk = raw_destination if raw_destination.is_absolute() else root / raw_destination
    while walk != walk.parent:
        try:
            walk.relative_to(root)
        except ValueError:
            break
        if walk.is_symlink():
            raise PermissionError(f"Refusing to write through a symlinked directory: {walk}")
        if walk == root:
            break
        walk = walk.parent
    destination = (root / raw_destination).resolve() if not raw_destination.is_absolute() else raw_destination.resolve()
    sidecar = _error_sidecar_path(destination, error_sidecar)
    if not sidecar.is_absolute():
        sidecar = destination.parent / sidecar
    sidecar = sidecar.resolve()
    if not sidecar.is_relative_to(root):
        sidecar = root / ".errors" / (destination.name + ".error.json")
    placeholder_created = False
    partial: Path | None = None
    try:
        if not destination.is_relative_to(root):
            raise PermissionError(f"Destination escapes allowed root: {destination}")
        if destination.exists():
            raise FileExistsError(f"Refusing to overwrite existing file: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial_fd, partial_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".part",
            dir=destination.parent,
        )
        partial = Path(partial_name)
        with os.fdopen(partial_fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if partial.read_bytes() != data:
            raise IOError("Partial file verification failed")
        if validator is not None:
            validation = validator(partial)
            if isinstance(validation, dict) and not validation.get("valid", True):
                raise ValueError(f"Content validation failed: {validation.get('errors')}")
        if destination.exists():
            raise FileExistsError(f"Refusing to overwrite existing file: {destination}")
        # Reserve the name atomically before os.replace.  Competing writers
        # using this function then fail at O_EXCL instead of overwriting one
        # another, while the final replacement remains atomic.
        placeholder_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        placeholder_created = True
        os.close(placeholder_fd)
        os.replace(partial, destination)
        placeholder_created = False
        try:
            directory_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
        return destination
    except Exception as exc:
        if placeholder_created:
            try:
                if destination.exists() and destination.stat().st_size == 0:
                    destination.unlink()
            except OSError:
                pass
        if partial is not None:
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass
        try:
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(
                sidecar,
                {
                    "error": exc.__class__.__name__,
                    "code": "write_failed",
                    "message": str(exc),
                    "destination": str(destination),
                    "created_at": now_iso(),
                },
            )
        except OSError:
            # Preserve the original, more useful exception if sidecar writing
            # itself is impossible.
            pass
        raise


__all__ = [
    "SourceLocator",
    "audit_independence_groups",
    "detect_mime_magic",
    "sha256_file",
    "validate_image_file",
    "write_bytes_noclobber",
]
