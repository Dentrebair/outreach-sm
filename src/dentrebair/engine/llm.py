"""Structured model calls for the engine, through the existing gateway (bounded validation retries, model
escalation, telemetry), charged to the engine budget.

The legacy gateway reserves with `ensure("cost_usd", estimate)` before each attempt and reports with
`charge("cost_usd", actual)` after it. `LedgerBudget` maps those onto engine reservations; an attempt that errors
before reporting a cost is charged its estimate (D-025: retries count). Invalid JSON is retried by the gateway up
to `models.max_validation_retries`, then `WorkerFailed` is raised and the task ends `invalid_model_output`.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, TypeVar

from dentrebair.agents.llm import LLMGateway, WorkerResult
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget, Reservation, Spend
from dentrebair.engine.untrusted import UntrustedText, build_prompt
from dentrebair.persistence.db import J

M = TypeVar("M", bound=StrictModel)


class LedgerBudget:
    """Duck-types the legacy Budget (`ensure` / `charge`) for one structured call."""

    def __init__(self, budget: EngineBudget, spend: Spend, worker: str):
        self.budget, self.spend, self.worker = budget, spend, worker
        self.open: Reservation | None = None
        self.charged = Decimal("0")

    def ensure(self, kind: str, amount: float = 1.0) -> None:
        if kind != "cost_usd":
            return                     # token and call counts are not limits here; money and searches are
        self._close_open("no cost reported: charged at estimate")
        self.open = self.budget.reserve(self.spend, Decimal(str(amount)))

    def charge(self, kind: str, amount: float, detail: str | None = None) -> None:
        if kind != "cost_usd":
            return
        if self.open is None:          # a charge with no reservation still counts
            r = self.budget.reserve(self.spend, Decimal("0"))
            self.budget.settle(r, Decimal(str(amount)), detail=f"model:{self.worker}:{detail or ''}")
        else:
            self.budget.settle(self.open, Decimal(str(amount)), detail=f"model:{self.worker}:{detail or ''}")
            self.open = None
        self.charged += Decimal(str(amount))

    def _close_open(self, note: str) -> None:
        if self.open is not None:
            self.budget.settle(self.open, self.open.usd, detail=f"model:{self.worker}:{note}")
            self.charged += self.open.usd
            self.open = None

    def close(self) -> None:
        self._close_open("call ended without a reported cost: charged at estimate")


_LIMITS = {"maxLength": "at most {} characters", "minLength": "at least {} characters", "maxItems": "at most {} items",
           "minItems": "at least {} items", "maximum": "at most {}", "minimum": "at least {}", "pattern": "must match {}"}


def limits_note(output_model: type[StrictModel]) -> str:
    """The field limits Pydantic enforces, in words. The providers' grammar has them removed (`relax_schema`), and
    the system message carries no schema, so without this the model cannot know them (D-050)."""
    schema = output_model.model_json_schema()
    defs = schema.get("$defs", {})
    lines: list[str] = []

    def walk(node: dict, path: str, seen: frozenset[str]) -> None:
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            if name not in seen:
                walk(defs[name], path, seen | {name})
            return
        for alt in node.get("anyOf", []):
            walk(alt, path, seen)
        found = [t.format(node[k]) for k, t in _LIMITS.items() if k in node]
        if found and path:
            lines.append(f"- {path}: {', '.join(found)}")
        for name, sub in node.get("properties", {}).items():
            walk(sub, f"{path}.{name}" if path else name, seen)
        if isinstance(node.get("items"), dict):
            walk(node["items"], f"{path}[]", seen)

    walk(schema, "", frozenset())
    if not lines:
        return ""
    return "Field limits (enforced; output that breaks one is rejected, so keep text short):\n" + "\n".join(lines)


def structured(gateway: LLMGateway, budget: EngineBudget, spend: Spend, *, worker: str, instructions: str,
               sources: list[UntrustedText], payload: str, output_model: type[M], tier: str, max_tokens: int,
               prompt_version: str, **kwargs: Any) -> WorkerResult[M]:
    note = limits_note(output_model)
    system, user = build_prompt(f"{instructions.rstrip()}\n\n{note}" if note else instructions, sources, payload)
    ledger = LedgerBudget(budget, spend, worker)
    try:
        return gateway.structured(worker=worker, system=system, user=user, output_model=output_model, tier=tier,
                                  max_tokens=max_tokens, prompt_version=prompt_version, budget=ledger,
                                  observe=call_logger(budget.db, spend), **kwargs)
    finally:
        ledger.close()


_CALL_COLUMNS = ("provider", "worker", "model_requested", "model_used", "prompt_version", "schema_name", "schema_sha256",
                 "format_requested", "format_used", "fallback", "fallback_reason", "attempt", "escalation_level", "outcome",
                 "validation_errors", "error", "finish_reason", "prompt_tokens", "completion_tokens", "cost_usd", "latency_ms")


def call_logger(db, spend: Spend):
    """D-056: one engine_model_calls row per attempt, in its own transaction so a failed task keeps its record."""
    def observe(event: dict[str, Any]) -> None:
        values = [J(event.get(k) or []) if k == "validation_errors" else event.get(k) for k in _CALL_COLUMNS]
        db.run(f"INSERT INTO engine_model_calls(campaign_id, company_id, task_id, stage, {', '.join(_CALL_COLUMNS)}) "
               f"VALUES ({', '.join(['%s'] * (4 + len(_CALL_COLUMNS)))})",
               (spend.campaign_id, spend.company_id, spend.task_id, spend.stage.value, *values))
    return observe
