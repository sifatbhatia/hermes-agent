"""Bridge live Camoufox browser session cookies to ``yt-dlp`` / HTTP media fetchers.

Exports cookies from an active Camoufox driver in Netscape ``cookies.txt`` format into
a short-lived private temporary file so ``media_watch`` can fetch logged-in Instagram
Reels, TikTok videos, X/Twitter media, or age-gated YouTube videos without asking the
user to export cookie files manually. Cookies are never logged or returned to the model.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

_DOMAIN_ALIASES: dict[str, tuple[str, ...]] = {
    "youtu.be": ("youtube.com", "google.com"),
    "youtube.com": ("youtube.com", "google.com", "googlevideo.com"),
    "instagr.am": ("instagram.com", "cdninstagram.com", "fbcdn.net"),
    "instagram.com": ("instagram.com", "cdninstagram.com", "fbcdn.net"),
    "tiktok.com": ("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
    "vm.tiktok.com": ("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
    "vt.tiktok.com": ("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
    "x.com": ("x.com", "twitter.com", "twimg.com"),
    "twitter.com": ("x.com", "twitter.com", "twimg.com"),
    "reddit.com": ("reddit.com", "redd.it", "redditmedia.com"),
    "redd.it": ("reddit.com", "redd.it", "redditmedia.com"),
}


def _match_domains_for_url(url: str) -> tuple[str, ...]:
    host = (urlparse(url).hostname or "").lower().lstrip(".")
    if not host:
        return ()
    parts = host.split(".")
    base = ".".join(parts[-2:]) if len(parts) >= 2 else host
    extra = _DOMAIN_ALIASES.get(host) or _DOMAIN_ALIASES.get(base) or ()
    return tuple(dict.fromkeys((host, base, *extra)))


def _cookie_matches(cookie_domain: str, allowed_domains: tuple[str, ...]) -> bool:
    if not allowed_domains:
        return True
    cd = cookie_domain.lower().lstrip(".")
    if not cd:
        return False
    for target in allowed_domains:
        t = target.lower().lstrip(".")
        if cd == t or cd.endswith("." + t) or t.endswith("." + cd):
            return True
    return False


def format_netscape_cookies(cookies: list[dict[str, Any]], *, url: str = "") -> str:
    """Serialize Playwright/Camoufox cookie dicts to Netscape ``cookies.txt`` format."""
    allowed = _match_domains_for_url(url) if url else ()
    lines = ["# Netscape HTTP Cookie File", "# Generated dynamically by Hermes browser.cookie_bridge"]
    count = 0
    for c in cookies:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not domain or not name:
            continue
        if allowed and not _cookie_matches(domain, allowed):
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        expires_raw = c.get("expires")
        try:
            expires = int(float(expires_raw)) if expires_raw is not None else 0
            if expires < 0:
                expires = 0
        except (TypeError, ValueError):
            expires = 0
        # Netscape format is strictly tab-separated; strip control chars.
        safe_val = value.replace("\t", " ").replace("\r", "").replace("\n", "")
        safe_name = name.replace("\t", "").replace("\r", "").replace("\n", "")
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{safe_name}\t{safe_val}")
        count += 1
    if count == 0:
        return ""
    return "\n".join(lines) + "\n"


def collect_active_camoufox_cookies(*, task_id: Optional[str] = None, timeout: float = 3.0) -> list[dict[str, Any]]:
    """Return cookies from an active Camoufox driver if one is alive, else ``[]``."""
    try:
        from browser import session_camoufox as sc
    except Exception:
        return []

    drv = None
    if task_id:
        try:
            drv = sc.driver_for_task(task_id)
        except Exception:
            drv = None
    if drv is None:
        # Check any live profile engine or session driver.
        try:
            with sc._drivers_lock:
                candidates = list(sc._profile_engines.values()) + list(sc._drivers.values())
            for cand in candidates:
                try:
                    if cand is not None and cand.is_alive():
                        drv = cand
                        break
                except Exception:
                    continue
        except Exception:
            return []
    if drv is None:
        return []
    try:
        cookies = drv.get_cookies(timeout=timeout)
        return cookies if isinstance(cookies, list) else []
    except Exception:
        return []


@contextlib.contextmanager
def temporary_cookie_jar(url: str, *, task_id: Optional[str] = None) -> Iterator[Optional[Path]]:
    """Yield a temporary Netscape cookie file for ``url`` if Camoufox has matching cookies."""
    cookies = collect_active_camoufox_cookies(task_id=task_id)
    text = format_netscape_cookies(cookies, url=url) if cookies else ""
    if not text:
        yield None
        return
    fd, raw_path = tempfile.mkstemp(prefix="hermes_cookies_", suffix=".txt")
    path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        yield path
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
