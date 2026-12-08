"""The single path from engine code to a paid provider (plan §5 and §7).

For each call:
  1. If this task's module already made this exact call successfully, the stored response is returned free
     (a restarted task never pays twice).
  2. Otherwise each attempt reserves its estimated cost (and one search, for web search) before calling, and is
     reconciled after it, failed attempts included (D-025: retries count).
  3. A provider gets `provider_attempts` tries (fewer if the error is not retryable), then the next alternative.
  4. When every provider fails the result is `unavailable`: callers record an unknown, never a guess.
A refused reservation raises BudgetRefused; the task runner turns it into a termination reason.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Generic, Literal, Sequence, TypeVar

from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget, Spend
from dentrebair.engine.providers.base import Priced, Provider, ProviderError
from dentrebair.persistence.db import Database, J

V = TypeVar("V", bound=StrictModel)


@dataclass
class CallResult(Generic[V]):
    status: Literal["ok", "unavailable"]
    value: V | None
    provider: str | None
    attempts: int
    cost_usd: Decimal
    from_memo: bool = False
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def call_key(task_id: str | None, module: str, operation: str, request: StrictModel) -> str:
    body = json.dumps(request.to_json(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{task_id}|{module}|{operation}|{type(request).__name__}|{body}".encode()).hexdigest()


class ProviderGateway:
    def __init__(self, db: Database, budget: EngineBudget, provider_attempts: int, usage=None):
        self.db, self.budget, self.provider_attempts, self.usage = db, budget, provider_attempts, usage

    def call(self, spend: Spend, module: str, operation: str, request: StrictModel, response_model: type[V],
             providers: Sequence[Provider]) -> CallResult[V]:
        if not providers:
            raise ValueError("at least one provider is required")
        key = call_key(spend.task_id, module, operation, request)
        memo = self.db.one("SELECT provider, response, attempts FROM engine_provider_calls WHERE idempotency_key=%s", (key,))
        if memo:
            return CallResult("ok", response_model.parse_json(memo["response"]), memo["provider"], 0, Decimal("0"), from_memo=True)

        errors: list[str] = []
        attempts = 0
        spent = Decimal("0")
        for provider in providers:
            for _ in range(self.provider_attempts):
                attempts += 1
                estimate = provider.estimate_usd(operation, request)
                reservation = self.budget.reserve(spend, estimate, 1 if provider.counts_as_search else 0)
                try:
                    priced: Priced = getattr(provider, operation)(request)
                except ProviderError as exc:
                    cost = exc.cost_usd if exc.cost_usd is not None else estimate     # unknown cost: charge the estimate
                    self.budget.settle(reservation, cost, detail=f"{provider.name}:{operation}:error")
                    spent += cost
                    errors.append(str(exc))
                    self._usage(provider, operation, cost, ok=False, detail=str(exc))
                    if not exc.retryable:
                        break
                    continue
                if not isinstance(priced.value, response_model):
                    self.budget.settle(reservation, estimate, detail=f"{provider.name}:{operation}:wrong type")
                    raise TypeError(f"{provider.name}.{operation} returned {type(priced.value).__name__}, not {response_model.__name__}")
                cost = priced.cost_usd if priced.cost_usd is not None else estimate
                with self.db.tx() as c:
                    self.budget.settle(reservation, cost, detail=f"{provider.name}:{operation}", conn=c)
                    c.execute("INSERT INTO engine_provider_calls(idempotency_key, task_id, provider, operation, request, response, attempts, "
                              "cost_usd, is_mock) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                              (key, spend.task_id, provider.name, operation, J(request), J(priced.value), attempts, cost,
                               provider.is_mock))
                spent += cost
                self._usage(provider, operation, cost, ok=True)
                return CallResult("ok", priced.value, provider.name, attempts, spent, errors=errors)
        return CallResult("unavailable", None, None, attempts, spent, errors=errors)

    def _usage(self, provider: Provider, operation: str, cost: Decimal, *, ok: bool, detail: str | None = None) -> None:
        """Live calls also go to the usage dashboard; mock calls never do."""
        if self.usage is None or provider.is_mock:
            return
        try:
            self.usage.record(provider.name, operation, cost_usd=float(cost), ok=ok, detail=detail)
        except Exception:
            pass                       # accounting for the dashboard never breaks a call; the ledger already has it
