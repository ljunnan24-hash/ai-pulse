"""Thin, failure-safe wrapper around the shared PostHog client attached to app.state."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request

logger = logging.getLogger("uvicorn.error")


def capture_event(request: Request, event: str, properties: dict[str, Any] | None = None) -> None:
    """Capture an event using the request-scoped context (identity set by middleware/identify_context).

    No-op when PostHog is not configured; never raises into the app's own work.
    """
    client = getattr(request.app.state, "posthog", None)
    if client is None:
        return
    try:
        client.capture(event, properties=properties or {})
    except Exception:
        logger.debug("posthog capture failed for %s", event, exc_info=True)
