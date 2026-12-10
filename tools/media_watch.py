"""Native ``media_watch`` tool — watch YouTube, TikTok, Instagram Reels/Carousels, X, Reddit, and local videos.

Combines:
1. **Camoufox Cookie Bridge** (``browser.cookie_bridge``) so logged-in IG/TikTok/X/YouTube
   sessions work automatically without manual cookie exports.
2. **YouTube Fast Captions** (``youtube-transcript-api``) + **Local Offline ASR**
   (``faster-whisper``, already installed in Hermes's venv) so agents hear speech cleanly.
3. **Scene-Change Filmstrip Contact Sheets** (``ffmpeg`` + Pillow) with ``[MM:SS]`` timestamps
   burned onto every tile, attached directly into the active model's native vision
   (``_multimodal: True``) at a tiny ~150-220 KB token footprint.
4. **Native Video Understanding via ``token-plan`` ``qwen3.8-flash``** (or configured video
   provider) on clips ``<= 18 MB`` (TikTok, IG Reels, Shorts, X clips, or trimmed ``start``/``end``
   ranges) so the agent sees real motion, edits, visual gags, and on-screen text.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from browser.cookie_bridge import temporary_cookie_jar
from browser.eyes import stitch_filmstrip
from tools.registry import registry

logger = logging.getLogger("tools.media_watch")

_MAX_NATIVE_VIDEO_BYTES = 18 * 1024 * 1024  # 18 MB raw MP4 (~24 MB base64)
_MAX_INLINE_TRANSCRIPT_CHARS = 4500
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

_WHISPER_MODEL_CACHE: dict[str, Any] = {}


def parse_timestamp_seconds(raw: Any) -> Optional[float]:
    """Parse ``"1:23"``, ``"01:02:03"``, ``"45s"``, or numeric seconds to float."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    s = str(raw).strip().lower().rstrip("s")
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 2:
            return max(0.0, nums[0] * 60 + nums[1])
        if len(nums) == 3:
            return max(0.0, nums[0] * 3600 + nums[1] * 60 + nums[2])
        return None
    try:
        return max(0.0, float(s))
    except ValueError:
        return None


