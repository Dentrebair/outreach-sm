"""OpenTelemetry tracing with OpenInference semantic conventions, exported to Phoenix.

One instrumentation path only: spans are created here, manually, around our own OpenRouter
client and tools. No auto-instrumentation is installed, so token counts and costs are never
recorded twice.

Hierarchy: campaign -> prospect -> stage -> (llm | tool | validation | evaluation | decision | external_action).
Every span carries the dentrebair.* correlation attributes; `session.id` is the prospect id so
Phoenix groups a prospect's traces across resumes and retries.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
from contextlib import contextmanager
from typing import Any, Iterator

from openinference.semconv.resource import ResourceAttributes
from openinference.semconv.trace import OpenInferenceSpanKindValues, SpanAttributes
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Status, StatusCode

_ctx: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("dentrebair_ctx", default={})
_log_payloads = False
_tracer: trace.Tracer | None = None
_provider: TracerProvider | None = None

CORRELATION_KEYS = ("campaign_id", "prospect_id", "opportunity_id", "workflow_run_id", "stage", "agent",
                    "prompt_version", "message_id")


def init_tracing(service_name: str, project_name: str, endpoint: str | None, log_payloads: bool = False,
                 exporter: SpanExporter | None = None) -> None:
    """Configure the global tracer. With no endpoint and no exporter, spans are created but not exported."""
    global _log_payloads, _tracer
    _log_payloads = log_payloads
    resource = Resource.create({"service.name": service_name, ResourceAttributes.PROJECT_NAME: project_name})
    provider = TracerProvider(resource=resource)
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    global _provider
    if _provider is not None:
        _provider.shutdown()
    _provider = provider
    _tracer = provider.get_tracer("dentrebair")


def shutdown_tracing() -> None:
    if _provider is not None:
        _provider.force_flush()
        _provider.shutdown()


def tracer() -> trace.Tracer:
    return _tracer or trace.get_tracer("dentrebair")


@contextmanager
def correlation(**ids: Any) -> Iterator[None]:
    """Bind correlation ids for nested spans (and for worker/tool calls made inside)."""
    merged = {**_ctx.get(), **{k: str(v) for k, v in ids.items() if v is not None}}
    token = _ctx.set(merged)
    try:
        yield
    finally:
        _ctx.reset(token)


def current_correlation() -> dict[str, Any]:
    return dict(_ctx.get())


def redact(value: Any) -> str:
    """Payloads are exported only when TELEMETRY_LOG_PAYLOADS=true; otherwise a content hash."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if _log_payloads:
        return text[:20000]
    return f"[redacted sha256={hashlib.sha256(text.encode()).hexdigest()[:16]} chars={len(text)}]"


@contextmanager
def span(name: str, kind: str = "CHAIN", **attrs: Any) -> Iterator[trace.Span]:
    kinds = {"CHAIN": OpenInferenceSpanKindValues.CHAIN, "LLM": OpenInferenceSpanKindValues.LLM,
             "TOOL": OpenInferenceSpanKindValues.TOOL, "AGENT": OpenInferenceSpanKindValues.AGENT,
             "EVALUATOR": OpenInferenceSpanKindValues.EVALUATOR, "GUARDRAIL": OpenInferenceSpanKindValues.GUARDRAIL}
    with tracer().start_as_current_span(name) as sp:
        sp.set_attribute(SpanAttributes.OPENINFERENCE_SPAN_KIND, kinds.get(kind, OpenInferenceSpanKindValues.CHAIN).value)
        ctx = _ctx.get()
        for k in CORRELATION_KEYS:
            if k in ctx:
                sp.set_attribute(f"dentrebair.{k}", ctx[k])
        if "prospect_id" in ctx:
            sp.set_attribute(SpanAttributes.SESSION_ID, ctx["prospect_id"])
        for k, v in attrs.items():
            set_attr(sp, k, v)
        try:
            yield sp
        except Exception as exc:
            sp.set_status(Status(StatusCode.ERROR, str(exc)[:500]))
            sp.record_exception(exc)
            raise


def set_attr(sp: trace.Span, key: str, value: Any) -> None:
    if value is None:
        return
    if not key.startswith(("llm.", "input.", "output.", "tool.", "session.", "metadata", "openinference.", "dentrebair.")):
        key = f"dentrebair.{key}"
    if isinstance(value, (str, bool, int, float)):
        sp.set_attribute(key, value)
    elif isinstance(value, (list, tuple)) and all(isinstance(x, (str, bool, int, float)) for x in value):
        sp.set_attribute(key, list(value))
    else:
        sp.set_attribute(key, json.dumps(value, default=str)[:4000])


def record_llm_usage(sp: trace.Span, *, model: str, prompt_tokens: int | None, completion_tokens: int | None,
                     cost_usd: float | None, prompt_version: str | None) -> None:
    sp.set_attribute(SpanAttributes.LLM_MODEL_NAME, model)
    sp.set_attribute(SpanAttributes.LLM_PROVIDER, "openrouter")
    if prompt_tokens is not None:
        sp.set_attribute(SpanAttributes.LLM_TOKEN_COUNT_PROMPT, prompt_tokens)
    if completion_tokens is not None:
        sp.set_attribute(SpanAttributes.LLM_TOKEN_COUNT_COMPLETION, completion_tokens)
    if prompt_tokens is not None and completion_tokens is not None:
        sp.set_attribute(SpanAttributes.LLM_TOKEN_COUNT_TOTAL, prompt_tokens + completion_tokens)
    if cost_usd is not None:
        sp.set_attribute(SpanAttributes.LLM_COST_TOTAL, float(cost_usd))
    if prompt_version:
        sp.set_attribute(SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION, prompt_version)
