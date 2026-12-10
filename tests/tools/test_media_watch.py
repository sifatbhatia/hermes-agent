"""Tests for native media_watch, browser.cookie_bridge, and browser.eyes."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from browser.cookie_bridge import format_netscape_cookies
from browser.eyes import stitch_filmstrip
from tools.media_watch import (
    extract_youtube_video_id,
    media_watch_sync,
    parse_timestamp_seconds,
)


def test_parse_timestamp_seconds():
    assert parse_timestamp_seconds(None) is None
    assert parse_timestamp_seconds("") is None
    assert parse_timestamp_seconds(45) == 45.0
    assert parse_timestamp_seconds("45s") == 45.0
    assert parse_timestamp_seconds("1:30") == 90.0
    assert parse_timestamp_seconds("01:02:03") == 3723.0


def test_extract_youtube_video_id():
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ?t=12") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://www.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://www.tiktok.com/@user/video/12345") is None


def test_format_netscape_cookies_filters_domain():
    cookies = [
        {"domain": ".instagram.com", "name": "sessionid", "value": "abc123", "path": "/", "secure": True, "expires": 2000000000},
        {"domain": ".example.com", "name": "other", "value": "xyz", "path": "/", "secure": False, "expires": 0},
    ]
    out = format_netscape_cookies(cookies, url="https://www.instagram.com/reel/XYZ/")
    assert "sessionid\tabc123" in out
    assert "other\txyz" not in out
    assert out.startswith("# Netscape HTTP Cookie File\n")


def test_stitch_filmstrip_creates_labeled_grid(tmp_path: Path):
    frames = []
    for color, label in [((200, 40, 40), "00:01"), ((40, 200, 40), "00:02"), ((40, 40, 200), "00:03"), ((200, 200, 40), "00:04")]:
        im = Image.new("RGB", (320, 180), color)
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        frames.append((buf.getvalue(), label))

    out = stitch_filmstrip(frames, tmp_path / "grid.jpg", cols=2, tile_width=240)
    p = Path(out)
    assert p.is_file() and p.stat().st_size > 1000
    with Image.open(p) as res:
        assert res.width > 480
        assert res.height > 200


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
def test_media_watch_local_video_fast_mode(tmp_path: Path):
    mp4 = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=3.0:r=10",
            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "3.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(mp4),
        ],
        check=True,
        capture_output=True,
    )
    res = media_watch_sync(str(mp4), mode="fast")
    if isinstance(res, dict) and res.get("_multimodal"):
        summary = json.loads(res["text_summary"])
    else:
        summary = json.loads(res)
    assert summary["success"] is True
    assert summary["filmstrip_frames"] >= 2
    assert Path(summary["filmstrip_path"]).is_file()
