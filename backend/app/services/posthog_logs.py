"""PostHog log capture (OpenTelemetry OTLP) for lines written through ``ph_logger`` only.

A dedicated logger carries the exporter handler. It is not attached to the root logger or to any
existing logger, so the app's other logs are NOT exported. To also export the app's existing logs,
add one line where the handler is built: ``logging.getLogger().addHandler(handler)``.

Missing configuration or missing OpenTelemetry packages never break the app: the logger simply
stays a plain local logger.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

PH_LOGGER_NAME = "aipulse.posthog_logs"

ph_logger = logging.getLogger(PH_LOGGER_NAME)
ph_logger.setLevel(logging.INFO)
# Keep these lines out of root-level handlers so nothing is exported or printed twice.
ph_logger.propagate = False

_logger_provider: Optional[Any] = None
_configured = False


def setup_posthog_logs(token: str, host: str, service_name: str = "ai-pulse-api") -> bool:
    """Attach the OTLP exporter to ``ph_logger``. Idempotent, non-blocking, never raises."""
    global _logger_provider, _configured
    if _configured:
        return _logger_provider is not None
    _configured = True

    token = (token or "").strip()
    if not token:
        return False
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        provider = LoggerProvider(resource=Resource.create({"service.name": service_name}))
        exporter = OTLPLogExporter(
            endpoint=f"{(host or '').rstrip('/')}/i/v1/logs",
            headers={"Authorization": f"Bearer {token}"},
        )
        # Batch processor exports on a background thread; startup never waits on delivery.
        provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        handler = LoggingHandler(level=logging.INFO, logger_provider=provider)
        ph_logger.addHandler(handler)
        _logger_provider = provider
        return True
    except Exception as exc:  # missing packages or bad config must not stop the app
        logging.getLogger("uvicorn.error").warning("PostHog log export disabled: %s", exc)
        return False


def shutdown_posthog_logs() -> None:
    """Flush queued log records at shutdown. Never raises."""
    provider = _logger_provider
    if provider is None:
        return
    try:
        provider.shutdown()
    except Exception:
        pass
