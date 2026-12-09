"""Translate Hermes `hermes-app-widgets` payloads and `::widget` directives into
themed `--frange-*` `ui-spec` live cards, plus parse ` ```ui-spec ` / ` ```widget ` blocks.
"""

from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path
from typing import Any

WIDGET_ID_RE = re.compile(r"^w_[A-Za-z0-9]{6,40}$")
WIDGET_ID_EXTRACT_RE = re.compile(r"\bw_[A-Za-z0-9]{6,40}\b")
WIDGET_DIRECTIVE_RE = re.compile(r'^\s{0,3}::widget(?:\{([^}]*)\})?[ \t]*\r?$')
WIDGET_ATTR_ID_RE = re.compile(r'\bid\s*=\s*"(w_[A-Za-z0-9]{6,40})"')
FENCE_OPEN_RE = re.compile(r'^\s{0,3}```(ui-spec|widget)[ \t]*\r?$')
FENCE_CLOSE_RE = re.compile(r'^\s{0,3}```[ \t]*\r?$')

KNOWN_WIDGET_TYPES = frozenset({
    "metric", "meter", "chart", "calendar", "verdict", "scoreboard", "list",
    "checklist", "table", "details", "outline", "diff", "timeline", "agenda",
    "entity", "media", "code", "sources", "weather", "route", "pass", "status",
    "steps", "alert", "choice", "form", "approval", "receipt", "control",
    "summary", "guide", "compare", "handoff", "flashcard", "stack",
})

WIDGET_CSS = (
    "*{box-sizing:border-box}"
    "body{margin:0;padding:12px;background:var(--frange-bg);color:var(--frange-text);"
    "font:13.5px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}"
    ".w-card{background:var(--frange-raised);border:1px solid var(--frange-border);"
    "border-radius:var(--frange-radius,10px);padding:14px;display:flex;flex-direction:column;gap:12px}"
    ".w-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}"
    ".w-kicker{font-size:10.5px;letter-spacing:.08em;color:var(--frange-dim);font-weight:600}"
    ".w-title{font-size:15.5px;font-weight:650;color:var(--frange-bright);margin-top:2px}"
    ".w-sub{font-size:12.5px;color:var(--frange-dim);margin-top:2px}"
    ".w-badge,.w-pill{font-size:11px;padding:3px 8px;border-radius:999px;border:1px solid var(--frange-border);"
    "color:var(--frange-bright);white-space:nowrap}"
    ".kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:10px}"
    ".kpi{background:var(--frange-bg);border:1px solid var(--frange-border);border-radius:8px;padding:10px 12px}"
    ".kpi-label{font-size:11.5px;color:var(--frange-dim)}"
    ".kpi-val{font-size:20px;font-weight:700;color:var(--frange-bright);margin-top:3px;font-variant-numeric:tabular-nums}"
    ".kpi-note,.muted{font-size:11.5px;color:var(--frange-dim);margin-top:3px}"
    ".delta{font-size:12px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}"
    ".delta-good{color:#4ade80}.delta-bad{color:#f87171}.delta-neutral{color:var(--frange-dim)}"
    ".stack-gap{display:flex;flex-direction:column;gap:8px}"
    ".tbl-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:12.5px}"
    "th,td{text-align:left;padding:7px 9px;border-bottom:1px solid var(--frange-border)}"
    "th{color:var(--frange-dim);font-weight:600;font-size:11.5px}"
    ".list-row,.list-btn{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:8px;"
    "background:var(--frange-bg);border:1px solid var(--frange-border);width:100%;text-align:left;color:var(--frange-text)}"
    ".list-btn{cursor:pointer;min-height:38px}.list-btn:hover{border-color:var(--frange-accent)}"
    ".btn-row{display:flex;flex-wrap:wrap;gap:8px;margin-top:4px}"
    ".act-btn{min-height:36px;padding:0 14px;border-radius:8px;border:1px solid var(--frange-border);"
    "background:var(--frange-bg);color:var(--frange-bright);font:inherit;font-weight:550;cursor:pointer}"
    ".act-btn.primary{background:var(--frange-accent);color:#000;border-color:transparent}"
    ".body-copy{font-size:13.5px;color:var(--frange-text);white-space:pre-wrap}"
    ".w-foot{font-size:11.5px;color:var(--frange-dim);border-top:1px solid var(--frange-border);padding-top:8px}"
)


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def extract_widget_id(text: str) -> str | None:
    m = WIDGET_ID_EXTRACT_RE.search(text or "")
    return m.group(0) if m else None


def widgets_root_dir() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root()) / "widgets"
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
        root = home.parent.parent if home.parent.name == "profiles" else home
        return root / "widgets"


