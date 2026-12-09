"""100% lossless image compression pipeline for Hermes generated & outbound images.

Compresses uncompressed or lightly compressed raster images (PNG, BMP, TIFF) into
bit-exact lossless WebP (default, typically 40-65% smaller than PNG with zero pixel
loss) or lossless maximum-compression PNG, replacing the original only when the
compressed output is strictly smaller.

Never performs lossy re-encoding: JPEG, GIF, SVG, and already-small files are left
untouched.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Formats that can be losslessly compressed without losing a single pixel.
_LOSSLESS_SOURCE_EXTS = frozenset({".png", ".bmp", ".tif", ".tiff"})

# Defaults — skip tiny icons where header overhead outweighs savings.
DEFAULT_MIN_BYTES = 32 * 1024
DEFAULT_MIN_WEBP_SAVINGS_RATIO = 0.12  # switch .png -> .webp only when >=12% smaller


@dataclass(frozen=True)
class LosslessResult:
    path: Path
    original_bytes: int
    final_bytes: int
    changed: bool
    format: str

    @property
    def saved_bytes(self) -> int:
        return max(0, self.original_bytes - self.final_bytes)

    @property
    def saved_pct(self) -> float:
        if self.original_bytes <= 0:
            return 0.0
        return (self.saved_bytes / self.original_bytes) * 100.0


def _read_lossless_config() -> tuple[bool, bool]:
    """Return ``(enabled, prefer_webp)`` from ``image_gen`` config; defaults to ``(True, True)``."""
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        ig = cfg.get("image_gen") if isinstance(cfg, dict) else None
        if not isinstance(ig, dict):
            return True, True
        enabled = ig.get("lossless_compress", True)
        prefer_webp = ig.get("lossless_webp", True)
        fmt = str(ig.get("lossless_format") or "").strip().lower()
        if fmt == "png":
            prefer_webp = False
        elif fmt == "webp":
            prefer_webp = True
        return bool(enabled), bool(prefer_webp)
    except Exception:
        return True, True


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".lossless_", suffix=target.suffix, dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _encode_lossless_webp(img: Any, *, quality: int = 40, method: int = 2) -> bytes | None:
    import io

    # Pillow WebP lossless supports RGB and RGBA cleanly; convert P/LA/L/1 without loss.
    work = img
    if work.mode in ("P", "LA", "PA"):
        work = work.convert("RGBA")
    elif work.mode not in ("RGB", "RGBA"):
        work = work.convert("RGBA" if "A" in work.getbands() else "RGB")

    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {
        "format": "WEBP",
        "lossless": True,
        "quality": quality,
        "method": method,
    }
    icc = img.info.get("icc_profile")
    if icc:
        save_kwargs["icc_profile"] = icc
    exif = img.info.get("exif")
    if exif:
        save_kwargs["exif"] = exif
    work.save(buf, **save_kwargs)
    return buf.getvalue()


def _encode_lossless_png(img: Any) -> bytes | None:
    import io

    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {
        "format": "PNG",
        "optimize": True,
        "compress_level": 9,
    }
    icc = img.info.get("icc_profile")
    if icc:
        save_kwargs["icc_profile"] = icc
    img.save(buf, **save_kwargs)
    return buf.getvalue()


def compress_image_lossless(
    path: str | Path,
    *,
    prefer_webp: bool = True,
    replace_extension: bool = True,
    min_bytes: int = DEFAULT_MIN_BYTES,
    min_webp_savings_ratio: float = DEFAULT_MIN_WEBP_SAVINGS_RATIO,
    remove_original_on_ext_change: bool = True,
) -> LosslessResult:
    """Losslessly compress *path* in place (or to a sibling ``.webp``) if strictly smaller.

    Never raises on unsupported/corrupt files or missing Pillow — returns the original path
    unchanged on any failure so image delivery is never broken.
    """
    src = Path(path)
    try:
        if not src.is_file():
            return LosslessResult(src, 0, 0, False, "")
        orig_size = src.stat().st_size
    except OSError:
        return LosslessResult(src, 0, 0, False, "")

    ext = src.suffix.lower()
    if orig_size < min_bytes or ext not in _LOSSLESS_SOURCE_EXTS:
        return LosslessResult(src, orig_size, orig_size, False, ext.lstrip("."))

    try:
        from PIL import Image
    except ImportError:
        return LosslessResult(src, orig_size, orig_size, False, ext.lstrip("."))

    try:
        with Image.open(src) as img:
            # Never flatten animated PNG/TIFF frames.
            if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                return LosslessResult(src, orig_size, orig_size, False, ext.lstrip("."))
            img.load()

            # 1. Try lossless WebP first when allowed (typically 40-65% smaller than PNG).
            if prefer_webp and replace_extension:
                try:
                    webp_bytes = _encode_lossless_webp(img)
                    if webp_bytes and len(webp_bytes) < int(orig_size * (1.0 - min_webp_savings_ratio)):
                        dst = src.with_suffix(".webp")
                        _atomic_write_bytes(dst, webp_bytes)
                        if remove_original_on_ext_change and dst != src:
                            try:
                                src.unlink()
                            except OSError:
                                pass
                        logger.info(
                            "Lossless WebP compressed %s: %d -> %d bytes (%.1f%% smaller)",
                            src.name, orig_size, len(webp_bytes),
                            (1.0 - len(webp_bytes) / orig_size) * 100.0,
                        )
                        return LosslessResult(dst, orig_size, len(webp_bytes), True, "webp")
                except Exception as exc:
                    logger.debug("Lossless WebP skipped for %s: %s", src.name, exc)

            # 2. Fall back to lossless max-compression PNG (in-place for .png, or sibling .png for .bmp/.tiff).
            try:
                png_bytes = _encode_lossless_png(img)
                if png_bytes and len(png_bytes) < orig_size:
                    dst = src if ext == ".png" else (src.with_suffix(".png") if replace_extension else src)
                    if dst.suffix.lower() == ".png":
                        _atomic_write_bytes(dst, png_bytes)
                        if remove_original_on_ext_change and dst != src:
                            try:
                                src.unlink()
                            except OSError:
                                pass
                        logger.info(
                            "Lossless PNG optimized %s: %d -> %d bytes (%.1f%% smaller)",
                            src.name, orig_size, len(png_bytes),
                            (1.0 - len(png_bytes) / orig_size) * 100.0,
                        )
                        return LosslessResult(dst, orig_size, len(png_bytes), True, "png")
            except Exception as exc:
                logger.debug("Lossless PNG skipped for %s: %s", src.name, exc)
    except Exception as exc:
        logger.debug("Lossless image compression skipped for %s: %s", src, exc)

    return LosslessResult(src, orig_size, orig_size, False, ext.lstrip("."))


def maybe_compress_generated_image(path: str | Path) -> LosslessResult:
    """Apply configured lossless compression to a newly generated Hermes image."""
    enabled, prefer_webp = _read_lossless_config()
    src = Path(path)
    if not enabled:
        size = src.stat().st_size if src.is_file() else 0
        return LosslessResult(src, size, size, False, src.suffix.lstrip(".").lower())
    return compress_image_lossless(src, prefer_webp=prefer_webp)
