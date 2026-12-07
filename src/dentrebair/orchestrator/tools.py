"""Tool registry with least-privilege permissions.

Each tool declares its purpose, schemas, permissions, timeout/retry policy, rate and cost
limits and external side effects. A principal (worker or service) receives a ToolBox exposing
only the tools its permissions allow. EMAIL_SEND is granted to the execution service alone.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable

from pydantic import BaseModel

from dentrebair.orchestrator.budget import Budget
from dentrebair.telemetry.tracing import redact, span


class Permission(StrEnum):
    WEB_SEARCH = "WEB_SEARCH"
    WEB_FETCH = "WEB_FETCH"
    CONTACT_ENRICHMENT = "CONTACT_ENRICHMENT"
    MAILBOX_READ = "MAILBOX_READ"
    EMAIL_SEND = "EMAIL_SEND"
    DM_AUDIENCE_WRITE = "DM_AUDIENCE_WRITE"   # decides who the operator's ReachHunt DM campaign can reach
    IMAGE_GENERATION = "IMAGE_GENERATION"


class SideEffect(StrEnum):
    NONE = "NONE"
    EXTERNAL_READ = "EXTERNAL_READ"
    PAID_EXTERNAL_READ = "PAID_EXTERNAL_READ"
    EXTERNAL_WRITE = "EXTERNAL_WRITE"         # changes data in a third-party workspace, contacts nobody
    EXTERNAL_COMMUNICATION = "EXTERNAL_COMMUNICATION"


# Static least-privilege map. Research and learning principals never receive send permissions.
PRINCIPAL_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "discovery": frozenset({Permission.WEB_SEARCH, Permission.WEB_FETCH}),
    "investigation": frozenset({Permission.WEB_SEARCH, Permission.WEB_FETCH}),
    "qualification": frozenset(),
    "contacts": frozenset({Permission.WEB_SEARCH, Permission.WEB_FETCH, Permission.CONTACT_ENRICHMENT}),
    "outreach": frozenset({Permission.IMAGE_GENERATION}),
    "evaluation": frozenset(),
    "learning": frozenset(),
    "mailbox_monitor": frozenset({Permission.MAILBOX_READ}),
    "execution": frozenset({Permission.EMAIL_SEND, Permission.MAILBOX_READ, Permission.DM_AUDIENCE_WRITE}),
}


class ToolPermissionError(PermissionError):
    pass


class ToolTimeout(TimeoutError):
    pass


class RetryableToolError(Exception):
    """Raise from a tool implementation for transient failures that are safe to retry."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    purpose: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    permissions: frozenset[Permission]
    side_effect: SideEffect
    timeout_s: float = 30.0
    max_retries: int = 1
    rate_per_minute: int | None = None
    cost_per_call_usd: float = 0.0
    budget_kind: str | None = None      # ledger kind charged per call, e.g. "search_queries"
    cache_lookup: Callable[[Any], Any] | None = None   # free local answer tried before budgets and the provider
    service: str | None = None          # external service billed/limited by this tool (usage dashboard, budget alerts)
    usage: Callable[[Any, Any], dict] | None = None    # (input, output) -> fields for UsageRecorder.record

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "purpose": self.purpose, "permissions": sorted(self.permissions),
                "side_effect": self.side_effect, "timeout_s": self.timeout_s, "max_retries": self.max_retries,
                "rate_per_minute": self.rate_per_minute, "cost_per_call_usd": self.cost_per_call_usd,
                "input_schema": self.input_model.model_json_schema(), "output_schema": self.output_model.model_json_schema()}


