"""In-process execution of browser-harness-style Python over a ``BrowserDriver``.

``browser_exec`` on a Chromium-family session pipes the model's code to the browser-harness CLI
subprocess, whose daemon speaks CDP. A Camoufox session has no CDP endpoint, so this module is the
other transport: the same style of code — arbitrary Python composing the documented helper surface
(``new_tab`` / ``js`` / ``page_info`` / ``click_at_xy`` / ``fill_input`` / ``capture_screenshot`` …)
— runs IN-PROCESS, with every helper implemented over driver operations. The subprocess path is
untouched; this module is only ever selected for driver-backed sessions.

Fidelity contract (mirroring browser-harness semantics, not its wire protocol):

- A fresh globals dict per call: Python variables do NOT persist across calls; browser state
  (tabs, navigation) does. Tab state lives in a weakly-keyed per-driver registry, so it dies with
  the driver rather than leaking across a session restart.
- ``print(...)`` is the documented way back, so the namespace injects a print that writes into the
  captured stdout (or stderr for ``file=sys.stderr``); ``os``/``sys``/``json``/``time``/``math``/
  ``base64``/``Path``/``urlparse`` are pre-imported exactly as the harness's star-import leaks them.
- ``agent_helpers.py`` in the workspace is auto-imported, matching the harness's documented
  workspace behavior.
- What cannot map is an honest error, never a silent lie: raw ``cdp()`` passthrough,
  ``drain_events()``, iframe-targeted JS (Playwright frames are not CDP targets) and the recording
  helpers raise a RuntimeError naming the limitation, so the model adapts instead of trusting a
  fabricated answer.

Threading: the exec runs on a daemon worker thread (the caller joins it with the tool timeout);
driver operations marshal onto the driver thread as usual, so a stuck exec can only wedge in pure
Python — a timed-out exec leaks its daemon thread (documented, bounded by the call timeout for
anything driver-bound). One known race, accepted and documented: ``BH_AGENT_WORKSPACE`` is a
process-wide env var, set for the exec's duration and restored after; two overlapping in-process
execs for different tasks can cross-assign their scratch dirs (a wrong-but-harmless scratch path,
never wrong browser control).
"""

from __future__ import annotations

import json
import math
import base64
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import weakref
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from browser.driver import BrowserDriver, DriverError

_NO_CDP = (
    "raw cdp() passthrough is not available on a Camoufox-backed session — Camoufox speaks no CDP. "
    "Use the helper functions instead (js / new_tab / goto_url / click_at_xy / type_text / "
    "capture_screenshot / list_tabs / switch_tab …); they cover the documented surface."
)
_NO_EVENTS = (
    "drain_events() is not available on a Camoufox-backed session — there is no CDP event stream. "
    "wait_for_load() / wait_for_element() / wait_for_network_idle() cover the documented waits."
)
_NO_IFRAME = (
    "iframe-targeted evaluation is not available on a Camoufox-backed session — Playwright frames "
    "are not CDP targets. Evaluate inside the frame's document via js() with a frame-scoped "
    "selector strategy instead, or use a CDP-backed browser engine."
)
_NO_RECORDING = "recording helpers are not available on a Camoufox-backed session (no CDP screencast)."
_ILLEGAL_RETURN_RE = re.compile(r"illegal return|return not in function", re.IGNORECASE)
_INTERNAL_SCHEMES = ("chrome://", "chrome-untrusted://", "devtools://", "chrome-extension://", "about:")
_HORSE = "\U0001F434"