def load_stored_widget(widget_id: str, widgets_dir: Path | None = None) -> dict[str, Any] | None:
    if not WIDGET_ID_RE.match(widget_id or ""):
        return None
    path = (widgets_dir or widgets_root_dir()) / f"{widget_id}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        revs = raw.get("revisions")
        latest = revs[-1] if isinstance(revs, list) and revs and isinstance(revs[-1], dict) else raw
        out = dict(latest)
        out.setdefault("id", raw.get("id") or widget_id)
        out.setdefault("rev", len(revs) if isinstance(revs, list) and revs else 1)
        out.setdefault("type", raw.get("type"))
        return out
    except Exception:
        return None


def _fmt_value(val: Any) -> str:
    if val is None:
        return "—"
    if not isinstance(val, dict):
        return str(val)
    inner = val.get("value")
    if inner is None:
        return str(val.get("text") or val.get("label") or "—")
    fmt = str(val.get("format") or "")
    unit = str(val.get("unit") or "")
    currency = str(val.get("currency") or "USD")
    try:
        num = float(inner)
        if fmt == "currency":
            sym = "$" if currency == "USD" else f"{currency} "
            return f"{sym}{num:,.0f}" if num.is_integer() else f"{sym}{num:,.2f}"
        if fmt in ("percent", "percentage"):
            pct = num * 100.0 if abs(num) <= 1.5 else num
            return f"{pct:.0f}%" if pct.is_integer() else f"{pct:.1f}%"
        if fmt == "number":
            s = f"{num:,.0f}" if num.is_integer() else f"{num:,.2f}"
            return f"{s} {unit}".strip()
        return f"{inner} {unit}".strip()
    except (TypeError, ValueError):
        return f"{inner} {unit}".strip()


def _fmt_delta(delta: Any) -> str:
    if not isinstance(delta, dict):
        return ""
    raw = delta.get("value")
    period = str(delta.get("period") or "")
    text = ""
    cls = "delta-neutral"
    if isinstance(raw, (int, float)):
        sign = "+" if raw > 0 else ""
        if abs(raw) <= 1.5 and delta.get("format") != "number" and not delta.get("currency"):
            text = f"{sign}{raw * 100:.1f}%"
        else:
            text = f"{sign}{raw}"
        good_dir = delta.get("good")
        if good_dir == "up":
            cls = "delta-good" if raw >= 0 else "delta-bad"
        elif good_dir == "down":
            cls = "delta-good" if raw <= 0 else "delta-bad"
    elif isinstance(delta.get("text"), str):
        text = delta["text"]
    suffix = f' <span class="muted">{_esc(period)}</span>' if period else ""
    return f'<div class="delta {cls}">{_esc(text)}{suffix}</div>'


