"""Native Interfrange (Frange) companion HTTP + SSE + AG-UI gateway package.

Lives in its own directory under ``tui_gateway/frange/`` with a minimal lifecycle
hook in ``gateway/run_runtime_listener.py`` and ``gateway/run_runtime.py`` so
upstream Hermes releases merge cleanly without conflicts.
"""

from __future__ import annotations

from .app import FrangeAPIHandle, create_frange_app, start_frange_listener, stop_frange_listener

__all__ = [
    "FrangeAPIHandle",
    "create_frange_app",
    "start_frange_listener",
    "stop_frange_listener",
]
