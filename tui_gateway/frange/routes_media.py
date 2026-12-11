"""Native Interfrange media delivery (`/api/media/{id}`), lossless WebP transcoding,
`MEDIA:` rewriting, and out-of-band attachment staging (`/api/uploads`).

Shares `~/.hermes-companion/media-registry.json` with the legacy bridge so every
historical `frange-media:<id>` link continues resolving seamlessly after cutover.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .auth import companion_data_dir

logger = logging.getLogger("tui_gateway.frange.media")

_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
_UPLOAD_TTL_S = 3600.0
_LOSSLESS_WEBP_EXTS = {".png", ".bmp", ".tiff", ".tif"}
_MEDIA_LINE_RE = re.compile(r"(?m)^[ \t]*MEDIA:([^\r\n]+?)[ \t]*$")
_MD_LINK_RE = re.compile(r"(!?\[[^\]]*\])\(([^)\r\n]+)\)")
_WITHHELD_RE = re.compile(r"\[image preview withheld[^\]]*\]", re.IGNORECASE)

_EXTRA_MIME: dict[str, str] = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".avif": "image/avif",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".xml": "application/xml",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".gz": "application/gzip",
    ".7z": "application/x-7z-compressed",
    ".rar": "application/vnd.rar",
}

_IMAGE_EXTS = {".webp", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".heic", ".heif", ".avif"}
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac"}


def _allowed_roots() -> list[Path]:
    roots: list[Path] = []
    home = Path.home()
    candidates = [
        os.environ.get("HERMES_HOME"),
        str(Path(os.environ["LOCALAPPDATA"]) / "hermes") if os.environ.get("LOCALAPPDATA") else None,
        str(home / ".hermes"),
        str(companion_data_dir()),
        tempfile.gettempdir(),
    ]
    for c in candidates:
        if not c:
            continue
        try:
            p = Path(c).resolve()
            if p not in roots:
                roots.append(p)
        except OSError:
            pass
    return roots


def is_allowed_media_path(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    for root in _allowed_roots():
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


class MediaRegistry:
    """Persistent media ID -> file path registry sharing `~/.hermes-companion/media-registry.json`."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (companion_data_dir() / "media-registry.json")
        self._cache_dir = companion_data_dir() / "media-cache"
        self._lock = threading.Lock()
        self._webp_locks: dict[str, threading.Lock] = {}
        self._ffmpeg_checked = False
        self._ffmpeg_bin: str | None = None
        self._entries: dict[str, dict[str, Any]] = {}
        self._by_path: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for mid, info in raw.items():
                    if isinstance(info, dict) and isinstance(info.get("path"), str):
                        self._entries[str(mid)] = dict(info)
                        self._by_path[info["path"]] = str(mid)
                    elif isinstance(info, str):
                        self._entries[str(mid)] = {"path": info}
                        self._by_path[info] = str(mid)
        except Exception:
            logger.debug("Could not load media-registry.json", exc_info=True)

    def _save_locked(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(self._path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._entries, fh, indent=2)
            os.replace(tmp, self._path)
        except Exception:
            pass

    def register(self, raw_path: str) -> dict[str, str] | None:
        cleaned = raw_path.strip().strip('"').strip("'")
        if not cleaned:
            return None
        p = Path(cleaned).expanduser()
        if not is_allowed_media_path(p):
            return None
        resolved = str(p.resolve())
        with self._lock:
            existing = self._by_path.get(resolved)
            if existing:
                mid = existing
            else:
                mid = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
                self._entries[mid] = {"path": resolved, "name": p.name, "at": int(time.time() * 1000)}
                self._by_path[resolved] = mid
                self._save_locked()
        ext = p.suffix.lower()
        kind = "image" if ext in _IMAGE_EXTS else ("audio" if ext in _AUDIO_EXTS else "file")
        mime = _mime_for(p)
        try:
            size = p.stat().st_size
        except OSError:
            size = -1
        frange_url = f"frange-media:{mid}?n={quote(p.name)}&t={quote(mime)}&s={size}"
        return {
            "id": mid,
            "apiPath": f"/api/media/{quote(mid)}",
            "frangeUrl": frange_url,
            "name": p.name,
            "kind": kind,
            "mime": mime,
            "size": str(size),
        }

    def resolve(self, media_id: str) -> Path | None:
        with self._lock:
            entry = self._entries.get(media_id)
        if not entry or not isinstance(entry.get("path"), str):
            return None
        p = Path(entry["path"])
        return p if is_allowed_media_path(p) else None

    def _resolve_ffmpeg(self) -> str | None:
        if not self._ffmpeg_checked:
            self._ffmpeg_bin = shutil.which("ffmpeg")
            self._ffmpeg_checked = True
        return self._ffmpeg_bin

    def lossless_webp(self, src: Path) -> Path | None:
        if src.suffix.lower() not in _LOSSLESS_WEBP_EXTS:
            return None
        ffmpeg = self._resolve_ffmpeg()
        if not ffmpeg:
            return None
        try:
            st = src.stat()
            key = hashlib.sha256(f"{src}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")).hexdigest()[:20]
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            cached = self._cache_dir / f"{key}.lossless.webp"
            if cached.is_file() and cached.stat().st_size > 0:
                return cached
            with self._lock:
                key_lock = self._webp_locks.setdefault(key, threading.Lock())
            with key_lock:
                if cached.is_file() and cached.stat().st_size > 0:
                    return cached
                tmp = self._cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp.webp"
                proc = subprocess.run(
                    [ffmpeg, "-y", "-i", str(src), "-c:v", "libwebp", "-lossless", "1", "-compression_level", "4", str(tmp)],
                    capture_output=True,
                    timeout=25,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode == 0 and tmp.is_file() and 0 < tmp.stat().st_size < st.st_size:
                    os.replace(tmp, cached)
                    return cached
                tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return None


class UploadStore:
    """Out-of-band attachment store for `/api/uploads` (JSON `{name, mimeType, base64}`)."""

    def __init__(self) -> None:
        self._dir = Path(tempfile.gettempdir()) / "hermes-companion-uploads"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._meta: dict[str, dict[str, Any]] = {}

    def put(self, raw: bytes, *, name: str, mime_type: str) -> str:
        uid = str(uuid.uuid4())
        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / uid).write_bytes(raw)
        with self._lock:
            self._meta[uid] = {"name": name, "mimeType": mime_type, "size": len(raw), "at": time.time()}
        self._sweep()
        return uid

    def take(self, uid: str) -> tuple[bytes, dict[str, Any]] | None:
        if not re.fullmatch(r"[0-9a-f-]{36}", uid or ""):
            return None
        with self._lock:
            meta = self._meta.pop(uid, None)
        p = self._dir / uid
        meta_path = self._dir / f"{uid}.meta.json"
        if meta is None and meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except Exception:
                meta = None
        if meta is None or not p.is_file():
            return None
        try:
            data = p.read_bytes()
            return data, meta
        except OSError:
            return None
        finally:
            try:
                p.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _sweep(self) -> None:
        cutoff = time.time() - _UPLOAD_TTL_S
        with self._lock:
            stale = [k for k, v in self._meta.items() if float(v.get("at") or 0) < cutoff]
            for k in stale:
                self._meta.pop(k, None)
                try:
                    (self._dir / k).unlink(missing_ok=True)
                except OSError:
                    pass