def render_widget_card(payload: dict[str, Any]) -> dict[str, Any]:
    """Convert a Hermes widget payload dict into an Interfrange `UiSpecContent` dict."""
    revs = payload.get("revisions")
    w = dict(revs[-1]) if isinstance(revs, list) and revs and isinstance(revs[-1], dict) else dict(payload)
    w.setdefault("id", payload.get("id"))
    wtype = str(w.get("type") or "summary").lower()
    title = str(w.get("title") or "")
    subtitle = str(w.get("subtitle") or w.get("summary") or "")
    badge = str(w.get("state") or w.get("status") or w.get("severity") or "")
    as_of = str(w.get("as_of") or "")
    kicker = f"{wtype.upper()} · {as_of}" if as_of else wtype.upper()

    head = (
        '<div class="w-head"><div class="w-titles">'
        f'<div class="w-kicker">{_esc(kicker)}</div>'
        + (f'<div class="w-title">{_esc(title)}</div>' if title else "")
        + (f'<div class="w-sub">{_esc(subtitle)}</div>' if subtitle else "")
        + "</div>"
        + (f'<span class="w-badge">{_esc(badge)}</span>' if badge else "")
        + "</div>"
    )

    body = ""
    height = 220
    items = w.get("items") if isinstance(w.get("items"), list) else []
    if wtype in ("metric", "scoreboard") and items:
        cards = []
        for it in items:
            row = it if isinstance(it, dict) else {"label": str(it)}
            note = f'<div class="kpi-note">{_esc(row.get("note"))}</div>' if row.get("note") else ""
            cards.append(
                '<div class="kpi">'
                f'<div class="kpi-label">{_esc(row.get("label") or row.get("name") or "")}</div>'
                f'<div class="kpi-val">{_esc(_fmt_value(row.get("value")))}</div>'
                f'{_fmt_delta(row.get("delta"))}{note}</div>'
            )
        body = f'<div class="kpi-grid">{"".join(cards)}</div>'
        height = min(420, 130 + ((len(items) + 1) // 2) * 86)
    elif wtype in ("table", "compare") and isinstance(w.get("rows"), list):
        cols = w.get("columns") if isinstance(w.get("columns"), list) else []
        col_defs = [{"key": c, "label": c} if isinstance(c, str) else c for c in cols if isinstance(c, (str, dict))]
        th = "".join(f"<th>{_esc(c.get('label') or c.get('key') or '')}</th>" for c in col_defs)
        trs = []
        for r in w["rows"]:
            if isinstance(r, list):
                trs.append("<tr>" + "".join(f"<td>{_esc(_fmt_value(cell))}</td>" for cell in r) + "</tr>")
            elif isinstance(r, dict):
                keys = [str(c.get("key") or c.get("label") or "") for c in col_defs] or list(r.keys())
                trs.append("<tr>" + "".join(f"<td>{_esc(_fmt_value(r.get(k)))}</td>" for k in keys) + "</tr>")
        body = f'<div class="tbl-wrap"><table>' + (f"<thead><tr>{th}</tr></thead>" if th else "") + f'<tbody>{"".join(trs)}</tbody></table></div>'
        height = min(480, 130 + len(w["rows"]) * 38)
    else:
        copy_text = str(w.get("body") or w.get("message") or w.get("fallback_text") or "")
        rows_html = []
        for it in items:
            row = it if isinstance(it, dict) else {"label": str(it)}
            lbl = row.get("label") or row.get("title") or row.get("name") or row.get("text") or ""
            det = row.get("detail") or row.get("note") or (_fmt_value(row.get("value")) if "value" in row else "")
            rows_html.append(
                f'<div class="list-row"><div class="list-main"><div class="list-title">{_esc(lbl)}</div>'
                + (f'<div class="muted">{_esc(det)}</div>' if det else "")
                + "</div></div>"
            )
        body = (f'<div class="body-copy">{_esc(copy_text)}</div>' if copy_text else "") + (
            f'<div class="stack-gap">{"".join(rows_html)}</div>' if rows_html else ""
        )
        height = min(480, 150 + len(rows_html) * 44)

    note = str(w.get("note") or w.get("footer") or "")
    foot = f'<div class="w-foot">{_esc(note)}</div>' if note else ""
    return {
        "status": "ready",
        "initialHeight": height,
        "css": WIDGET_CSS,
        "html": f'<div class="w-card">{head}{body}{foot}</div>',
    }


def split_cards_and_text(
    text: str,
    *,
    fallback_widget_id: str | None = None,
    widgets_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Split assistant markdown into ordered ``text`` and ``activity`` pieces for Interfrange."""
    pieces: list[dict[str, Any]] = []
    plain: list[str] = []
    lines = (text or "").splitlines(keepends=True)
    i = 0
    card_index = 0

    def flush_plain() -> None:
        if plain:
            pieces.append({"kind": "text", "text": "".join(plain)})
            plain.clear()

    while i < len(lines):
        line = lines[i]
        m_dir = WIDGET_DIRECTIVE_RE.match(line.rstrip("\r\n"))
        if m_dir:
            attrs = m_dir.group(1) or ""
            id_m = WIDGET_ATTR_ID_RE.search(attrs)
            wid = id_m.group(1) if id_m else fallback_widget_id
            payload = load_stored_widget(wid, widgets_dir) if wid else None
            if payload is not None:
                flush_plain()
                card_index += 1
                pieces.append({"kind": "activity", "index": card_index, "content": render_widget_card(payload)})
                i += 1
                continue
        m_open = FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if m_open:
            body_lines: list[str] = []
            j = i + 1
            closed = False
            while j < len(lines):
                if FENCE_CLOSE_RE.match(lines[j].rstrip("\r\n")):
                    closed = True
                    break
                body_lines.append(lines[j])
                j += 1
            if closed:
                raw_body = "".join(body_lines).strip()
                try:
                    spec = json.loads(raw_body)
                except Exception:
                    spec = None
                if isinstance(spec, dict):
                    flush_plain()
                    card_index += 1
                    if spec.get("html") or spec.get("css"):
                        content: dict[str, Any] = {"status": "ready"}
                        for k in ("initialHeight", "placeholderMessages", "css", "html", "jsFunctions", "jsExpressions"):
                            if spec.get(k) is not None:
                                content[k] = spec[k]
                        pieces.append({"kind": "activity", "index": card_index, "content": content})
                    elif isinstance(spec.get("type"), str) and spec["type"].lower() in KNOWN_WIDGET_TYPES:
                        pieces.append({"kind": "activity", "index": card_index, "content": render_widget_card(spec)})
                    else:
                        pieces.append({"kind": "activity", "index": card_index, "content": {"status": "error", "error": "The card had nothing to show."}})
                    i = j + 1
                    continue
        plain.append(line)
        i += 1

    flush_plain()
    return pieces
