"""Visual browsing primitives ("Browser Eyes") injected into ``browser_exec``.

Gives Hermes agents real sight on visual & social platforms (YouTube, TikTok,
Instagram, X, shopping, apps) without brittle CSS selectors or massive DOM dumps:

- ``see(overlay=True, max_elements=50, path=None)`` — Set-of-Mark (SoM) visual
  inspection: stamps crisp numbered tags ``[1]``, ``[2]`` onto visible interactive
  elements, captures a JPEG screenshot (which Hermes attaches directly to the model's
  native vision), removes the tags, and prints a compact legend.
- ``click_mark(mark_id)`` — clicks the center of the element tagged ``[mark_id]``
  in the most recent ``see()`` call.
- ``watch_clip(seconds=5.0, fps=1.0, path=None)`` — captures ``N`` frames from the
  live browser over ``seconds`` and stitches them into a single timestamped filmstrip
  contact sheet JPEG (one image budget instead of N) attached straight to vision.
- ``scroll_feed(direction="down", screens=0.9)`` — smooth social-feed scroll helper.
- ``extract_feed_items(limit=10)`` — site-aware extractor for YouTube, TikTok,
  Instagram, and X visible cards/posts/videos + media URLs.
"""

from __future__ import annotations

import io
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

_SOM_COLLECT_JS = r"""
((maxEl, showOverlay) => {
  const prev = document.getElementById('__hermes_som_root');
  if (prev) prev.remove();

  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const selectors = [
    'a[href]', 'button', 'input', 'textarea', 'select', 'video',
    '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
    '[role="textbox"]', '[contenteditable="true"]', '[tabindex]:not([tabindex="-1"])'
  ].join(',');

  const nodes = Array.from(document.querySelectorAll(selectors));
  const picked = [];
  const seenRects = [];

  for (const el of nodes) {
    if (picked.length >= maxEl) break;
    const style = window.getComputedStyle(el);
    if (!style || style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.05) {
      continue;
    }
    const r = el.getBoundingClientRect();
    if (r.width < 12 || r.height < 12) continue;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;
    const cx = Math.round(r.left + r.width / 2);
    const cy = Math.round(r.top + r.height / 2);
    if (cx < 0 || cx > vw || cy < 0 || cy > vh) continue;

    // Deduplicate overlapping nested controls (e.g. span inside button).
    let dup = false;
    for (const s of seenRects) {
      if (Math.abs(s.cx - cx) < 10 && Math.abs(s.cy - cy) < 10) { dup = true; break; }
    }
    if (dup) continue;
    seenRects.push({ cx, cy });

    const tag = (el.tagName || '').toLowerCase();
    const role = el.getAttribute('role') || '';
    const aria = el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || '';
    const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const label = (aria || txt || el.getAttribute('name') || el.getAttribute('alt') || '').slice(0, 64);
    const href = tag === 'a' ? (el.href || '').slice(0, 140) : '';
    let extra = '';
    if (tag === 'video') {
      const cur = Number.isFinite(el.currentTime) ? Math.round(el.currentTime) : 0;
      const dur = Number.isFinite(el.duration) ? Math.round(el.duration) : 0;
      extra = (el.paused ? 'paused' : 'playing') + (dur ? ` ${cur}s/${dur}s` : '');
    }
    picked.push({
      id: picked.length + 1,
      tag: role || tag,
      label,
      href,
      extra,
      x: cx,
      y: cy,
      w: Math.round(r.width),
      h: Math.round(r.height),
      left: Math.round(r.left),
      top: Math.round(r.top),
    });
  }

  if (showOverlay && picked.length > 0) {
    const root = document.createElement('div');
    root.id = '__hermes_som_root';
    root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
    for (const item of picked) {
      const box = document.createElement('div');
      box.style.cssText =
        `position:fixed;left:${item.left}px;top:${item.top}px;width:${item.w}px;height:${item.h}px;` +
        'border:1.5px solid #8DB8E8;box-sizing:border-box;border-radius:3px;pointer-events:none;';
      const badge = document.createElement('span');
      badge.textContent = String(item.id);
      badge.style.cssText =
        'position:absolute;left:-1px;top:-1px;background:#121110;color:#8DB8E8;' +
        'border:1px solid #8DB8E8;font:700 11px/1 monospace;padding:2px 4px;border-radius:3px;';
      box.appendChild(badge);
      root.appendChild(box);
    }
    document.documentElement.appendChild(root);
  }

  return {
    url: location.href || '',
    title: document.title || '',
    vw, vh,
    items: picked,
  };
})
"""