@dataclass
class ExecOutcome:
    """The subprocess-shaped result of one in-process exec (mirrors CompletedProcess's use sites)."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class _TabState:
    """Per-session attached-tab state, persisted across execs (the daemon's target_id analogue).

    A shared per-bot browser has tabs from many sessions. ``owned`` is the set this session may
    see/drive; ``current`` is the attached one. Targets never enter ``owned`` unless this session
    created them (or a driver view explicitly adopted a popup), so a sibling session's tabs are
    neither listed nor addressable.
    """

    def __init__(self) -> None:
        self.current: Optional[str] = None
        self.owned: set[str] = set()


_states_lock = threading.Lock()
# driver -> {browser_exec session scope -> _TabState}. Scope is the browser session's stable
# identity, so two sessions sharing one Camoufox engine keep independent current/owned tabs.
_states: weakref.WeakKeyDictionary[BrowserDriver, dict[str, _TabState]] = weakref.WeakKeyDictionary()


def _state_for(driver: BrowserDriver, scope: str) -> _TabState:
    with _states_lock:
        by_scope = _states.get(driver)
        if by_scope is None:
            by_scope = _states[driver] = {}
        state = by_scope.get(scope)
        if state is None:
            state = by_scope[scope] = _TabState()
        return state


def drop_state(driver: BrowserDriver, scope: Optional[str] = None) -> None:
    """Forget one session's tab state (or all of ``driver``'s when ``scope`` is None).

    Called on session teardown; the weak registry would eventually collect it anyway, but a stopped
    session should not hand its stale tab ids to a successor.
    """
    with _states_lock:
        if scope is None:
            _states.pop(driver, None)
            return
        by_scope = _states.get(driver)
        if by_scope is not None:
            by_scope.pop(scope, None)


class _ExecContext:
    def __init__(self, driver: BrowserDriver, state: _TabState, workspace: Optional[str]) -> None:
        self.driver = driver
        self.state = state
        self.workspace = workspace
        self.out = StringIO()
        self.err = StringIO()
        self._mac_modifier: Optional[int] = None  # cached select-all modifier (4=Meta on macOS, else 2)


def _tab_dict(target_id: str, url: str, title: str) -> dict:
    return {"targetId": target_id, "target_id": target_id, "url": url or "", "title": title or ""}


def _helpers(ctx: _ExecContext) -> dict:
    """The harness-compatible helper namespace, every entry a closure over this exec's context."""
    driver, state = ctx.driver, ctx.state

    # ── attach state ─────────────────────────────────────────────────────────

    def _live_targets() -> list:
        """Targets this session owns, never a sibling session's tabs on a shared browser.

        A ``CamoufoxDriverView`` is already scoped to its owned set. A plain driver (unit tests,
        the knob-off ephemeral engine) owns its whole browser, so every target it lists is this
        session's — the historical behavior. That distinction is what keeps a shared per-bot
        browser from leaking tabs between sessions while leaving ephemeral browsers untouched.
        """
        try:
            targets = driver.list_targets()
        except DriverError:
            return []
        if getattr(driver, "scoped_tabs", False):
            for t in targets:
                state.owned.add(t.target_id)
            return [t for t in targets if t.target_id in state.owned]
        # Plain driver: one browser, one session — adopt whatever is open (legacy behavior).
        for t in targets:
            state.owned.add(t.target_id)
        return [t for t in targets if t.target_id in state.owned]

    def _ensure_current() -> Optional[str]:
        """The daemon-startup attach analogue: keep the attached tab while it lives, else adopt the
        first open page, else create one. Returns the current target id.

        A parked dialog short-circuits the verification: every marshalled driver call queues behind
        the dialog-blocked operation, so even ``list_targets`` would hang — yet the frozen page
        guarantees the attached tab still exists, which is all the verification would establish.
        Skipping it is what lets ``page_info()`` reach its dialog branch at all (the harness
        answers the same probe from the daemon's memory, never touching the page either)."""
        try:
            if driver.pending_dialogs():
                return state.current
        except (NotImplementedError, DriverError):
            pass  # a backend without the dialog surface has no parked dialogs to shortcut for
        targets = _live_targets()
        ids = [t.target_id for t in targets]
        if state.current in ids:
            return state.current
        if not targets:
            state.current = driver.create_target("about:blank")
            state.owned.add(state.current)
            return state.current
        driver.attach(targets[0].target_id)
        state.current = targets[0].target_id
        state.owned.add(state.current)
        return state.current

    def _target_id_of(target) -> Optional[str]:
        if isinstance(target, dict):
            return target.get("targetId") or target.get("target_id")
        return target

    # ── javascript ───────────────────────────────────────────────────────────

    def _evaluate(expression: str):
        try:
            return driver.evaluate(expression)
        except DriverError as exc:
            if _ILLEGAL_RETURN_RE.search(str(exc)):
                # Same retry as the harness: expression-style snippets must not be pre-wrapped
                # (wrapping `document.title` would evaluate fine but return undefined).
                return driver.evaluate(f"(function(){{{expression}}})()")
            raise RuntimeError(f"JavaScript evaluation failed: {exc}; "
                               f"expression: {_snippet(expression)}") from exc

    def _snippet(expression: str, limit: int = 160) -> str:
        snippet = expression.strip().replace("\n", "\\n")
        return snippet[:limit - 3] + "..." if len(snippet) > limit else snippet

    def js(expression, target_id=None):
        """Run JS in the attached tab. Iframe-targeted evaluation is a CDP concept — see the error."""
        if target_id is not None:
            raise RuntimeError(_NO_IFRAME)
        return _evaluate(expression)

    # ── navigation / page ────────────────────────────────────────────────────

    def goto_url(url):
        driver.navigate(url)
        return {}

    def page_info():
        """``{url, title, w, h, sx, sy, pw, ph}`` — viewport + scroll + page size. The harness
        contract's dialog branch applies: while a native dialog is parked the page's JS thread is
        frozen — the evaluate below would hang — so, exactly like browser-harness, the answer is
        ``{"dialog": {...}}`` instead. Keys mirror the CDP event shape the harness passes through
        (``defaultPrompt`` camelCase included), plus the ``id`` ``browser_dialog`` answers."""
        try:
            parked = driver.pending_dialogs()
        except (NotImplementedError, DriverError):
            parked = []
        if parked:
            dialog = parked[0]
            return {"dialog": {"id": dialog.dialog_id, "type": dialog.type, "message": dialog.message,
                               "defaultPrompt": dialog.default_prompt}}
        expression = ("JSON.stringify({url:location.href,title:document.title,w:innerWidth,h:innerHeight,"
                      "sx:scrollX,sy:scrollY,pw:document.documentElement.scrollWidth,"
                      "ph:document.documentElement.scrollHeight})")
        return json.loads(_evaluate(expression) or "{}")

    # ── input ────────────────────────────────────────────────────────────────

    def click_at_xy(x, y, button="left", clicks=1):
        driver.click(x, y, button=button, click_count=clicks)

    def type_text(text):
        driver.insert_text(text)

    def press_key(key, modifiers=0):
        driver.press_key(key, modifiers=modifiers)

    def _select_all_modifier() -> int:
        if ctx._mac_modifier is None:
            ua = ""
            try:
                ua = str(driver.evaluate("navigator.userAgent") or "")
            except DriverError:
                pass
            ctx._mac_modifier = 4 if "Mac OS X" in ua or "Macintosh" in ua else 2
        return ctx._mac_modifier

    def fill_input(selector, text, clear_first=True, timeout=0.0):
        """Fill a framework-managed input (React controlled, Vue v-model, Ember tracked): focus,
        select-all + delete, trusted per-key typing, then synthetic input+change events — the
        harness's exact sequence, with the select-all chord going through press_key (no synthetic
        char event is emitted while Ctrl/Meta is held, on either backend)."""
        if timeout > 0:
            if not wait_for_element(selector, timeout=timeout):
                raise RuntimeError(f"fill_input: element not found: {selector!r}")
        focused = js(
            f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
            f"if(!e)return false;e.focus();return true;}})()"
        )
        if not focused:
            raise RuntimeError(f"fill_input: element not found: {selector!r}")
        if clear_first:
            press_key("a", modifiers=_select_all_modifier())
            press_key("Backspace")
        for ch in text:
            press_key(ch)
        js(
            f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
            f"if(!e)return;"
            f"e.dispatchEvent(new Event('input',{{bubbles:true}}));"
            f"e.dispatchEvent(new Event('change',{{bubbles:true}}));}})();"
        )

    def scroll(x, y, dy=-300, dx=0):
        driver.scroll(x, y, dx, dy)

    # ── visual ───────────────────────────────────────────────────────────────

    def capture_screenshot(path=None, full=False, max_dim=None):
        """Save a PNG of the current viewport; returns its path."""
        if path is None:
            base = ctx.workspace or tempfile.gettempdir()
            path = str(Path(base) / "shot.png")
        data = driver.screenshot(fmt="png", full_page=bool(full))
        with open(path, "wb") as fh:
            fh.write(data)
        if max_dim:
            try:
                from PIL import Image
                img = Image.open(path)
                if max(img.size) > max_dim:
                    img.thumbnail((max_dim, max_dim))
                    img.save(path)
            except ImportError:
                pass  # PIL is optional in the harness too; without it the full-size PNG stands
        return path

    # ── tabs ─────────────────────────────────────────────────────────────────

    def list_tabs(include_chrome=True):
        out = []
        for t in _live_targets():
            if t.type != "page":
                continue
            if not include_chrome and t.url.startswith(_INTERNAL_SCHEMES):
                continue
            out.append(_tab_dict(t.target_id, t.url, t.title))
        return out

    def current_tab():
        target_id = _ensure_current()
        for t in _live_targets():
            if t.target_id == target_id:
                return _tab_dict(t.target_id, t.url, t.title)
        raise RuntimeError("the attached tab is gone and no replacement could be attached")

    def _unmark_tab():
        try:
            driver.evaluate(f"if(document.title.startsWith('{_HORSE} '))document.title=document.title.slice(3)")
        except DriverError:
            pass

    def _mark_tab():
        if os.environ.get("BH_TAB_MARKER", "").strip().lower() in {"0", "false", "no", "off"}:
            return
        try:
            driver.evaluate(f"if(!document.title.startsWith('{_HORSE}'))document.title='{_HORSE} '+document.title")
        except DriverError:
            pass

    def _require_owned(target_id) -> str:
        if target_id not in state.owned:
            raise RuntimeError(f"tab {target_id!r} does not belong to this browser session")
        return target_id

    def activate_tab(target):
        target_id = _require_owned(_target_id_of(target))
        driver.activate_target(target_id)
        return target_id

    def switch_tab(target, activate=False):
        """Attach the agent to another tab. Returns an opaque session token (the CDP session id is
        a harness-daemon concept; nothing in the documented surface consumes it).

        On a shared per-bot browser the target must be one of this session's tabs.
        """
        target_id = _target_id_of(target)
        known = {t.target_id for t in _live_targets()}
        if target_id not in known:
            raise RuntimeError(f"switch_tab: no such tab: {target_id!r}")
        _require_owned(target_id)
        _unmark_tab()  # still attached to the previous tab: the unmark evaluates there
        if activate:
            activate_tab(target_id)
        driver.attach(target_id)
        state.current = target_id
        state.owned.add(target_id)
        _mark_tab()
        return f"driver-{target_id}"

    def new_tab(url="about:blank"):
        # The harness's blank-reuse rule, for the same reason: reusing a blank current tab avoids
        # leaking one empty tab per call into the user's browser.
        if url != "about:blank":
            try:
                cur = current_tab()
                cur_url = cur.get("url") or ""
                if (cur_url in ("", "about:blank", "data:text/html,")
                        or cur_url.startswith("about:blank#")
                        or cur_url.startswith(("chrome://newtab", "chrome://new-tab-page",
                                               "edge://newtab", "about:newtab"))):
                    goto_url(url)
                    return cur.get("targetId") or cur.get("target_id")
            except Exception:  # health: allow BLE001, S110 -- reuse is best-effort; falling through is correct
                pass
        target_id = driver.create_target("about:blank")
        driver.attach(target_id)  # create_target already attaches; explicit for backend parity
        state.current = target_id
        state.owned.add(target_id)
        _mark_tab()
        if url != "about:blank":
            goto_url(url)
        return target_id

    def close_tab(target=None):
        """Close a tab (the current one by default). A session can only close its own tab."""
        target_id = _target_id_of(target)
        if target_id is None:
            target_id = current_tab()["targetId"]
        _require_owned(target_id)
        driver.close_target(target_id)
        state.owned.discard(target_id)
        if state.current == target_id:
            state.current = None

    def ensure_real_tab():
        """Switch to a real user tab if the current one is internal or stale."""
        tabs = list_tabs(include_chrome=False)
        if not tabs:
            return None
        try:
            cur = current_tab()
            if cur["url"] and not cur["url"].startswith(_INTERNAL_SCHEMES):
                return cur
        except Exception:  # health: allow BLE001, S110 -- stale attachment is exactly what this heals
            pass
        switch_tab(tabs[0]["targetId"])
        return tabs[0]

    def iframe_target(url_substr):
        raise RuntimeError(_NO_IFRAME)

    # ── waits / utility ──────────────────────────────────────────────────────

    def wait(seconds=1.0):
        time.sleep(seconds)

    def wait_for_load(timeout=15.0):
        """Poll ``document.readyState == 'complete'`` or timeout."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if js("document.readyState") == "complete":
                    return True
            except RuntimeError:
                pass  # mid-navigation the execution context is gone; that IS still loading
            time.sleep(0.3)
        return False

    def wait_for_element(selector, timeout=10.0, visible=False):
        """Poll until querySelector(selector) exists (and is rendered, with visible=True)."""
        if visible:
            check = (
                f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
                f"if(!e)return false;"
                f"if(typeof e.checkVisibility==='function')"
                f"return e.checkVisibility({{checkOpacity:true,checkVisibilityCSS:true}});"
                f"const s=getComputedStyle(e);"
                f"return s.display!=='none'&&s.visibility!=='hidden'&&s.opacity!=='0'}})()"
            )
        else:
            check = f"!!document.querySelector({json.dumps(selector)})"
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if js(check):
                    return True
            except RuntimeError:
                pass  # a mid-navigation page cannot answer yet; the poll continues to its deadline
            time.sleep(0.3)
        return False

    def wait_for_network_idle(timeout=10.0, idle_ms=500):
        """True when the network stayed idle ~500ms. Native on the Playwright backend; the CDP
        driver's honest NotImplementedError propagates unchanged (it has no event stream)."""
        return driver.wait_network_idle(timeout)

    _KC = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, " ": 32,
           "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40}

    def dispatch_key(selector, key="Enter", event="keypress"):
        """Dispatch a DOM KeyboardEvent on the matched element."""
        kc = _KC.get(key, ord(key) if len(key) == 1 else 0)
        js(
            f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(e){{e.focus();"
            f"e.dispatchEvent(new KeyboardEvent({json.dumps(event)},{{key:{json.dumps(key)},"
            f"code:{json.dumps(key)},keyCode:{kc},which:{kc},bubbles:true}}));}}}})()"
        )

    def upload_file(selector, path):
        """Set files on a file input. `path` is an absolute filepath or a list of them."""
        files = [path] if isinstance(path, str) else list(path)
        driver.set_input_files(selector, files)

    def http_get(url, headers=None, timeout=20.0):
        """Pure HTTP — no browser. Use for static pages / APIs."""
        import gzip
        h = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}
        if headers:
            h.update(headers)
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            data = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data.decode()

    # ── honest errors for the unmappable ─────────────────────────────────────

    def cdp(method, session_id=None, _response_timeout=0.0, **params):
        raise RuntimeError(_NO_CDP)

    def drain_events():
        raise RuntimeError(_NO_EVENTS)

    def start_recording(*args, **kwargs):
        raise RuntimeError(_NO_RECORDING)

    def stop_recording(*args, **kwargs):
        raise RuntimeError(_NO_RECORDING)

    def recording_dir(*args, **kwargs):
        raise RuntimeError(_NO_RECORDING)

    return {
        "_ensure_current": _ensure_current,  # popped before exec: the daemon-startup attach analogue
        "js": js, "goto_url": goto_url, "page_info": page_info,
        "click_at_xy": click_at_xy, "type_text": type_text, "press_key": press_key,
        "fill_input": fill_input, "scroll": scroll, "capture_screenshot": capture_screenshot,
        "list_tabs": list_tabs, "current_tab": current_tab, "activate_tab": activate_tab,
        "switch_tab": switch_tab, "new_tab": new_tab, "close_tab": close_tab,
        "ensure_real_tab": ensure_real_tab, "iframe_target": iframe_target,
        "wait": wait, "wait_for_load": wait_for_load, "wait_for_element": wait_for_element,
        "wait_for_network_idle": wait_for_network_idle, "dispatch_key": dispatch_key,
        "upload_file": upload_file, "http_get": http_get,
        "cdp": cdp, "drain_events": drain_events,
        "start_recording": start_recording, "stop_recording": stop_recording,
        "recording_dir": recording_dir,
    }


def _namespace(ctx: _ExecContext) -> dict:
    """Fresh exec globals for one call: helpers, the harness's leaked pre-imports, and a print
    that writes into the captured streams."""
    def capture_print(*args, sep=" ", end="\n", file=None, flush=False):
        target = ctx.err if file is sys.stderr else ctx.out
        if file not in (None, sys.stdout, sys.stderr):
            target = file  # an explicit file object the model opened itself is honored as-is
        target.write(sep.join(str(a) for a in args) + end)

    ns: dict[str, Any] = {
        "__builtins__": __builtins__,
        "print": capture_print,
        "json": json, "os": os, "sys": sys, "time": time, "math": math, "base64": base64,
        "urllib": urllib, "Path": Path, "urlparse": urlparse,
    }
    ns.update(_helpers(ctx))
    try:
        from browser.eyes import build_eyes_helpers
        ns.update(build_eyes_helpers(
            ctx.driver,
            workspace=ctx.workspace,
            ensure_current=ns.get("_ensure_current"),
            print_fn=capture_print,
        ))
    except Exception:
        pass
    _inject_agent_helpers(ns, ctx.workspace)
    return ns


def _inject_agent_helpers(ns: dict, workspace: Optional[str]) -> None:
    """``agent_helpers.py`` in the workspace is auto-imported into every call (the harness's
    documented workspace extensibility); public names land in the exec globals."""
    if not workspace:
        return
    candidate = Path(workspace) / "agent_helpers.py"
    if not candidate.exists():
        return
    import importlib.util
    spec = importlib.util.spec_from_file_location("browser_driver_agent_helpers", candidate)
    if not spec or not spec.loader:
        return
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:  # health: allow BLE001 -- a broken helper file must not kill the exec's namespace
        return
    for name, value in vars(module).items():
        if not name.startswith("_"):
            ns[name] = value


def _exec_worker(ctx: _ExecContext, code: str) -> None:
    namespace = _namespace(ctx)
    ensure_current = namespace.pop("_ensure_current")
    try:
        ensure_current()  # like the harness daemon's startup attach: code always starts on a live tab
        exec(compile(code, "<browser_exec>", "exec"), namespace)
    except SystemExit as exc:  # model code calling sys.exit() ends the exec, never the process
        if exc.code not in (None, 0):
            ctx.err.write(f"SystemExit: {exc.code}\n")
            raise _ExecFailed from exc
    except BaseException:  # health: allow BLE001 -- any model-code failure is stderr+exit 1, never process-level
        ctx.err.write(traceback.format_exc())
        raise _ExecFailed


class _ExecFailed(Exception):
    pass


def run_exec(driver: BrowserDriver, code: str, *, workspace: Optional[str] = None,
             timeout_s: float = 300.0, session_scope: str = "default") -> ExecOutcome:
    """Run harness-style ``code`` in-process over ``driver``; returns the subprocess-shaped outcome.

    ``session_scope`` is the browser session's stable identity (the browser_exec cache key). It
    selects the per-session tab state so sessions sharing one per-bot browser see and drive only
    their own tabs. The exec runs on a daemon worker thread so the tool timeout can fire without
    killing anything driver-bound: driver operations carry their own timeouts, and a pure-Python
    wedge leaks only the daemon thread (the browser stays consistent because every driver call is
    serialized).
    """
    state = _state_for(driver, session_scope)
    ctx = _ExecContext(driver, state, workspace)
    previous_workspace = os.environ.get("BH_AGENT_WORKSPACE")
    if workspace:
        os.environ["BH_AGENT_WORKSPACE"] = workspace
    outcome = {"failed": False}
    try:
        def run() -> None:
            try:
                _exec_worker(ctx, code)
            except _ExecFailed:
                outcome["failed"] = True
            except BaseException:  # health: allow BLE001 -- harness-level failures are stderr+exit 1
                ctx.err.write(traceback.format_exc())
                outcome["failed"] = True

        from agent.memory_provider import spawn_context_thread  # health: allow PLC0415 -- heavy module; the exec path is the only consumer here
        worker = spawn_context_thread(run, name="browser-driver-exec", daemon=True)
        worker.start()
        worker.join(timeout=max(1.0, timeout_s))
        if worker.is_alive():
            return ExecOutcome(returncode=1, stdout=ctx.out.getvalue(),
                               stderr=ctx.err.getvalue(), timed_out=True)
        return ExecOutcome(returncode=1 if outcome["failed"] else 0,
                           stdout=ctx.out.getvalue(), stderr=ctx.err.getvalue())
    finally:
        if workspace:
            if previous_workspace is None:
                os.environ.pop("BH_AGENT_WORKSPACE", None)
            else:
                os.environ["BH_AGENT_WORKSPACE"] = previous_workspace
