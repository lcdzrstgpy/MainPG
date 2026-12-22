"""Local disk cache for generated product backgrounds."""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageOps

_SIDE = 1200
_CACHED_SIZES = {(_SIDE, _SIDE), (1600, 1600)}
_FINGERPRINT = re.compile(r"[0-9a-fA-F]{64}")
_UNSAFE_SEGMENT = re.compile(r"[^a-zA-Z0-9_-]")
_IMAGE_ERRORS = (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError)


def _workspace_segment(workspace_id: str) -> str:
    label = _UNSAFE_SEGMENT.sub("_", workspace_id[:32]).lower().strip("_-") or "workspace"
    # Hash the original value to keep cleaned names distinct on case-insensitive disks.
    return f"ws-{label}-{hashlib.sha256(workspace_id.encode('utf-8')).hexdigest()}"


def _normalize_jpeg(content: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(content)) as source:
            source.load()
            image = ImageOps.exif_transpose(source)
            if "A" in image.getbands() or "transparency" in image.info:
                if image.mode in {"L", "LA"}:
                    gray, alpha = image.convert("LA").split()
                    image = Image.composite(gray, Image.new("L", image.size, 255), alpha)
                else:
                    rgba = image.convert("RGBA")
                    image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), rgba).convert("RGB")
            elif image.mode not in {"RGB", "L", "CMYK"}:
                image = image.convert("RGB")
            image = ImageOps.fit(image, (_SIDE, _SIDE), method=Image.Resampling.LANCZOS)
            profile = source.info.get("icc_profile")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=95, subsampling=0, icc_profile=profile)
            return output.getvalue()
    except _IMAGE_ERRORS as exc:
        raise ValueError("content must be a decodable image") from exc


def _atomic_replace(source: Path, target: Path) -> None:
    deadline = time.monotonic() + 0.5
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            # Windows readers may briefly prevent replacement while holding the file open.
            if getattr(exc, "winerror", None) not in {5, 32} or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


class ProductVisualAssetStore:
    """Store backgrounds by workspace, draft and caller-supplied SHA-256 fingerprint."""

    def __init__(self, output_root: str | os.PathLike[str]):
        self._root = Path(output_root).resolve() / "product-visual-assets"

    def _path(self, draft_id: str, fingerprint: str, workspace_id: str) -> Path:
        if not isinstance(fingerprint, str) or _FINGERPRINT.fullmatch(fingerprint) is None:
            raise ValueError("fingerprint must be a SHA-256 hex string")
        draft_segment = hashlib.sha256(draft_id.encode("utf-8")).hexdigest()
        path = self._root / _workspace_segment(workspace_id) / draft_segment / f"{fingerprint.lower()}.jpg"
        # Reject redirects even within the root, since they could cross workspace boundaries.
        try:
            resolved = path.resolve()
        except RuntimeError as exc:
            raise ValueError("unsafe product visual asset path") from exc
        if resolved != path:
            raise ValueError("unsafe product visual asset path")
        return path

    def get(self, draft_id: str, fingerprint: str, workspace_id: str) -> bytes | None:
        path = self._path(draft_id, fingerprint, workspace_id)
        try:
            content = path.read_bytes()
            with Image.open(io.BytesIO(content), formats=("JPEG",)) as image:
                if image.size not in _CACHED_SIZES:
                    return None
                image.load()
        except _IMAGE_ERRORS:
            # Do not unlink on a miss: a concurrent writer may already have replaced it.
            # A subsequent save replaces the bad entry atomically.
            return None
        return content

    def save(self, draft_id: str, fingerprint: str, content: bytes, workspace_id: str) -> bytes:
        path = self._path(draft_id, fingerprint, workspace_id)
        normalized = _normalize_jpeg(content)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = self._path(draft_id, fingerprint, workspace_id)
        handle = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
        temporary = Path(handle.name)
        try:
            with handle:
                handle.write(normalized)
            _atomic_replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return normalized