_SOM_CLEANUP_JS = "(() => { const el = document.getElementById('__hermes_som_root'); if (el) el.remove(); return true; })()"

_FEED_EXTRACT_JS = r"""
((limit) => {
  const host = (location.hostname || '').toLowerCase();
  const clean = (s, n = 180) => String(s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const items = [];

  if (host.includes('youtube.com')) {
    const cards = document.querySelectorAll('ytd-rich-item-renderer, ytd-video-renderer, ytd-compact-video-renderer, ytd-reel-item-renderer');
    for (const c of cards) {
      if (items.length >= limit) break;
      const a = c.querySelector('a#video-title-link, a#video-title, a[href*="/watch"], a[href*="/shorts/"]');
      if (!a || !a.href) continue;
      const title = clean(a.getAttribute('title') || a.textContent || '', 140);
      const chan = clean((c.querySelector('#channel-name, ytd-channel-name') || {}).textContent || '', 60);
      const meta = clean((c.querySelector('#metadata-line') || {}).textContent || '', 80);
      items.push({ platform: 'youtube', title, author: chan, meta, url: a.href });
    }
  } else if (host.includes('tiktok.com')) {
    const vids = document.querySelectorAll('[data-e2e="recommend-list-item-container"], [data-e2e="user-post-item"], article, div[class*="DivItemContainer"]');
    for (const c of vids) {
      if (items.length >= limit) break;
      const a = c.querySelector('a[href*="/video/"], a[href*="/photo/"]');
      const desc = clean(c.textContent || '', 180);
      if (!a && !desc) continue;
      items.push({ platform: 'tiktok', text: desc, url: a ? a.href : location.href });
    }
  } else if (host.includes('instagram.com')) {
    const posts = document.querySelectorAll('article, a[href*="/reel/"], a[href*="/p/"]');
    const seen = new Set();
    for (const c of posts) {
      if (items.length >= limit) break;
      const a = c.tagName === 'A' ? c : c.querySelector('a[href*="/reel/"], a[href*="/p/"]');
      const url = a ? a.href : '';
      if (url && seen.has(url)) continue;
      if (url) seen.add(url);
      const txt = clean(c.textContent || c.getAttribute('aria-label') || '', 180);
      if (!url && !txt) continue;
      items.push({ platform: 'instagram', text: txt, url: url || location.href });
    }
  } else if (host.includes('x.com') || host.includes('twitter.com')) {
    const tweets = document.querySelectorAll('article[data-testid="tweet"]');
    for (const t of tweets) {
      if (items.length >= limit) break;
      const a = t.querySelector('a[href*="/status/"]');
      const txt = clean((t.querySelector('[data-testid="tweetText"]') || t).textContent || '', 220);
      const hasVideo = Boolean(t.querySelector('video, [data-testid="videoPlayer"]'));
      items.push({ platform: 'x', text: txt, has_video: hasVideo, url: a ? a.href : '' });
    }
  } else {
    const links = document.querySelectorAll('article, main a[href], video');
    for (const el of links) {
      if (items.length >= limit) break;
      const txt = clean(el.textContent || el.getAttribute('aria-label') || '', 160);
      const href = el.href || (el.querySelector && (el.querySelector('a[href]') || {}).href) || '';
      if (txt || href) items.push({ platform: host, text: txt, url: href });
    }
  }

  return { url: location.href || '', title: document.title || '', count: items.length, items };
})
"""


