"""Read the real-profile browser's saved logins for the vault's read-only ``browser:`` backend.

NO decryption happens here. Two decryption-free reads, both from the already-running real-profile
browser Hermes owns (``browser.session_real_profile.real_profile_cdp``), the same mechanism
PR #150283 used for cookies:

- **list metadata** — ``origin_url`` and ``username_value`` are PLAINTEXT columns in the profile's
  ``Login Data`` SQLite (only ``password_value`` is encrypted); reading them is not decryption, the
  same category as reading a cookie's name/domain. They come from the Hermes-owned snapshot copy the
  real-profile consent already makes (``real_profile_copy_dir``), opened read-only.
- **resolve a password** — Chrome's DevTools protocol exposes NO command that reads a saved password
  (``Autofill.trigger`` is cards/addresses only). The reachable mechanism is the browser's own
  autofill: over CDP we open the item's saved login URL in the real-profile browser, dispatch a click
  gesture on the sign-in form, and Chrome's own PasswordAutofillAgent fills the password into the DOM
  (the browser decrypts its OWN store with the OS keychain). We read that value back over
  ``Runtime.evaluate``. The agent never sees it: the fill tool registers it with the redaction
  boundary before it touches a page, exactly like every other backend's ``resolve_password``.

Chrome autofills only on an EXACT-origin page and only after a user-style gesture, so the password is
resolved against the real-profile browser on the credential's true origin, never a page we fabricate.
Two safety checks happen in the same read that pulls the value back, before the caller ever sees it:
the final page's origin must equal the handle's saved origin (a root that redirects to another site
with a saved login must not leak THAT site's password), and, when the handle carries a username, the
autofilled username must match it (a site with several saved accounts autofills its preferred one).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CDP_TIMEOUT_S = 20.0
# Bounded wait for a usable sign-in form to render: some pages mount their form a second or two
# after navigation (SPA hydration, late JS), so a single fixed sleep + one inspection misses them.
_FORM_WAIT_S = 6.0
# Bounded wait for Chrome's PasswordAutofillAgent to fill the field after the trusted gesture.
_AUTOFILL_WAIT_S = 6.0
# Poll cadence while waiting for the form / autofill.
_POLL_INTERVAL_S = 0.15


# ── list: plaintext metadata from the snapshot's Login Data (no decryption) ───────────────────────

def _login_data_paths(copy_dir: str) -> list[Path]:
    """The snapshot's login stores. Chrome keeps profile-scoped logins in ``Login Data`` and, when
    signed into a Google account, account-scoped ones in ``Login Data For Account``; both carry
    plaintext origin/username. The snapshot copies both into the copy's ``Default``."""
    base = Path(copy_dir) / "Default"
    return [p for p in (base / "Login Data", base / "Login Data For Account") if p.is_file()]


def login_data_present(copy_dir: str) -> bool:
    """True when the snapshot has at least one ``Login Data`` store to read. Used by the listing path
    to decide whether a snapshot still needs preparing before the source can show anything."""
    return bool(_login_data_paths(copy_dir))


