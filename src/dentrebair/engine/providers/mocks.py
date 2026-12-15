"""Mock providers: synthetic, deterministic, labelled `is_mock`. For tests and offline development only.

Each mock can be told to fail its next N calls, so retry, alternative and budget paths can be exercised.
Costs follow the measured live prices (D-040) so budget tests behave like real runs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from decimal import Decimal

from dentrebair.engine.base import StrictModel
from dentrebair.engine.providers.base import (Priced,
                                              ProviderError, SearchHit, SearchPage,
                                              SearchRequest)

FIXED_DAY = dt.date(2026, 11, 20)


def _slug(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:10]


@dataclass
class MockBehaviour:
    fail_next: int = 0                  # fail this many calls, then succeed
    retryable: bool = True
    failure_cost_usd: Decimal | None = None
    report_cost: bool = True            # False: behave like a provider that reports no cost
    calls: list[tuple[str, StrictModel]] = field(default_factory=list)

    def enter(self, provider: str, operation: str, request: StrictModel) -> None:
        self.calls.append((operation, request))
        if self.fail_next > 0:
            self.fail_next -= 1
            raise ProviderError(provider, "mock failure", retryable=self.retryable, cost_usd=self.failure_cost_usd)


class _Mock:
    name = "mock"
    is_mock = True
    counts_as_search = False
    unit_cost = Decimal("0")

    def __init__(self, behaviour: MockBehaviour | None = None, name: str | None = None):
        self.behaviour = behaviour or MockBehaviour()
        if name:
            self.name = name

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        return self.unit_cost

    def _priced(self, value, cost: Decimal):
        return Priced(value, cost if self.behaviour.report_cost else None)


class MockSearch(_Mock):
    name = "mock_search"
    counts_as_search = True
    unit_cost = Decimal("0.017")        # Exa auto search with highlights (config budgets.search_cost_per_query)

    def search(self, request: SearchRequest) -> Priced[SearchPage]:
        self.behaviour.enter(self.name, "search", request)
        hits = [SearchHit(url=f"https://example.com/{_slug(request.query, str(i))}", title=f"Synthetic result {i} (FIXTURE)",
                          snippet="Synthetic snippet.", published_at=FIXED_DAY) for i in range(request.max_results)]
        return self._priced(SearchPage(query=request.query, hits=hits, is_mock=True), self.unit_cost)