def stitch_filmstrip(
    frames: list[tuple[bytes, str]],
    out_path: str | Path,
    *,
    cols: int = 3,
    tile_width: int = 440,
    quality: int = 78,
) -> str:
    """Composite ``(jpeg_or_png_bytes, timestamp_label)`` tuples into one crisp contact sheet."""
    from PIL import Image, ImageDraw

    if not frames:
        raise ValueError("stitch_filmstrip requires at least one frame")

    tiles: list[Image.Image] = []
    target_h = 0
    for raw, label in frames:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        scale = tile_width / max(1, w)
        nh = max(120, int(round(h * scale)))
        im = im.resize((tile_width, nh), Image.Resampling.LANCZOS)
        if target_h == 0:
            target_h = nh
        elif nh != target_h:
            im = im.resize((tile_width, target_h), Image.Resampling.LANCZOS)

        if label:
            draw = ImageDraw.Draw(im)
            pad_x, pad_y = 6, 4
            text_w = len(label) * 7 + pad_x * 2
            box = (6, 6, min(tile_width - 6, 6 + text_w), 24 + pad_y)
            draw.rectangle(box, fill=(18, 17, 16), outline=(48, 46, 43))
            draw.text((box[0] + pad_x, box[1] + 4), label, fill=(239, 235, 223))
        tiles.append(im)

    eff_cols = max(1, min(cols, len(tiles)))
    rows = math.ceil(len(tiles) / eff_cols)
    gap = 4
    sheet_w = eff_cols * tile_width + (eff_cols + 1) * gap
    sheet_h = rows * target_h + (rows + 1) * gap
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 17, 16))
    for idx, tile in enumerate(tiles):
        r, c = divmod(idx, eff_cols)
        sheet.paste(tile, (gap + c * (tile_width + gap), gap + r * (target_h + gap)))

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, format="JPEG", quality=quality, optimize=True)
    return str(dest)


