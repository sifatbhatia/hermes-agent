"""Tests for 100% lossless image compression pipeline."""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

from tools.image_generation_tool import _postprocess_image_generate_result
from tools.image_lossless import compress_image_lossless


def _make_realistic_rgba_image(width: int = 512, height: int = 512) -> Image.Image:
    """Create a richly textured RGBA image (smooth gradient + deterministic texture) to test lossless compression."""
    import random

    rng = random.Random(42)
    img = Image.new("RGBA", (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            jitter = rng.randint(-12, 12)
            r = max(0, min(255, (x * 255) // width + jitter))
            g = max(0, min(255, (y * 255) // height - jitter))
            b = max(0, min(255, ((x + y) * 127) // (width + height) + (jitter // 2)))
            a = 255 if (x + y) % 7 else 220
            px[x, y] = (r, g, b, a)
    return img


def test_lossless_webp_zero_pixel_loss_and_smaller(tmp_path: Path) -> None:
    src = tmp_path / "render.png"
    original = _make_realistic_rgba_image(384, 384)
    original.save(src, format="PNG", compress_level=1)
    orig_bytes = src.stat().st_size
    assert orig_bytes > 40_000

    res = compress_image_lossless(src, prefer_webp=True, min_bytes=1024)
    assert res.changed is True
    assert res.format == "webp"
    assert res.path.suffix == ".webp"
    assert res.path.is_file()
    assert not src.exists()
    assert res.final_bytes < orig_bytes * 0.7  # >30% smaller

    # 100% bit-exact pixel equality check
    with Image.open(res.path) as decoded:
        assert decoded.size == original.size
        assert decoded.convert("RGBA").tobytes() == original.tobytes()


def test_lossless_png_fallback_zero_pixel_loss(tmp_path: Path) -> None:
    src = tmp_path / "render.png"
    original = _make_realistic_rgba_image(256, 256)
    original.save(src, format="PNG", compress_level=0)
    orig_bytes = src.stat().st_size

    res = compress_image_lossless(src, prefer_webp=False, min_bytes=1024)
    assert res.changed is True
    assert res.format == "png"
    assert res.path == src
    assert res.final_bytes < orig_bytes * 0.6

    with Image.open(res.path) as decoded:
        assert decoded.convert("RGBA").tobytes() == original.tobytes()


def test_jpeg_never_reencoded(tmp_path: Path) -> None:
    src = tmp_path / "photo.jpg"
    img = _make_realistic_rgba_image(256, 256).convert("RGB")
    img.save(src, format="JPEG", quality=92)
    before = src.read_bytes()

    res = compress_image_lossless(src, prefer_webp=True, min_bytes=1024)
    assert res.changed is False
    assert res.path == src
    assert src.read_bytes() == before


def test_postprocess_image_generate_result_compresses_generated_png(tmp_path: Path) -> None:
    src = tmp_path / "gen.png"
    original = _make_realistic_rgba_image(320, 320)
    original.save(src, format="PNG", compress_level=1)
    orig_size = src.stat().st_size

    raw = json.dumps({"success": True, "image": str(src), "provider": "openai-codex", "model": "gpt-image-2-medium"})
    out = json.loads(_postprocess_image_generate_result(raw))
    assert out["success"] is True
    assert out["image"].endswith(".webp")
    assert Path(out["image"]).is_file()
    assert out["lossless_compression"]["original_bytes"] == orig_size
    assert out["lossless_compression"]["compressed_bytes"] < orig_size
    assert out["lossless_compression"]["saved_pct"] > 20.0
