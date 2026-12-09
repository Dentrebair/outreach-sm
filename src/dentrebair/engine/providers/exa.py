"""Exa web search for the engine, wrapping the existing, tested Exa client (integrations/search/exa.py)."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from dentrebair.engine.base import StrictModel
from dentrebair.engine.providers.base import Priced, ProviderError, SearchHit, SearchPage, SearchRequest
from dentrebair.integrations.search.base import SearchQuery
from dentrebair.integrations.search.exa import ExaError, ExaSearch
from dentrebair.orchestrator.tools import RetryableToolError

PER_SEARCH_USD = Decimal("0.017")       # config budgets.search_cost_per_query (auto search with highlights)


class ExaSearchProvider:
    name = "exa"
    is_mock = False
    counts_as_search = True

    def __init__(self, client: ExaSearch):
        self.client = client

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        return PER_SEARCH_USD

    def search(self, request: SearchRequest) -> Priced[SearchPage]:
        query = request.query + "".join(f" site:{d}" for d in request.include_domains)
        try:
            res = self.client.search(SearchQuery(query=query, count=request.max_results))
        except RetryableToolError as exc:
            raise ProviderError(self.name, str(exc), retryable=True)
        except ExaError as exc:
            raise ProviderError(self.name, str(exc), retryable=False, cost_usd=Decimal("0"))
        hits = []
        for r in res.results:
            try:
                published = dt.date.fromisoformat(r.page_age[:10]) if r.page_age else None
            except ValueError:
                published = None
            hits.append(SearchHit(url=r.url, title=r.title, snippet=r.snippet[:1200], published_at=published))
        cost = Decimal(str(res.cost_usd)) if res.cost_usd is not None else None
        return Priced(SearchPage(query=request.query, hits=hits, is_mock=False), cost)