def _format_ts(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def build_eyes_helpers(
    driver: Any,
    *,
    workspace: Optional[str] = None,
    ensure_current: Optional[Callable[[], None]] = None,
    print_fn: Optional[Callable[..., None]] = None,
) -> dict[str, Any]:
    """Return ``see``, ``click_mark``, ``watch_clip``, ``scroll_feed``, ``extract_feed_items``."""
    marks_cache: dict[int, dict[str, Any]] = {}
    out_dir = Path(workspace) if workspace else Path(tempfile.gettempdir())
    emit = print_fn or print

    def _ready() -> None:
        if ensure_current is not None:
            ensure_current()

    def see(overlay: bool = True, max_elements: int = 50, path: Optional[str] = None) -> dict[str, Any]:
        """Visually inspect the current viewport with optional Set-of-Mark numbered boxes.

        Saves a compact JPEG screenshot (auto-attached to your native vision by Hermes)
        and returns ``{screenshot_path, url, title, marks}`` so you can call ``click_mark(id)``.
        """
        _ready()
        max_el = max(5, min(int(max_elements), 100))
        info = driver.evaluate(f"({_SOM_COLLECT_JS})({max_el}, {'true' if overlay else 'false'})", timeout=10.0)
        try:
            raw = driver.screenshot(fmt="jpeg", full_page=False, quality=72, timeout=15.0)
        finally:
            if overlay:
                try:
                    driver.evaluate(_SOM_CLEANUP_JS, timeout=4.0)
                except Exception:
                    pass

        dest = Path(path) if path else (out_dir / f"see_{int(time.time() * 1000)}.jpg")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(bytes(raw))

        marks_cache.clear()
        items = info.get("items") if isinstance(info, dict) and isinstance(info.get("items"), list) else []
        compact_lines: list[str] = []
        for it in items:
            if not isinstance(it, dict) or "id" not in it:
                continue
            mid = int(it["id"])
            marks_cache[mid] = it
            desc = it.get("label") or it.get("href") or it.get("extra") or ""
            extra = f" ({it['extra']})" if it.get("extra") and it.get("extra") != desc else ""
            compact_lines.append(f"[{mid}] {it.get('tag', 'el')} {desc!r}{extra} @({it.get('x')},{it.get('y')})")

        emit(str(dest))
        if compact_lines:
            emit("\n".join(compact_lines[:40]))
        return {
            "screenshot_path": str(dest),
            "url": (info or {}).get("url", ""),
            "title": (info or {}).get("title", ""),
            "marks": items,
        }

    def click_mark(mark_id: int) -> dict[str, Any]:
        """Click the element tagged ``[mark_id]`` from the most recent ``see()`` call."""
        _ready()
        item = marks_cache.get(int(mark_id))
        if not item:
            raise ValueError(f"Mark [{mark_id}] not found; call see() first to refresh visible marks.")
        x, y = float(item["x"]), float(item["y"])
        driver.mouse_click(x, y, timeout=10.0)
        return {"clicked": int(mark_id), "x": x, "y": y, "label": item.get("label", "")}

    def watch_clip(seconds: float = 5.0, fps: float = 1.0, path: Optional[str] = None) -> str:
        """Capture live frames from the current browser tab over ``seconds`` into one filmstrip JPEG.

        Great for playing videos, Reels, TikToks, animations, or live streams inside Camoufox.
        Hermes attaches the resulting filmstrip automatically to your native vision.
        """
        _ready()
        dur = max(1.0, min(float(seconds), 20.0))
        rate = max(0.25, min(float(fps), 2.5))
        n_frames = max(2, min(12, int(round(dur * rate)) + 1))
        interval = dur / max(1, n_frames - 1)

        # Ensure any paused primary <video> starts playing if user asked to watch it.
        try:
            driver.evaluate(
                "(() => { const v = document.querySelector('video'); if (v && v.paused) { v.muted = true; v.play().catch(()=>{}); } })()",
                timeout=3.0,
            )
        except Exception:
            pass

        frames: list[tuple[bytes, str]] = []
        t0 = time.monotonic()
        for i in range(n_frames):
            elapsed = time.monotonic() - t0
            raw = driver.screenshot(fmt="jpeg", full_page=False, quality=68, timeout=8.0)
            frames.append((bytes(raw), _format_ts(elapsed)))
            if i + 1 < n_frames:
                sleep_for = max(0.05, (i + 1) * interval - (time.monotonic() - t0))
                time.sleep(sleep_for)

        dest = Path(path) if path else (out_dir / f"clip_{int(time.time() * 1000)}.jpg")
        cols = 3 if len(frames) >= 5 else 2
        saved = stitch_filmstrip(frames, dest, cols=cols, tile_width=440, quality=78)
        emit(saved)
        return saved

    def scroll_feed(direction: str = "down", screens: float = 0.9) -> dict[str, Any]:
        """Scroll a social feed (YouTube/TikTok/IG/X) smoothly and return updated scroll position."""
        _ready()
        delta = max(0.2, min(float(screens), 4.0))
        sign = -1 if str(direction).strip().lower() == "up" else 1
        res = driver.evaluate(
            f"(() => {{ const dy = Math.round((window.innerHeight || 800) * {delta} * {sign}); "
            "window.scrollBy({top: dy, behavior: 'smooth'}); "
            "return {url: location.href, scrollY: Math.round(window.scrollY), scrollHeight: document.documentElement.scrollHeight}; })()",
            timeout=6.0,
        )
        time.sleep(0.45)
        return res if isinstance(res, dict) else {"scrolled": direction}

    def extract_feed_items(limit: int = 10) -> dict[str, Any]:
        """Extract visible feed cards (YouTube, TikTok, Instagram, X, or general pages) with URLs."""
        _ready()
        lim = max(1, min(int(limit), 30))
        res = driver.evaluate(f"({_FEED_EXTRACT_JS})({lim})", timeout=8.0)
        return res if isinstance(res, dict) else {"items": []}

    return {
        "see": see,
        "click_mark": click_mark,
        "watch_clip": watch_clip,
        "scroll_feed": scroll_feed,
        "extract_feed_items": extract_feed_items,
    }
