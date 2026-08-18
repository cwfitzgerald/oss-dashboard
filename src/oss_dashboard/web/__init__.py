"""Web server: server-rendered HTML, SSE updates, no build step."""

from __future__ import annotations

from .app import create_app

__all__ = ["create_app"]