def read_login_metadata(copy_dir: str) -> list[dict[str, str]]:
    """``[{origin_url, username}, …]`` for every non-blocklisted saved login, deduped on (origin_url,
    username). ``origin_url`` is the full saved sign-in URL (path preserved — a login saved at
    ``https://example.com/account/login`` resolves there, not at the bare root). Reads plaintext
    columns only; never the encrypted ``password_value``."""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for db in _login_data_paths(copy_dir):
        try:
            # mode=ro WITHOUT immutable=1: the real browser mutating its own store commits changes
            # into a WAL file first, and immutable=1 tells SQLite to ignore the WAL, so logins saved
            # or changed this session would read back stale/missing. Read-only still prevents writes.
            # Build the file: URI from the path with pathlib so a '#', '?' or space in any directory
            # component is percent-escaped — a bare f"file:{db}" truncates at the first '#' and the
            # query string, silently opening the wrong (or an empty) database.
            # ``as_uri()`` raises ValueError on a RELATIVE path, and ``HERMES_HOME=./root`` (a
            # supported setting) makes the copy dir relative — resolve to absolute first so the
            # picker still lists instead of the ValueError escaping the sqlite3.Error handler.
            con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            logger.debug("real-profile logins: cannot open %s: %s", db, exc)
            continue
        try:
            rows = con.execute(
                "SELECT origin_url, username_value FROM logins "
                "WHERE blacklisted_by_user = 0 AND origin_url <> ''"
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("real-profile logins: cannot query %s: %s", db, exc)
            rows = []
        finally:
            con.close()
        for origin_url, username in rows:
            url, user = str(origin_url or ""), str(username or "")
            key = (url, user)
            if url and key not in seen:
                seen.add(key)
                out.append({"origin_url": url, "username": user})
    return out


# ── resolve: the browser autofills its own password; we read it over CDP (no decryption) ──────────


# Shared JS: locate the sign-in form's password field and the username field TIED to it, rather than
# guessing the username by a name heuristic (a plain <input type=text name=login> that Chrome fills
# correctly is otherwise invisible). Only VISIBLE inputs are eligible — a CSS-hidden / zero-size
# honeypot text input or a type=hidden control is skipped so it can never be mistaken for the
# username. Among the eligible fields an EXPLICIT username hint (autocomplete=username, type=email,
# or a user/email/login name/id token) is preferred FIRST, so a trailing plain text field after the
# real autocomplete=username field never wins; only when no field carries a hint do we fall back to
# POSITION (the last visible texty input preceding the password inside the same form), then to the
# first filled visible texty input, then the first visible texty input.
_FORM_JS_HELPER = (
    "const texty = el => {"
    "  if (!el || el.tagName !== 'INPUT') return false;"
    "  const t = (el.type || 'text').toLowerCase();"
    "  return !['password','hidden','submit','button','checkbox','radio','image','file','range','color'].includes(t);"
    "};"
    "const visible = el => {"
    "  if (!el) return false;"
    "  const r = el.getBoundingClientRect();"
    "  if (r.width <= 0 || r.height <= 0) return false;"
    "  const win = el.ownerDocument && el.ownerDocument.defaultView;"
    "  const s = win ? win.getComputedStyle(el) : null;"
    "  return !s || (s.visibility !== 'hidden' && s.display !== 'none');"
    "};"
    "const usernameHint = el => {"
    "  const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);"
    "  if (ac.includes('username')) return true;"
    "  if ((el.type || '').toLowerCase() === 'email') return true;"
    "  return /user|email|login/.test(((el.name || '') + ' ' + (el.id || '')).toLowerCase());"
    "};"
    "const pwFields = Array.from(document.querySelectorAll('input[type=password]'))"
    "  .filter(visible);"
    "const pw = pwFields.find(p => p.value) || pwFields[0] || null;"
    "const usernameFor = p => {"
    "  if (!p) return null;"
    "  const form = p.form;"
    "  const scope = form ? Array.from(form.elements) : Array.from(document.querySelectorAll('input'));"
    "  const idx = scope.indexOf(p);"
    "  const cutoff = idx < 0 ? scope.length : idx;"
    "  const eligible = scope.filter(e => texty(e) && visible(e));"
    "  const before = eligible.filter(e => scope.indexOf(e) < cutoff);"
    "  const hintedBefore = before.filter(usernameHint);"
    "  if (hintedBefore.length) return hintedBefore[hintedBefore.length - 1];"
    "  if (before.length) return before[before.length - 1];"
    "  const hintedAny = eligible.filter(usernameHint);"
    "  if (hintedAny.length) return hintedAny[0];"
    "  const filled = eligible.filter(e => e.value);"
    "  if (filled.length) return filled[0];"
    "  return eligible.length ? eligible[0] : null;"
    "};"
)

# JS that returns the viewport-centre coordinates of the field to click (the username field tied to
# the sign-in form when present, else the password field), so the resolver can land a TRUSTED CDP
# mouse click that makes Chrome's PasswordAutofillAgent offer+fill the saved credential. Returns ''
# while no password field has rendered yet, so the resolver can POLL for a late-mounting form.
_FIELD_POINT_JS = (
    "(() => {"
    + _FORM_JS_HELPER +
    " if (!pw) return '';"
    " const target = usernameFor(pw) || pw;"
    " const r = target.getBoundingClientRect();"
    " return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});"
    "})()"
)

# Reads the autofilled password AND the username TIED to its form AND the page's own origin in ONE
# evaluate, so the origin that guards the read is the SAME page the value came from (no redirect can
# slip in between two calls).
_READ_PASSWORD_VALUE_JS = (
    "(() => {"
    + _FORM_JS_HELPER +
    " const u = usernameFor(pw);"
    " return JSON.stringify({password: pw ? String(pw.value || '') : '',"
    "   username: u ? String(u.value || '') : '', origin: String(location.origin || '')}); })()"
)


def _same_origin(page_origin: str, saved_origin: str) -> bool:
    """True when the live page's ``location.origin`` is the handle's saved origin, compared through
    the vault's own normalizer (so ``:443`` / case differences never cause a false mismatch)."""
    from agent.vault_store import VaultError, normalize_origin
    try:
        return normalize_origin(page_origin) == normalize_origin(saved_origin)
    except VaultError:
        return False


def resolve_login_password(cdp_url: str, nav_url: str, origin: str, username: str) -> Optional[str]:
    """Return the saved password for the login by letting the real-profile browser autofill it and
    reading the field value over CDP. ``nav_url`` is the exact saved sign-in URL to open (path
    preserved); ``origin`` is the handle's normalized origin the final page must still be on;
    ``username`` is the saved account (may be the empty string for a blank-username credential).
    ``None`` when nothing autofills, the final page drifted to a different origin, or the filled
    account cannot be positively tied to the handle's identity. The browser decrypts its own store;
    this code never decrypts.

    Three refusals protect against the wrong secret coming back:

    - **origin recheck** — the page is read together with its ``location.origin``; if the saved URL
      redirected to a different site (which may have its own saved login), the origin no longer
      matches ``origin`` and we refuse, so another site's password can never be returned for this
      handle.
    - **account match (named handle)** — when the handle carries a username, the autofilled username
      must equal it; a site with several saved accounts autofills its preferred one, so an empty or
      different filled username is refused rather than returning a DIFFERENT account's password.
    - **account match (blank handle)** — an EMPTY saved username is a real identity, not a wildcard.
      Chrome, resolving a blank-username login on an origin that also has a named account, may
      autofill the NAMED account's password instead. We therefore require the autofilled username to
      be empty too; any non-empty filled username means Chrome handed back a different (named)
      account, and we refuse rather than leak it.

    Both the form discovery and the autofill read are POLLED up to bounded deadlines, so a form that
    mounts a second or two after navigation (SPA hydration) and a fill that lands slightly after the
    trusted click still resolve, instead of a single fixed sleep missing them.
    """
    from browser.driver_cdp import CDPDriver
    driver = CDPDriver(cdp_url, timeout=_CDP_TIMEOUT_S)
    driver.start()
    target_id: Optional[str] = None
    try:
        # The tab is ALWAYS closed on exit (success or failure) so repeated fills never leak live
        # pages into the shared real-profile browser.
        target_id = driver.create_target(nav_url)
        # Poll for a usable sign-in form (password field present) up to _FORM_WAIT_S: late-mounting
        # forms would be missed by a single fixed sleep + one inspection.
        xy = _wait_for_field_point(driver)
        if xy is None:
            return None
        # A TRUSTED click (not a scripted DOM event) is what makes Chrome offer+fill the credential.
        driver.click(xy["x"], xy["y"])
        # Poll for autofill completion (a filled password) up to _AUTOFILL_WAIT_S.
        filled = _wait_for_autofill(driver)
    finally:
        if target_id:
            try:  # best-effort tab cleanup must never mask the resolve result or its error
                driver.close_target(target_id)
            except Exception as exc:  # health: allow BLE001 -- see above
                logger.debug("real-profile logins: could not close autofill tab %s: %s", target_id, exc)
        driver.stop()
    if not isinstance(filled, dict):
        return None
    password = filled.get("password")
    if not password:
        return None
    filled_username = str(filled.get("username") or "")
    # Refuse if the saved URL redirected off its origin: another site's autofill is not this login's.
    if not _same_origin(str(filled.get("origin") or ""), origin):
        return None
    # Account match: the autofilled identity must be POSITIVELY the handle's. An empty saved username
    # is a real identity (not a wildcard), so a blank handle requires an empty filled username too —
    # a non-empty one means a multi-account origin handed back a NAMED account's password.
    if filled_username != username:
        return None
    return password


def _wait_for_field_point(driver) -> Optional[dict]:
    """Poll the page until a sign-in form's clickable field has rendered (bounded by _FORM_WAIT_S),
    returning its viewport-centre point, or None if none appears in time."""
    deadline = time.monotonic() + _FORM_WAIT_S
    while True:
        point = _evaluate_poll_expression(driver, _FIELD_POINT_JS)
        if point:
            try:
                return json.loads(point)
            except (json.JSONDecodeError, ValueError):
                return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_INTERVAL_S)


def _evaluate_poll_expression(driver, expression: str) -> Optional[str]:
    """One evaluate of ``expression``, or None while the page cannot answer yet. A JavaScript
    exception means the page is mid-transition (the execution context is being swapped for the
    navigating document), exactly like an empty read — the poll continues until its deadline."""
    from browser.driver import DriverError
    try:
        value = driver.evaluate(expression)
    except DriverError:
        return None
    return value if isinstance(value, str) else None


def _wait_for_autofill(driver) -> Optional[dict]:
    """Poll the page until Chrome has autofilled a password (bounded by _AUTOFILL_WAIT_S), returning
    the parsed {password, username, origin} record. Returns the LAST read (which may have an empty
    password) so the caller's refusals still run; None only on an unreadable/invalid read."""
    deadline = time.monotonic() + _AUTOFILL_WAIT_S
    last: Optional[dict] = None
    while True:
        raw = _evaluate_poll_expression(driver, _READ_PASSWORD_VALUE_JS)
        if raw is not None:
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return None
            last = parsed
            if isinstance(parsed, dict) and parsed.get("password"):
                return parsed
        if time.monotonic() >= deadline:
            return last
        time.sleep(_POLL_INTERVAL_S)
