from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from app.config import get_settings
from app.services.llm_observability import capture_generation, new_trace_id

logger = logging.getLogger("uvicorn.error")

_JSON_RETRY_HINT = (
    "\n\n【重要】上一次输出不是合法 JSON（可能被截断，或字符串内双引号未转义）。"
    "请只输出一个完整、可被 json.loads 解析的 JSON 对象；不要 markdown 围栏；"
    "所有字符串里的双引号必须写成 \\\"。"
)


def _extract_json_block(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    raw = (m.group(1) if m else text).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(raw[start : end + 1])
        raise


class LlmJsonClient:
    """
    Thin wrapper over an OpenAI-compatible chat completions endpoint.
    Enforces JSON-only output.
    """

    def __init__(self) -> None:
        self.settings = get_settings()

    def is_configured(self) -> bool:
        return bool(self.settings.effective_llm_api_key and self.settings.effective_llm_model)

    @property
    def model_name(self) -> str:
        return self.settings.effective_llm_model

    def complete_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.2,
        timeout_s: float = 120.0,
        max_tokens: int | None = None,
        json_retries: int = 2,
    ) -> dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError(
                "LLM not configured: set LLM_API_KEY and LLM_MODEL, "
                "or legacy DOUBAO_API_KEY and DOUBAO_MODEL."
            )

        url = f"{self.settings.effective_llm_api_base.rstrip('/')}/chat/completions"
        mt = max_tokens
        if mt is None:
            mt = int(getattr(self.settings, "effective_llm_max_tokens", 0) or 0)

        last_decode_error: json.JSONDecodeError | None = None
        user_round = user
        # One trace per complete_json call (or per enclosing llm_trace pipeline run).
        trace_id = new_trace_id()
        api_base = self.settings.effective_llm_api_base
        for attempt in range(max(0, int(json_retries)) + 1):
            payload: dict[str, Any] = {
                "model": self.settings.effective_llm_model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_round},
                ],
                "temperature": float(temperature),
            }
            if mt > 0:
                payload["max_tokens"] = mt
            if "api.deepseek.com" in self.settings.effective_llm_api_base.lower():
                # DeepSeek V4 defaults to thinking mode. Structured extraction is
                # faster and more reliable without hidden reasoning, and its JSON
                # mode prevents the malformed/truncated objects seen in cron logs.
                payload["thinking"] = {"type": "disabled"}
                payload["response_format"] = {"type": "json_object"}

            headers = {
                "Authorization": f"Bearer {self.settings.effective_llm_api_key}",
                "Content-Type": "application/json",
            }
            data: dict[str, Any] | None = None
            for http_try in range(3):
                t0 = time.monotonic()
                try:
                    with httpx.Client(timeout=timeout_s) as client:
                        r = client.post(url, headers=headers, json=payload)
                    r.raise_for_status()
                    data = r.json()
                    capture_generation(
                        span_name="llm_complete_json",
                        trace_id=trace_id,
                        model=self.settings.effective_llm_model,
                        base_url=api_base,
                        messages=payload["messages"],
                        payload=payload,
                        response=data,
                        latency_s=time.monotonic() - t0,
                        http_status=r.status_code,
                    )
                    break
                except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
                    capture_generation(
                        span_name="llm_complete_json",
                        trace_id=trace_id,
                        model=self.settings.effective_llm_model,
                        base_url=api_base,
                        messages=payload["messages"],
                        payload=payload,
                        response=None,
                        latency_s=time.monotonic() - t0,
                        error=exc,
                    )
                    if http_try == 2:
                        raise
                    logger.warning(
                        "LLM HTTP transient error (%s), retry %s/3 after backoff",
                        type(exc).__name__,
                        http_try + 1,
                    )
                    time.sleep(2 * (http_try + 1))
                except httpx.HTTPStatusError as exc:
                    capture_generation(
                        span_name="llm_complete_json",
                        trace_id=trace_id,
                        model=self.settings.effective_llm_model,
                        base_url=api_base,
                        messages=payload["messages"],
                        payload=payload,
                        response=None,
                        latency_s=time.monotonic() - t0,
                        error=exc,
                        http_status=exc.response.status_code,
                    )
                    raise
            assert data is not None

            content = data["choices"][0]["message"]["content"]
            try:
                return _extract_json_block(content)
            except json.JSONDecodeError as exc:
                last_decode_error = exc
                if attempt >= int(json_retries):
                    break
                logger.warning(
                    "LLM JSON parse failed (attempt %s/%s): %s",
                    attempt + 1,
                    int(json_retries) + 1,
                    exc,
                )
                user_round = user + _JSON_RETRY_HINT
                # 重试时略降温度，减少胡编结构
                temperature = min(float(temperature), 0.15)

        assert last_decode_error is not None
        raise last_decode_error
