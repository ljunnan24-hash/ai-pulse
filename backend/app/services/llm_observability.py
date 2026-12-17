"""PostHog AI Observability helpers for the app's OpenAI-compatible chat-completions calls.

The app calls the provider over raw httpx (no vendor SDK), so generations are captured manually
as ``$ai_generation`` events. Capture is fire-and-forget (the SDK queues in the background) and
never raises into the LLM call path.
"""

from __future__ import annotations

import atexit
import logging
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional

from app.config import get_settings

logger = logging.getLogger("uvicorn.error")

# One session per process run: the app has no conversation concept (digest/translation jobs).
_SESSION_ID = f"ai-pulse-{uuid.uuid4()}"

_shared_client: Any = None
_own_client: Any = None
_own_client_attempted = False
_current_trace_id: ContextVar[Optional[str]] = ContextVar("llm_trace_id", default=None)


def set_shared_client(client: Any) -> None:
    """Reuse the PostHog client the FastAPI app already built (see app/main.py)."""
    global _shared_client
    _shared_client = client


def _get_client() -> Any:
    """Shared app client if registered, else a lazily built one for jobs/scripts outside ASGI."""
    global _own_client, _own_client_attempted
    if _shared_client is not None:
        return _shared_client
    if _own_client_attempted:
        return _own_client
    _own_client_attempted = True
    settings = get_settings()
    token = (settings.posthog_project_token or "").strip()
    if not token:
        return None
    try:
        from posthog import Posthog

        _own_client = Posthog(token, host=settings.posthog_host, privacy_mode=False)
        atexit.register(_own_client.shutdown)
    except Exception:
        logger.debug("posthog client init failed for AI observability", exc_info=True)
        _own_client = None
    return _own_client


@contextmanager
def llm_trace(name: str) -> Iterator[str]:  # noqa: ARG001 - name documents the pipeline at the call site
    """Group every LLM call made inside the block into one trace (one pipeline run)."""
    trace_id = str(uuid.uuid4())
    trace_token = _current_trace_id.set(trace_id)
    try:
        yield trace_id
    finally:
        _current_trace_id.reset(trace_token)


def new_trace_id() -> str:
    """Trace id for a standalone call: the enclosing llm_trace(), else a fresh one."""
    return _current_trace_id.get() or str(uuid.uuid4())


def capture_generation(
    *,
    span_name: str,
    trace_id: str,
    model: str,
    base_url: str,
    messages: list[dict[str, Any]],
    payload: dict[str, Any],
    response: dict[str, Any] | None,
    latency_s: float,
    error: BaseException | None = None,
    http_status: int | None = None,
) -> None:
    """Send one ``$ai_generation`` event. No-op when PostHog is unconfigured; never raises."""
    try:
        client = _get_client()
        if client is None:
            return
        usage = (response or {}).get("usage") or {}
        props: dict[str, Any] = {
            "$ai_trace_id": trace_id,
            "$ai_session_id": _SESSION_ID,
            "$ai_span_name": span_name,
            "$ai_model": (response or {}).get("model") or model,
            "$ai_provider": _provider_from_base_url(base_url),
            "$ai_base_url": base_url,
            "$ai_request_url": f"{base_url.rstrip('/')}/chat/completions",
            "$ai_input": messages,
            "$ai_latency": round(latency_s, 4),
            "$ai_stream": False,
        }
        if payload.get("temperature") is not None:
            props["$ai_temperature"] = payload["temperature"]
        if payload.get("max_tokens"):
            props["$ai_max_tokens"] = payload["max_tokens"]
        if http_status is not None:
            props["$ai_http_status"] = http_status
        if response is not None:
            choices = response.get("choices") or []
            props["$ai_output_choices"] = [
                {
                    "role": (c.get("message") or {}).get("role", "assistant"),
                    "content": (c.get("message") or {}).get("content"),
                }
                for c in choices
                if isinstance(c, dict)
            ]
            if usage.get("prompt_tokens") is not None:
                props["$ai_input_tokens"] = usage.get("prompt_tokens")
            if usage.get("completion_tokens") is not None:
                props["$ai_output_tokens"] = usage.get("completion_tokens")
            if choices and isinstance(choices[0], dict) and choices[0].get("finish_reason"):
                props["$ai_stop_reason"] = choices[0]["finish_reason"]
        if error is not None:
            props["$ai_is_error"] = True
            props["$ai_error"] = f"{type(error).__name__}: {error}"[:1000]
        client.capture_ai("$ai_generation", properties=props)
    except Exception:
        logger.debug("posthog AI generation capture failed", exc_info=True)


def _provider_from_base_url(base_url: str) -> str:
    """The app talks to any OpenAI-compatible host; report the real provider for pricing."""
    b = (base_url or "").lower()
    for needle, name in (
        ("api.deepseek.com", "deepseek"),
        ("api.openai.com", "openai"),
        ("volces.com", "volcengine"),
        ("dashscope", "alibaba"),
        ("moonshot", "moonshot"),
        ("bigmodel.cn", "zhipu"),
        ("openrouter.ai", "openrouter"),
        ("groq.com", "groq"),
        ("together.xyz", "together"),
        ("localhost", "ollama"),
        ("127.0.0.1", "ollama"),
    ):
        if needle in b:
            return name
    return "openai"