class _RateLimiter:
    def __init__(self) -> None:
        self._calls: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def acquire(self, name: str, per_minute: int) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                window = [t for t in self._calls.get(name, []) if now - t < 60]
                if len(window) < per_minute:
                    window.append(now)
                    self._calls[name] = window
                    return
                wait = 60 - (now - window[0])
            time.sleep(min(max(wait, 0.05), 5))


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[ToolSpec, Callable[[BaseModel], BaseModel]]] = {}
        self._rate = _RateLimiter()
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="tool")
        self.usage = None            # UsageRecorder: tools with a `service` are guarded and recorded

    def register(self, spec: ToolSpec, fn: Callable[[Any], BaseModel]) -> None:
        if spec.side_effect == SideEffect.EXTERNAL_COMMUNICATION and spec.max_retries:
            raise ValueError(f"{spec.name}: communication tools must not be auto-retried (reconcile instead)")
        self._tools[spec.name] = (spec, fn)

    def specs(self) -> list[ToolSpec]:
        return [s for s, _ in self._tools.values()]

    def for_principal(self, principal: str) -> "ToolBox":
        perms = PRINCIPAL_PERMISSIONS.get(principal)
        if perms is None:
            raise ToolPermissionError(f"unknown principal {principal}")
        allowed = {n: t for n, t in self._tools.items() if t[0].permissions <= perms}
        return ToolBox(principal, allowed, self)


def _record_usage(recorder, spec: "ToolSpec", name: str, data: Any, result: Any) -> None:
    try:
        fields = {"cost_usd": spec.cost_per_call_usd or None, **(spec.usage(data, result) if spec.usage else {})}
        recorder.record(spec.service, name, **fields)
    except Exception as exc:          # usage accounting must never break the call it describes
        import sys
        print(f"usage record failed for {name}: {exc}", file=sys.stderr)


class ToolBox:
    def __init__(self, principal: str, tools: dict[str, tuple[ToolSpec, Callable]], registry: ToolRegistry):
        self.principal = principal
        self._tools = tools
        self._registry = registry

    def names(self) -> list[str]:
        return sorted(self._tools)

    def has(self, name: str) -> bool:
        return name in self._tools

    def invoke(self, name: str, payload: BaseModel | dict, budget: Budget | None = None) -> Any:
        if name not in self._tools:
            raise ToolPermissionError(f"principal '{self.principal}' may not use tool '{name}'")
        spec, fn = self._tools[name]
        data = payload if isinstance(payload, spec.input_model) else spec.input_model.model_validate(payload)
        if spec.cache_lookup is not None:
            hit = spec.cache_lookup(data)
            if hit is not None:
                with span(f"tool.{name}", "TOOL", **{"tool.name": name, "principal": self.principal, "dentrebair.cached": True}):
                    return hit if isinstance(hit, spec.output_model) else spec.output_model.model_validate(hit)
        if budget is not None:
            if spec.budget_kind:
                budget.ensure(spec.budget_kind, 1)
            if spec.cost_per_call_usd:
                budget.ensure("cost_usd", spec.cost_per_call_usd)
        recorder = self._registry.usage if spec.service else None
        if recorder is not None:
            recorder.guard(spec.service, spec.cost_per_call_usd)
        attempts = 1 + max(0, spec.max_retries)
        last: Exception | None = None
        with span(f"tool.{name}", "TOOL", **{"tool.name": name, "principal": self.principal,
                                              "side_effect": spec.side_effect.value,
                                              "input.value": redact(data.model_dump(mode="json"))}) as sp:
            for attempt in range(1, attempts + 1):
                if spec.rate_per_minute:
                    self._registry._rate.acquire(name, spec.rate_per_minute)
                fut = self._registry._pool.submit(fn, data)
                try:
                    out = fut.result(timeout=spec.timeout_s)
                    result = out if isinstance(out, spec.output_model) else spec.output_model.model_validate(out)
                    if budget is not None:
                        if spec.budget_kind:
                            budget.charge(spec.budget_kind, 1, name)
                        if spec.cost_per_call_usd:
                            budget.charge("cost_usd", spec.cost_per_call_usd, name)
                    sp.set_attribute("dentrebair.attempts", attempt)
                    if recorder is not None:
                        _record_usage(recorder, spec, name, data, result)
                    return result
                except FutureTimeout:
                    last = ToolTimeout(f"{name} timed out after {spec.timeout_s}s")
                except RetryableToolError as exc:
                    last = exc
                except Exception:
                    sp.set_attribute("dentrebair.attempts", attempt)
                    raise
                if attempt < attempts:
                    time.sleep(min(2 ** attempt, 10))
            sp.set_attribute("dentrebair.attempts", attempts)
            assert last is not None
            raise last