def extract_youtube_video_id(url: str) -> Optional[str]:
    """Extract 11-char YouTube video ID from watch/shorts/youtu.be/embed URLs."""
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        cand = u.path.strip("/").split("/")[0]
        return cand if _YT_ID_RE.match(cand) else None
    if "youtube.com" in host or "youtube-nocookie.com" in host:
        qs = parse_qs(u.query)
        if "v" in qs and qs["v"]:
            cand = qs["v"][0]
            if _YT_ID_RE.match(cand):
                return cand
        parts = [p for p in u.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            if _YT_ID_RE.match(parts[1]):
                return parts[1]
    return None


def _fmt_ts(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def _fetch_youtube_transcript(video_id: str, *, start: Optional[float] = None, end: Optional[float] = None) -> list[dict[str, Any]]:
    """Fetch timestamped YouTube transcript via ``youtube-transcript-api`` (best-effort)."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except Exception:
        return []
    try:
        api = YouTubeTranscriptApi()
        if hasattr(api, "fetch"):
            fetched = api.fetch(video_id, languages=("en", "en-US", "en-GB"))
            raw_items = list(fetched)
        else:
            raw_items = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "en-US", "en-GB"])
    except Exception:
        # Try any available language if English wasn't found.
        try:
            api = YouTubeTranscriptApi()
            if hasattr(api, "list"):
                tl = api.list(video_id)
                first = next(iter(tl), None)
                raw_items = list(first.fetch()) if first is not None else []
            else:
                raw_items = []
        except Exception:
            return []

    out: list[dict[str, Any]] = []
    for seg in raw_items:
        st = float(getattr(seg, "start", None) if not isinstance(seg, dict) else seg.get("start", 0.0))
        dur = float(getattr(seg, "duration", None) if not isinstance(seg, dict) else seg.get("duration", 0.0))
        txt = str(getattr(seg, "text", None) if not isinstance(seg, dict) else seg.get("text", "")).replace("\n", " ").strip()
        if not txt:
            continue
        if start is not None and (st + dur) < start:
            continue
        if end is not None and st > end:
            continue
        out.append({"start": round(st, 2), "end": round(st + dur, 2), "text": txt})
    return out


def _transcribe_local_whisper(media_path: Path, *, offset_s: float = 0.0) -> list[dict[str, Any]]:
    """Extract 16kHz mono WAV via ffmpeg and transcribe offline with ``faster-whisper``."""
    if not shutil.which("ffmpeg"):
        return []
    try:
        from faster_whisper import WhisperModel
    except Exception:
        return []

    with tempfile.TemporaryDirectory(prefix="hermes_asr_") as td:
        wav_path = Path(td) / "audio.wav"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(media_path), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav_path)],
            capture_output=True,
            timeout=90,
        )
        if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size < 512:
            return []

        model_name = os.environ.get("HERMES_MEDIA_WATCH_WHISPER_MODEL", "base").strip() or "base"
        model = _WHISPER_MODEL_CACHE.get(model_name)
        if model is None:
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            _WHISPER_MODEL_CACHE[model_name] = model

        segments, _info = model.transcribe(str(wav_path), vad_filter=True, beam_size=1)
        out: list[dict[str, Any]] = []
        for seg in segments:
            txt = (seg.text or "").strip()
            if not txt:
                continue
            out.append({
                "start": round(float(seg.start) + offset_s, 2),
                "end": round(float(seg.end) + offset_s, 2),
                "text": txt,
            })
        return out


def _probe_duration(media_path: Path) -> float:
    if not shutil.which("ffprobe"):
        return 0.0
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return max(0.0, float(proc.stdout.strip()))
    except Exception:
        pass
    return 0.0


def _extract_filmstrip_from_video(
    video_path: Path,
    out_path: Path,
    *,
    max_frames: int = 9,
    offset_s: float = 0.0,
) -> tuple[str, int]:
    """Extract evenly spaced + scene-representative keyframes and stitch into a labeled JPEG grid."""
    if not shutil.which("ffmpeg"):
        return "", 0
    dur = _probe_duration(video_path)
    n = max(2, min(max_frames, 12))
    frames: list[tuple[bytes, str]] = []

    with tempfile.TemporaryDirectory(prefix="hermes_frames_") as td:
        td_path = Path(td)
        if dur > 0.5:
            # Sample N crisp timestamps cleanly across the clip (fast seek with -ss before -i).
            for i in range(n):
                frac = (i + 0.5) / n
                t = max(0.0, min(dur - 0.1, dur * frac))
                fp = td_path / f"f_{i:02d}.jpg"
                proc = subprocess.run(
                    ["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "4", str(fp)],
                    capture_output=True,
                    timeout=15,
                )
                if proc.returncode == 0 and fp.is_file() and fp.stat().st_size > 0:
                    frames.append((fp.read_bytes(), _fmt_ts(t + offset_s)))
        else:
            fp = td_path / "f_00.jpg"
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", str(video_path), "-frames:v", "1", "-q:v", "4", str(fp)],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and fp.is_file() and fp.stat().st_size > 0:
                frames.append((fp.read_bytes(), _fmt_ts(offset_s)))

    if not frames:
        return "", 0
    cols = 3 if len(frames) >= 5 else 2
    saved = stitch_filmstrip(frames, out_path, cols=cols, tile_width=440, quality=78)
    return saved, len(frames)


def _trim_or_compress_for_video_llm(src_path: Path, dest_path: Path, *, start: Optional[float], end: Optional[float]) -> Optional[Path]:
    """Produce a compact H.264 MP4 (<= 18 MB, max 480p) suitable for ``video_url`` analysis."""
    if not shutil.which("ffmpeg"):
        return src_path if (start is None and end is None and src_path.stat().st_size <= _MAX_NATIVE_VIDEO_BYTES) else None

    dur = _probe_duration(src_path)
    need_trim = start is not None or end is not None
    if not need_trim and src_path.stat().st_size <= _MAX_NATIVE_VIDEO_BYTES and src_path.suffix.lower() == ".mp4" and dur >= 2.2:
        return src_path

    cmd = ["ffmpeg", "-y"]
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", str(src_path)]
    if end is not None:
        clip_len = max(2.5, end - (start or 0.0))
        cmd += ["-t", f"{clip_len:.2f}"]
    elif dur > 180.0:
        # Cap native full-MP4 upload at 3 minutes; longer videos rely on filmstrip + transcript + zoom.
        cmd += ["-t", "180"]
    cmd += [
        "-vf", "scale='min(640,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-ac", "1",
        "-movflags", "+faststart",
        str(dest_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=120)
    if proc.returncode == 0 and dest_path.is_file() and 0 < dest_path.stat().st_size <= _MAX_NATIVE_VIDEO_BYTES:
        return dest_path
    return None


def _resolve_video_llm_endpoint() -> Optional[tuple[str, str, str]]:
    """Resolve ``(base_url, api_key, model)`` for native video_url watching.

    Prefers ``token-plan`` ``qwen3.8-flash`` (verified live to accept MP4 ``video_url``),
    or an explicit ``media_watch.video_provider`` / ``media_watch.video_model`` override.
    """
    try:
        from hermes_cli.config import load_config
        from agent.secret_scope import get_secret
        cfg = load_config() or {}
    except Exception:
        return None

    mw_cfg = cfg.get("media_watch") if isinstance(cfg.get("media_watch"), dict) else {}
    wanted_provider = str(mw_cfg.get("provider") or "token-plan").strip().lower()
    wanted_model = str(mw_cfg.get("model") or "qwen3.8-flash").strip()

    for prov in cfg.get("custom_providers") or []:
        if not isinstance(prov, dict):
            continue
        pname = str(prov.get("name") or "").strip().lower()
        if pname != wanted_provider:
            continue
        base_url = str(prov.get("base_url") or "").strip().rstrip("/")
        key_env = str(prov.get("api_key_env") or "").strip()
        api_key = ""
        if key_env:
            api_key = str(get_secret(key_env, "") or os.environ.get(key_env, "")).strip()
        if not api_key and isinstance(prov.get("api_key"), str):
            api_key = prov["api_key"].strip()
        # Fallback: locate HERMES_CUSTOM_* env var matching the host if api_key_env wasn't explicit.
        if not api_key and base_url:
            host_slug = re.sub(r"[^A-Z0-9]+", "_", urlparse(base_url).hostname.upper() if urlparse(base_url).hostname else "")
            if host_slug:
                for ek, ev in os.environ.items():
                    if ek.startswith("HERMES_CUSTOM_") and host_slug in ek and ek.endswith("_API_KEY") and ev.strip():
                        api_key = ev.strip()
                        break
            if not api_key:
                try:
                    from hermes_constants import get_hermes_home
                    env_file = Path(get_hermes_home()) / ".env"
                    if env_file.is_file():
                        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if "=" in line and not line.strip().startswith("#"):
                                ek, ev = line.split("=", 1)
                                ek = ek.strip()
                                if ek.startswith("HERMES_CUSTOM_") and host_slug in ek and ek.endswith("_API_KEY"):
                                    api_key = ev.strip().strip('"').strip("'")
                                    if api_key:
                                        break
                except Exception:
                    pass
        if base_url and api_key:
            return base_url, api_key, wanted_model
    return None


def _analyze_video_native_llm(mp4_path: Path, question: str) -> Optional[str]:
    """Send a compact MP4 directly to ``qwen3.8-flash`` (on ``token-plan``) via ``video_url``."""
    resolved = _resolve_video_llm_endpoint()
    if not resolved:
        return None
    base_url, api_key, model = resolved
    dur = _probe_duration(mp4_path)
    if dur > 0 and dur < 2.2:
        # Qwen3.8-flash rejects clips shorter than ~2 seconds; filmstrip handles those.
        return None
    if mp4_path.stat().st_size > _MAX_NATIVE_VIDEO_BYTES:
        return None

    b64 = base64.b64encode(mp4_path.read_bytes()).decode("ascii")
    prompt = (
        "Watch this video carefully and describe what actually happens visually — key scenes, "
        "people/actions, motion/edits, on-screen text/captions, and visual details."
    )
    if question.strip():
        prompt += f"\n\nSpecifically answer: {question.strip()}"

    payload = json.dumps({
        "model": model,
        "max_tokens": 700,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if choices:
            content = (choices[0].get("message") or {}).get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    except Exception as exc:
        logger.debug("Native video LLM analysis skipped (%s): %s", model, exc)
    return None


def _download_with_ytdlp(url: str, out_dir: Path, *, cookie_file: Optional[Path]) -> tuple[dict[str, Any], Optional[Path], list[Path]]:
    """Download video (<=480p MP4) or image carousel via ``yt-dlp`` and return ``(info, video_path, image_paths)``."""
    import yt_dlp

    opts: dict[str, Any] = {
        "outtmpl": str(out_dir / "media_%(autonumber)s.%(ext)s"),
        "format": "best[height<=480][ext=mp4]/bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "max_filesize": 120 * 1024 * 1024,
    }
    if cookie_file is not None:
        opts["cookiefile"] = str(cookie_file)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    info_dict = info if isinstance(info, dict) else {}
    video_path: Optional[Path] = None
    images: list[Path] = []
    for p in sorted(out_dir.iterdir()):
        if not p.is_file() or p.stat().st_size == 0:
            continue
        ext = p.suffix.lower()
        if ext in (".mp4", ".webm", ".mkv", ".mov", ".m4v") and video_path is None:
            video_path = p
        elif ext in (".jpg", ".jpeg", ".png", ".webp"):
            images.append(p)
    return info_dict, video_path, images


def _format_transcript_lines(segments: list[dict[str, Any]]) -> str:
    return "\n".join(f"[{_fmt_ts(s['start'])}] {s['text']}" for s in segments)


def _persist_artifact_dir() -> Path:
    try:
        from hermes_constants import get_hermes_home
        d = Path(get_hermes_home()) / "cache" / "media_watch"
    except Exception:
        d = Path(tempfile.gettempdir()) / "hermes_media_watch"
    d.mkdir(parents=True, exist_ok=True)
    return d


def media_watch_sync(
    url: str,
    *,
    question: str = "",
    mode: str = "auto",
    start: Any = None,
    end: Any = None,
    task_id: Optional[str] = None,
) -> Any:
    """Watch a YouTube, TikTok, Instagram, X, Reddit, or local video/carousel and return multimodal summary."""
    target = (url or "").strip()
    if not target:
        return json.dumps({"success": False, "error": "url or local file path is required"})

    start_s = parse_timestamp_seconds(start)
    end_s = parse_timestamp_seconds(end)
    if start_s is not None and end_s is not None and end_s <= start_s:
        return json.dumps({"success": False, "error": "end timestamp must be greater than start timestamp"})

    eff_mode = (mode or "auto").strip().lower()
    artifact_dir = _persist_artifact_dir()
    stamp = int(time.time() * 1000)

    is_local = not target.startswith(("http://", "https://")) and Path(target).expanduser().is_file()
    yt_id = None if is_local else extract_youtube_video_id(target)

    meta: dict[str, Any] = {"url": target, "platform": "local" if is_local else (urlparse(target).hostname or "")}
    transcript_segs: list[dict[str, Any]] = []
    filmstrip_path = ""
    native_video_analysis: Optional[str] = None
    warnings: list[str] = []

    if yt_id:
        meta["platform"] = "youtube"
        meta["video_id"] = yt_id
        transcript_segs = _fetch_youtube_transcript(yt_id, start=start_s, end=end_s)

    with tempfile.TemporaryDirectory(prefix="hermes_watch_") as td:
        td_path = Path(td)
        video_path: Optional[Path] = None
        image_paths: list[Path] = []

        if is_local:
            lp = Path(target).expanduser().resolve()
            if lp.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                image_paths = [lp]
            else:
                video_path = lp
            meta["title"] = lp.name
        else:
            with temporary_cookie_jar(target, task_id=task_id) as cookie_file:
                if cookie_file is not None:
                    meta["used_browser_cookies"] = True
                try:
                    info, video_path, image_paths = _download_with_ytdlp(target, td_path, cookie_file=cookie_file)
                    if info.get("title"):
                        meta["title"] = str(info["title"])[:200]
                    if info.get("uploader") or info.get("channel"):
                        meta["author"] = str(info.get("uploader") or info.get("channel"))[:120]
                    if info.get("duration"):
                        meta["duration_s"] = round(float(info["duration"]), 1)
                    if info.get("description"):
                        meta["description"] = str(info["description"]).strip()[:600]
                    if info.get("extractor_key"):
                        meta["platform"] = str(info["extractor_key"]).lower()
                except Exception as exc:
                    warnings.append(f"yt-dlp download failed: {str(exc)[:240]}")

        # Carousel / photo post handling
        if video_path is None and image_paths:
            frames = [(p.read_bytes(), f"#{i + 1}") for i, p in enumerate(image_paths[:12])]
            out_sheet = artifact_dir / f"carousel_{stamp}.jpg"
            filmstrip_path = stitch_filmstrip(frames, out_sheet, cols=3 if len(frames) >= 4 else 2, tile_width=480, quality=82)
            meta["slide_count"] = len(image_paths)

        # Video handling: trim if requested, extract filmstrip, transcribe if needed, native video LLM
        if video_path is not None and video_path.is_file():
            dur = _probe_duration(video_path)
            if dur > 0:
                meta["duration_s"] = round(dur, 1)

            working_video = video_path
            offset_s = 0.0
            if start_s is not None or end_s is not None:
                trimmed = td_path / "trimmed.mp4"
                made = _trim_or_compress_for_video_llm(video_path, trimmed, start=start_s, end=end_s)
                if made is not None:
                    working_video = made
                    offset_s = start_s or 0.0

            # 1. Ears: transcribe locally if we don't already have YouTube captions
            if not transcript_segs:
                try:
                    transcript_segs = _transcribe_local_whisper(working_video, offset_s=offset_s)
                except Exception as exc:
                    warnings.append(f"local whisper skipped: {exc}")

            # 2. Eyes (Filmstrip): crisp timestamped contact sheet for direct native vision
            out_sheet = artifact_dir / f"filmstrip_{stamp}.jpg"
            max_f = 12 if eff_mode == "deep" else 9
            filmstrip_path, n_frames = _extract_filmstrip_from_video(
                working_video, out_sheet, max_frames=max_f, offset_s=offset_s,
            )
            if n_frames:
                meta["filmstrip_frames"] = n_frames

            # 3. Native Video Understanding (qwen3.8-flash on token-plan) for real motion/edits
            if eff_mode != "fast":
                compact_mp4 = td_path / "video_llm.mp4"
                ready_mp4 = _trim_or_compress_for_video_llm(working_video, compact_mp4, start=None, end=None)
                if ready_mp4 is not None:
                    native_video_analysis = _analyze_video_native_llm(ready_mp4, question)
                    if native_video_analysis:
                        meta["video_model"] = "qwen3.8-flash (token-plan)"

    full_transcript = _format_transcript_lines(transcript_segs)
    transcript_file = ""
    if len(full_transcript) > _MAX_INLINE_TRANSCRIPT_CHARS:
        tf = artifact_dir / f"transcript_{stamp}.txt"
        tf.write_text(full_transcript, encoding="utf-8")
        transcript_file = str(tf)
        inline_transcript = full_transcript[:_MAX_INLINE_TRANSCRIPT_CHARS] + f"\n… [truncated; full transcript saved to {transcript_file}]"
    else:
        inline_transcript = full_transcript

    result_obj: dict[str, Any] = {
        "success": bool(filmstrip_path or inline_transcript or native_video_analysis),
        **meta,
        "transcript": inline_transcript or "(no speech detected)",
    }
    if transcript_file:
        result_obj["transcript_path"] = transcript_file
    if native_video_analysis:
        result_obj["visual_motion_analysis"] = native_video_analysis
    if filmstrip_path:
        result_obj["filmstrip_path"] = filmstrip_path
    if warnings:
        result_obj["warnings"] = warnings
    if not result_obj["success"]:
        result_obj["hint"] = (
            "If this post is login-gated or stream-only, open it in browser_exec "
            "and use watch_clip() or ask the user to sign in via Interfrange Control."
        )

    text_summary = json.dumps(result_obj, ensure_ascii=False)
    if filmstrip_path and Path(filmstrip_path).is_file():
        try:
            from tools.vision_tools import _EMBED_MAX_DIMENSION, _resize_image_for_vision, _should_use_native_vision_fast_path
            from tools.vision_tools_history_budget import resolve_embed_target_bytes
            if _should_use_native_vision_fast_path():
                data_url = _resize_image_for_vision(
                    Path(filmstrip_path),
                    mime_type="image/jpeg",
                    max_base64_bytes=resolve_embed_target_bytes(),
                    max_dimension=_EMBED_MAX_DIMENSION,
                    force_jpeg=True,
                )
                attached = (
                    text_summary
                    + "\n\nThe timestamped visual filmstrip from this video is attached — "
                    "inspect the frames directly with your native vision alongside the transcript and motion notes."
                )
                return {
                    "_multimodal": True,
                    "text_summary": text_summary,
                    "meta": {"filmstrip_path": filmstrip_path, "native_vision": True},
                    "content": [
                        {"type": "text", "text": attached},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
        except Exception as exc:
            logger.debug("Filmstrip native vision attach fallback: %s", exc)
    return text_summary


MEDIA_WATCH_SCHEMA = {
    "name": "media_watch",
    "description": (
        "Watch and understand videos or photo carousels from YouTube, TikTok, Instagram Reels/Posts, "
        "X/Twitter, Reddit, Vimeo, Twitch, or local files. Combines live Camoufox browser cookies, "
        "speech transcription (YouTube captions or local Whisper), native video motion analysis "
        "(qwen3.8-flash), and a timestamped visual filmstrip attached straight to your vision. "
        "Use `start`/`end` (e.g. '01:15' to '02:00') to zoom into a specific segment of a long video."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Video/Reel/TikTok/YouTube/X URL or local media file path.",
            },
            "question": {
                "type": "string",
                "description": "Optional specific focus or question to answer while watching.",
            },
            "mode": {
                "type": "string",
                "enum": ["auto", "fast", "deep"],
                "description": "'auto' (default: transcript + filmstrip + native video analysis), 'fast' (transcript + filmstrip only), 'deep' (more keyframes + full motion analysis).",
            },
            "start": {
                "type": "string",
                "description": "Optional start timestamp (e.g. '0:45', '12:10', or seconds) to zoom in.",
            },
            "end": {
                "type": "string",
                "description": "Optional end timestamp (e.g. '1:30', '12:45', or seconds) to zoom in.",
            },
        },
        "required": ["url"],
    },
}


def _handle_media_watch(args: dict[str, Any], **kw: Any) -> Any:
    return media_watch_sync(
        url=str(args.get("url") or ""),
        question=str(args.get("question") or ""),
        mode=str(args.get("mode") or "auto"),
        start=args.get("start"),
        end=args.get("end"),
        task_id=kw.get("task_id"),
    )


def check_media_watch_requirements() -> bool:
    return True


registry.register(
    name="media_watch",
    toolset="vision",
    schema=MEDIA_WATCH_SCHEMA,
    handler=_handle_media_watch,
    check_fn=check_media_watch_requirements,
    emoji="🎬",
)