_MEDIA = MediaRegistry()
_UPLOADS = UploadStore()


def get_media_registry() -> MediaRegistry:
    return _MEDIA


def get_upload_store() -> UploadStore:
    return _UPLOADS


def register_media_path(path: str) -> dict[str, str] | None:
    return _MEDIA.register(path)


def rewrite_agent_media(text: str) -> str:
    """Rewrite standalone `MEDIA:<abs-path>` lines and local markdown links to `frange-media:<id>`."""
    if not text:
        return text

    def _replace_media_line(m: re.Match[str]) -> str:
        raw = m.group(1).strip()
        reg = _MEDIA.register(raw)
        if not reg:
            return m.group(0)
        if reg["kind"] == "image":
            return f"![{reg['name']}]({reg['frangeUrl']})"
        return f"[{reg['name']}]({reg['frangeUrl']})"

    out = _MEDIA_LINE_RE.sub(_replace_media_line, text)

    def _replace_md_link(m: re.Match[str]) -> str:
        prefix, target = m.group(1), m.group(2).strip()
        if target.startswith(("http://", "https://", "frange-media:", "/api/", "data:", "#")):
            return m.group(0)
        clean = unquote(target[7:] if target.startswith("file:///") else target)
        reg = _MEDIA.register(clean)
        if not reg:
            return m.group(0)
        return f"{prefix}({reg['frangeUrl']})"

    out = _MD_LINK_RE.sub(_replace_md_link, out)
    return out


