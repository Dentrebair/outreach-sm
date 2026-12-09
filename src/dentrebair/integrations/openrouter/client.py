"""OpenRouter chat-completions client.

Verified against OpenRouter docs (2026-11):
  * POST https://openrouter.ai/api/v1/chat/completions, Bearer auth.
  * Structured output: response_format = {"type": "json_schema", "json_schema": {"name", "strict", "schema"}}.
  * provider preferences: {"require_parameters": true, "data_collection": "deny"}.
  * Every response carries `usage` (prompt_tokens, completion_tokens, cost); `usage: {include: true}`
    is deprecated and not sent.
  * GET /api/v1/models lists models with `pricing` (USD per token, as strings) and `supported_parameters`.
Models do not get web access from this client; research tools are separate.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx

BASE_URL = "https://openrouter.ai/api/v1"
RETRYABLE = {408, 429, 500, 502, 503, 504}


class OpenRouterError(Exception):
    def __init__(self, status: int | None, message: str, retryable: bool):
        self.status, self.retryable, self.detail = status, retryable, message
        super().__init__(f"OpenRouter error {status}: {message}")

    @property
    def schema_too_complex(self) -> bool:
        d = self.detail.lower()
        return self.status == 400 and ("grammar is too large" in d or "schema is too complex" in d)


def _error_text(err: dict) -> str:
    """OpenRouter wraps provider errors; the useful reason is in metadata.raw."""
    msg = str(err.get("message", ""))
    raw = (err.get("metadata") or {}).get("raw")
    if raw:
        try:
            import json as _json
            inner = _json.loads(raw)
            raw = (inner.get("error") or {}).get("message") or raw
        except (ValueError, AttributeError):
            pass
        msg = f"{msg}: {str(raw)[:400]}"
    source = (err.get("metadata") or {}).get("limit_source")
    if source:
        msg = f"{msg} [limit_source={source}]"
    return msg


@dataclass
class ChatResult:
    content: str
    model: str
    generation_id: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: float | None
    latency_ms: int
    finish_reason: str | None
    raw_usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelInfo:
    id: str
    prompt_price: float          # USD per token
    completion_price: float
    context_length: int | None
    supported_parameters: list[str]

    @property
    def supports_structured_output(self) -> bool:
        return "structured_outputs" in self.supported_parameters or "response_format" in self.supported_parameters


class DeadlineExceeded(Exception):
    pass


class OpenRouterClient:
    def __init__(self, api_key: str, *, app_url: str | None = None, app_title: str | None = None,
                 timeout_s: float = 120.0, max_retries: int = 2, transport: httpx.BaseTransport | None = None,
                 deadline_s: float = 300.0):
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if app_url:
            headers["HTTP-Referer"] = app_url
        if app_title:
            headers["X-Title"] = app_title
        self._http = httpx.Client(base_url=BASE_URL, headers=headers, timeout=timeout_s, transport=transport)
        self._max_retries = max_retries
        # `timeout_s` restarts whenever bytes arrive, and OpenRouter sends keep-alive bytes while a model works, so a
        # call could run for many minutes (13 in the 2026-12-09 pilot). `deadline_s` bounds one request end to end.
        self._deadline_s = deadline_s
        self._models: dict[str, ModelInfo] | None = None

    def chat(self, *, model: str, messages: list[dict[str, str]], max_tokens: int, temperature: float | None = None,
             json_schema: dict[str, Any] | None = None, schema_name: str = "output", strict: bool = False,
             provider: dict[str, Any] | None = None, reasoning: dict[str, Any] | None = None) -> ChatResult:
        body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": max_tokens}
        if reasoning:
            body["reasoning"] = reasoning       # e.g. {"effort": "low"}; reasoning tokens count against max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        if json_schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": schema_name, "strict": strict, "schema": json_schema}}
        if provider:
            body["provider"] = provider
        last: OpenRouterError | None = None
        for attempt in range(self._max_retries + 1):
            started = time.monotonic()
            try:
                resp = self._post(body, started + self._deadline_s)
            except DeadlineExceeded as exc:
                last = OpenRouterError(None, str(exc), False)       # not retried here: the gateway moves to the next model
            except httpx.TimeoutException as exc:
                last = OpenRouterError(None, f"timeout: {exc}", True)
            except httpx.HTTPError as exc:
                last = OpenRouterError(None, f"transport: {exc}", True)
            else:
                latency = int((time.monotonic() - started) * 1000)
                if resp.status_code == 200:
                    data = resp.json()
                    if "error" in data and not data.get("choices"):
                        err = data["error"]
                        last = OpenRouterError(err.get("code"), _error_text(err), err.get("code") in RETRYABLE)
                    else:
                        return self._parse(data, latency)
                else:
                    msg = resp.text[:500]
                    try:
                        msg = _error_text(resp.json().get("error", {})) or msg
                    except ValueError:
                        pass
                    last = OpenRouterError(resp.status_code, msg, resp.status_code in RETRYABLE)
            if not last.retryable or attempt == self._max_retries:
                raise last
            time.sleep(min(2 ** attempt * 1.5, 20))
        raise last  # pragma: no cover

    def _post(self, body: dict[str, Any], deadline: float) -> httpx.Response:
        """POST, reading the body in chunks so the request can be abandoned once `deadline` passes."""
        with self._http.stream("POST", "/chat/completions", json=body) as resp:
            chunks = []
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
                if time.monotonic() > deadline:
                    raise DeadlineExceeded(f"timeout: no complete response within {self._deadline_s:.0f} s")
            # The chunks are already decoded, so the encoding headers must not be applied a second time.
            headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")}
            return httpx.Response(resp.status_code, headers=headers, content=b"".join(chunks), request=resp.request)

    @staticmethod
    def _parse(data: dict[str, Any], latency_ms: int) -> ChatResult:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage = data.get("usage") or {}
        cost = usage.get("cost")
        return ChatResult(
            content=msg.get("content") or "",
            model=data.get("model", ""),
            generation_id=data.get("id"),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            cost_usd=float(cost) if cost is not None else None,
            latency_ms=latency_ms,
            finish_reason=choice.get("finish_reason"),
            raw_usage=usage,
        )

    def models(self, refresh: bool = False) -> dict[str, ModelInfo]:
        if self._models is None or refresh:
            resp = self._http.get("/models")
            resp.raise_for_status()
            out: dict[str, ModelInfo] = {}
            for m in resp.json().get("data", []):
                pricing = m.get("pricing") or {}
                out[m["id"]] = ModelInfo(
                    id=m["id"],
                    prompt_price=float(pricing.get("prompt") or 0),
                    completion_price=float(pricing.get("completion") or 0),
                    context_length=m.get("context_length"),
                    supported_parameters=list(m.get("supported_parameters") or []),
                )
            self._models = out
        return self._models
