"""LLM gateway: structured output, local validation, bounded retries, escalation, budgets, telemetry.

Workers never see API keys, tools with side effects or the database. They receive a system
prompt (versioned) and a compact user payload, and must return JSON that validates against a
Pydantic schema plus any semantic validator supplied by the caller.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from dentrebair.config import PolicyConfig
from dentrebair.integrations.openrouter.client import OpenRouterClient, OpenRouterError
from dentrebair.orchestrator.budget import Budget
from dentrebair.telemetry.tracing import record_llm_usage, redact, span

T = TypeVar("T", bound=BaseModel)
SemanticValidator = Callable[[Any], list[str]]
Observer = Callable[[dict[str, Any]], None]      # one event per model attempt (engine_model_calls, D-056)


def schema_sha(schema: dict) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


def _notify(observe: Observer | None, event: dict[str, Any]) -> None:
    if observe is None:
        return
    try:
        observe(event)
    except Exception:
        pass                     # accounting never breaks the call


class WorkerFailed(Exception):
    pass


@dataclass
class WorkerResult(Generic[T]):
    output: T
    model: str
    prompt_version: str
    attempts: int
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    escalated: bool = False
    validation_errors: list[str] = field(default_factory=list)


def extract_json(text: str) -> Any:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith(("{", "[")):
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
        if start >= 0:
            text = text[start:]
    return json.loads(text)


def validate_output(raw: str, model_cls: type[T], semantic: SemanticValidator | None) -> tuple[T | None, list[str]]:
    try:
        data = extract_json(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, [f"output is not valid JSON: {exc}"]
    try:
        if model_cls.model_config.get("strict"):
            # Strict models (engine, D-044) accept enums, dates and UUIDs as strings from JSON input only.
            obj = model_cls.model_validate_json(json.dumps(data))
        else:
            obj = model_cls.model_validate(data)
    except ValidationError as exc:
        return None, [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:15]]
    errors = semantic(obj) if semantic else []
    return (obj, []) if not errors else (None, errors)


_GRAMMAR_HEAVY = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems",
                  "pattern", "format", "default", "title"}


def relax_schema(node: Any) -> Any:
    """Schema sent to providers: constraints that inflate structured-output grammars are dropped. Pydantic still
    enforces every one of them on the response. Keys inside `properties`/`$defs` are names, not keywords, and are kept
    (a field called "title" or "format" must survive)."""
    if isinstance(node, list):
        return [relax_schema(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k in ("properties", "$defs", "definitions", "patternProperties") and isinstance(v, dict):
            out[k] = {name: relax_schema(sub) for name, sub in v.items()}
        elif k not in _GRAMMAR_HEAVY:
            out[k] = relax_schema(v)
    return out


def _user_content(user: str, images: list[tuple[str, bytes]] | None):
    """Plain text, or text plus images as data URLs (OpenAI-style content parts, accepted by OpenRouter)."""
    if not images:
        return user
    import base64
    parts: list[dict] = [{"type": "text", "text": user}]
    for media_type, data in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{base64.b64encode(data).decode()}"}})
    return parts


def _chars(messages: list[dict]) -> int:
    n = 0
    for m in messages:
        c = m["content"]
        n += len(c) if isinstance(c, str) else sum(len(p.get("text", "")) + (3000 if p.get("type") == "image_url" else 0) for p in c)
    return n


class LLMGateway(ABC):
    @abstractmethod
    def structured(self, *, worker: str, system: str, user: str, output_model: type[T], tier: str, max_tokens: int,
                   prompt_version: str, budget: Budget | None = None, semantic: SemanticValidator | None = None,
                   temperature: float = 0.2, images: list[tuple[str, bytes]] | None = None,
                   observe: Observer | None = None) -> WorkerResult[T]:
        ...


class OpenRouterGateway(LLMGateway):
    def __init__(self, client: OpenRouterClient, policy: PolicyConfig, fallback_cost_per_1k: float | None = None):
        self.client = client
        self.policy = policy
        self.fallback_cost_per_1k = fallback_cost_per_1k or float(policy.get("budgets.fallback_cost_per_1k_tokens", 0.02))
        self._pricing = None
        self.usage = None            # UsageRecorder (usage dashboard)

    def _info(self, model: str):
        try:
            if self._pricing is None:
                self._pricing = self.client.models()
            return self._pricing.get(model)
        except Exception:
            return None

    def _temperature(self, model: str, wanted: float) -> float | None:
        """Only send temperature to models that accept it: with require_parameters=true an unsupported
        parameter makes OpenRouter refuse the request (404 "No endpoints found"); Claude 5.5 endpoints do not list it."""
        info = self._info(model)
        return wanted if info is not None and "temperature" in info.supported_parameters else None

    def _estimate(self, model: str, prompt_chars: int, max_tokens: int) -> tuple[int, float]:
        prompt_tokens = int(prompt_chars / 3.5) + 50
        info = self._info(model)
        if info and (info.prompt_price or info.completion_price):
            cost = prompt_tokens * info.prompt_price + max_tokens * info.completion_price
        else:
            cost = (prompt_tokens + max_tokens) / 1000 * self.fallback_cost_per_1k
        return prompt_tokens + max_tokens, cost

    def structured(self, *, worker, system, user, output_model, tier, max_tokens, prompt_version, budget=None,
                   semantic=None, temperature=0.2, images=None, observe=None):
        candidates: list[str] = list(self.policy.get(f"models.{tier}") or [])
        if not candidates:
            raise WorkerFailed(f"no models configured for tier {tier}")
        retries = int(self.policy.get("models.max_validation_retries", 1))
        provider = self.policy.get("models.provider_preferences") or None
        reasoning = self.policy.get(f"models.reasoning_params.{tier}") or None
        relaxed_schema = relax_schema(output_model.model_json_schema())
        base_event = {"provider": "openrouter", "worker": worker, "prompt_version": prompt_version,
                      "schema_name": output_model.__name__, "schema_sha256": schema_sha(relaxed_schema),
                      "format_requested": "json_schema"}
        all_errors: list[str] = []
        attempts = 0
        totals = {"cost": 0.0, "pt": 0, "ct": 0, "lat": 0}
        for idx, model in enumerate(candidates):
            messages = [{"role": "system", "content": system}, {"role": "user", "content": _user_content(user, images)}]
            use_schema = True
            fallback_reason: str | None = None
            failed_validations = 0
            while failed_validations <= retries:
                attempts += 1
                est_tokens, est_cost = self._estimate(model, _chars(messages), max_tokens)
                if budget is not None:
                    budget.ensure("model_calls", 1)
                    budget.ensure("tokens", est_tokens)
                    budget.ensure("cost_usd", est_cost)
                with span(f"llm.{worker}", "LLM", agent=worker, prompt_version=prompt_version, attempt=attempts,
                          escalation_level=idx, images=len(images or []),
                          **{"input.value": redact([{"role": m["role"], "content": m["content"] if isinstance(m["content"], str) else user}
                                                    for m in messages])}) as sp:
                    try:
                        res = self.client.chat(model=model, messages=messages, max_tokens=max_tokens,
                                               temperature=self._temperature(model, temperature),
                                               json_schema=relaxed_schema if use_schema else None,
                                               schema_name=output_model.__name__, provider=provider, reasoning=reasoning)
                    except OpenRouterError as exc:
                        all_errors.append(f"{model}: {exc}")
                        _notify(observe, {**base_event, "model_requested": model, "model_used": None, "attempt": attempts,
                                          "escalation_level": idx, "format_used": "json_schema" if use_schema else "none",
                                          "fallback": not use_schema, "fallback_reason": fallback_reason,
                                          "outcome": "provider_error", "error": str(exc)[:500]})
                        if budget is not None:
                            budget.charge("model_calls", 1, f"{worker}:{model}:error")
                        if exc.schema_too_complex and use_schema:
                            # The provider cannot compile this schema into a grammar. The schema is still in the
                            # system prompt and the output is still validated locally, so retry without it.
                            use_schema = False                # does not use up a validation retry
                            fallback_reason = f"schema_too_complex: {exc.detail[:200]}"
                            sp.set_attribute("dentrebair.schema_fallback", True)
                            continue
                        break  # provider failure: escalate to the next model
                    cost = res.cost_usd if res.cost_usd is not None else est_cost
                    record_llm_usage(sp, model=res.model or model, prompt_tokens=res.prompt_tokens,
                                     completion_tokens=res.completion_tokens, cost_usd=cost, prompt_version=prompt_version)
                    sp.set_attribute("output.value", redact(res.content))
                    if budget is not None:
                        budget.charge("model_calls", 1, f"{worker}:{model}")
                        budget.charge("tokens", (res.prompt_tokens or 0) + (res.completion_tokens or 0), worker)
                        budget.charge("cost_usd", cost, f"{worker}:{model}")
                    if self.usage is not None:
                        try:
                            self.usage.record("openrouter", worker, cost_usd=cost, units=(res.prompt_tokens or 0) + (res.completion_tokens or 0),
                                              detail=res.model or model)
                        except Exception:
                            pass             # accounting never breaks the call
                    totals["cost"] += cost
                    totals["pt"] += res.prompt_tokens or 0
                    totals["ct"] += res.completion_tokens or 0
                    totals["lat"] += res.latency_ms
                    obj, errors = validate_output(res.content, output_model, semantic)
                    if obj is None and res.finish_reason == "length":
                        errors = [f"output cut off at max_tokens={max_tokens} (finish_reason length)"] + errors
                    sp.set_attribute("dentrebair.validation_passed", obj is not None)
                    _notify(observe, {**base_event, "model_requested": model, "model_used": res.model or model,
                                      "attempt": attempts, "escalation_level": idx,
                                      "format_used": "json_schema" if use_schema else "none", "fallback": not use_schema,
                                      "fallback_reason": fallback_reason, "outcome": "valid" if obj is not None else "invalid_output",
                                      "validation_errors": [e[:300] for e in errors[:10]], "finish_reason": res.finish_reason,
                                      "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
                                      "cost_usd": cost, "latency_ms": res.latency_ms})
                    if obj is not None:
                        return WorkerResult(obj, res.model or model, prompt_version, attempts, totals["cost"], totals["pt"],
                                            totals["ct"], totals["lat"], escalated=idx > 0, validation_errors=all_errors)
                    sp.set_attribute("dentrebair.validation_errors", errors[:10])
                    failed_validations += 1
                    all_errors.extend(f"{model}: {e}" for e in errors)
                    messages = messages + [
                        {"role": "assistant", "content": res.content[:8000]},
                        {"role": "user", "content": "Your previous output failed validation:\n- " + "\n- ".join(errors[:15])
                         + "\nReturn only corrected JSON matching the schema."},
                    ]
        raise WorkerFailed(f"{worker}: no valid output after {attempts} attempts: " + "; ".join(all_errors[-6:]))


class ScriptedGateway(LLMGateway):
    """Deterministic stand-in for tests, replays and offline development. Never used for live work.

    `responses[worker]` is a dict, a list of dicts (consumed in order) or a callable(user_prompt) -> dict.
    """

    def __init__(self, responses: dict[str, Any], model_name: str = "scripted"):
        self.responses = responses
        self.model_name = model_name
        self.calls: list[dict[str, Any]] = []

    def structured(self, *, worker, system, user, output_model, tier, max_tokens, prompt_version, budget=None,
                   semantic=None, temperature=0.2, images=None, observe=None):
        if budget is not None:
            budget.ensure("model_calls", 1)
        self.calls.append({"worker": worker, "system": system, "user": user, "tier": tier, "images": images or []})
        spec = self.responses.get(worker)
        if spec is None:
            raise WorkerFailed(f"no scripted response for worker {worker}")
        if callable(spec):
            payload = spec(user)
        elif isinstance(spec, list):
            if not spec:
                raise WorkerFailed(f"scripted responses for {worker} exhausted")
            payload = spec.pop(0)
        else:
            payload = spec
        if budget is not None:
            budget.charge("model_calls", 1, f"{worker}:scripted")
        started = time.monotonic()
        with span(f"llm.{worker}", "LLM", agent=worker, prompt_version=prompt_version,
                  **{"input.value": redact([{"role": "system", "content": system}, {"role": "user", "content": user}])}) as sp:
            record_llm_usage(sp, model=self.model_name, prompt_tokens=0, completion_tokens=0, cost_usd=0.0,
                             prompt_version=prompt_version)
            obj, errors = validate_output(json.dumps(payload, default=str), output_model, semantic)
        _notify(observe, {"provider": "scripted", "worker": worker, "prompt_version": prompt_version,
                          "schema_name": output_model.__name__,
                          "schema_sha256": schema_sha(relax_schema(output_model.model_json_schema())),
                          "format_requested": "json_schema", "format_used": "json_schema", "fallback": False,
                          "fallback_reason": None, "model_requested": self.model_name, "model_used": self.model_name,
                          "attempt": 1, "escalation_level": 0, "outcome": "valid" if obj is not None else "invalid_output",
                          "validation_errors": [e[:300] for e in errors[:10]], "finish_reason": "stop", "prompt_tokens": 0,
                          "completion_tokens": 0, "cost_usd": 0.0, "latency_ms": int((time.monotonic() - started) * 1000)})
        if obj is None:
            raise WorkerFailed(f"{worker}: scripted output invalid: {errors}")
        return WorkerResult(obj, self.model_name, prompt_version, 1, 0.0, 0, 0, int((time.monotonic() - started) * 1000))