def _mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _read_file_range(path: Path, start: int, end: int) -> bytes:
    with path.open("rb") as fh:
        fh.seek(start)
        return fh.read(end - start + 1)


def _decode_and_store_upload(raw_b64: str, *, name: str, mime: str) -> tuple[str, int]:
    raw = base64.b64decode(raw_b64)
    if not raw:
        raise ValueError("empty upload")
    uid = _UPLOADS.put(raw, name=name, mime_type=mime)
    return uid, len(raw)


def register_media_routes(app_routes: list) -> None:
    from starlette.routing import Route

    async def serve_media(req: Request) -> Response:
        media_id = unquote(str(req.path_params.get("media_id") or "")).strip()
        if not media_id:
            return JSONResponse({"error": "missing media id"}, status_code=400)

        # Room attachment alias `rm_<room_id>__<attachment_id>`
        if media_id.startswith("rm_"):
            from .routes_rooms import serve_room_attachment_by_media_id
            room_resp = await serve_room_attachment_by_media_id(req, media_id)
            if room_resp is not None:
                return room_resp

        path = await asyncio.to_thread(_MEDIA.resolve, media_id)
        if path is None:
            return JSONResponse({"error": "media not found"}, status_code=404)

        accept = (req.headers.get("accept") or "").lower()
        serve_path = path
        if "image/webp" in accept:
            webp = await asyncio.to_thread(_MEDIA.lossless_webp, path)
            if webp is not None:
                serve_path = webp

        st = await asyncio.to_thread(serve_path.stat)
        etag = f'"m-{media_id}-{st.st_size}-{st.st_mtime_ns}"'
        if req.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable"})

        mime = _mime_for(serve_path)
        size = st.st_size
        base_headers = {
            "ETag": etag,
            "Cache-Control": "private, max-age=31536000, immutable",
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'inline; filename="{path.name}"',
        }

        range_hdr = req.headers.get("range")
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                chunk = await asyncio.to_thread(_read_file_range, serve_path, start, end)
                return Response(
                    content=chunk,
                    status_code=206,
                    media_type=mime,
                    headers={**base_headers, "Content-Range": f"bytes {start}-{end}/{size}"},
                )
            except (ValueError, OSError):
                pass

        data = await asyncio.to_thread(serve_path.read_bytes)
        return Response(content=data, status_code=200, media_type=mime, headers=base_headers)

    async def upload_file(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            raw_b64 = str(body.get("base64") or "")
            name = str(body.get("name") or "file")[:200]
            mime = str(body.get("mimeType") or "application/octet-stream")[:120]
            uid, size = await asyncio.to_thread(_decode_and_store_upload, raw_b64, name=name, mime=mime)
            return JSONResponse({"id": uid, "size": size})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    app_routes.extend([
        Route("/api/media/{media_id:path}", serve_media, methods=["GET"]),
        Route("/api/uploads", upload_file, methods=["POST"]),
    ])
