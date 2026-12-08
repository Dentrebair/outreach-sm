"""Builds the engine's providers and task handlers from Settings (credentials) and config/default.yaml (policy).

A provider whose credential is missing is left out: the stage that needs it records an unknown instead of guessing.
Nothing here sends anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dentrebair.agents.llm import LLMGateway, OpenRouterGateway
from dentrebair.config import PolicyConfig, Settings, get_policy, get_settings
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.gateway import ProviderGateway
from dentrebair.engine.providers.base import Provider
from dentrebair.engine.playbooks import PlaybookDeps, route
from dentrebair.engine.playbooks import make_handlers as playbook_handlers
from dentrebair.engine.registry import load_registry
from dentrebair.engine.solutions import SolutionDeps, queue_solution
from dentrebair.engine.solutions import make_handlers as solution_handlers
from dentrebair.engine.verification import VerificationDeps, queue_verification
from dentrebair.engine.verification import make_handlers as verification_handlers
from dentrebair.engine.research import ResearchDeps
from dentrebair.engine.research import make_handlers as research_handlers
from dentrebair.engine.screening import ScreeningDeps
from dentrebair.engine.screening import make_handlers as screening_handlers
from dentrebair.engine.sourcing import SourcingDeps
from dentrebair.engine.sourcing import make_handlers as sourcing_handlers
from dentrebair.engine.tasks import Handler
from dentrebair.persistence.db import Database


def after_routing(db: Database, decision: dict, campaign_id: str, company_id: str) -> dict:
    """No playbook to run: the selected opportunity goes straight to verification."""
    if not decision.get("activated") and not decision.get("refused"):
        decision["verification"] = queue_verification(db, campaign_id, company_id)
    return decision


@dataclass
class EngineRuntime:
    db: Database
    cfg: EngineConfig
    budget: EngineBudget
    gateway: ProviderGateway
    handlers: dict[str, Handler]
    providers: dict[str, list[str]]


def build_engine(db: Database, *, settings: Settings | None = None, policy: PolicyConfig | None = None, llm: LLMGateway | None = None,
                 places: list[Provider] | None = None, jobs: list[Provider] | None = None, reviews: list[Provider] | None = None,
                 search: list[Provider] | None = None, fetcher: Any = None, usage: Any = None, today=None) -> EngineRuntime:
    s = settings or get_settings()
    p = policy or get_policy()
    cfg = EngineConfig.load(p)
    if llm is None and s.openrouter_api_key:
        from dentrebair.integrations.openrouter.client import OpenRouterClient
        client = OpenRouterClient(s.openrouter_api_key.get_secret_value(), app_url=s.openrouter_app_url,
                                  app_title=s.openrouter_app_title, timeout_s=float(p.get("models.request_timeout_seconds", 120)))
        llm = OpenRouterGateway(client, p)
    if isinstance(llm, OpenRouterGateway) and usage is not None:
        llm.usage = usage
    if places is None or jobs is None:
        apify = None
        if s.apify_token:
            from dentrebair.engine.providers.apify import ApifyClient
            apify = ApifyClient(s.apify_token.get_secret_value())
        if places is None:
            from dentrebair.engine.providers.apify import ApifyPlaces
            places = [ApifyPlaces(apify)] if apify else []
        if jobs is None:
            from dentrebair.engine.providers.apify import ApifyJobs
            jobs = [ApifyJobs(apify, limit=cfg.screening.indeed_limit)] if apify else []
    if reviews is None:
        reviews = []
        if s.dataforseo_login and s.dataforseo_password:
            from dentrebair.engine.providers.dataforseo import DataForSEOReviews
            reviews = [DataForSEOReviews(s.dataforseo_login, s.dataforseo_password.get_secret_value())]
    if search is None:
        search = []
        if s.search_provider == "exa" and s.search_api_key:
            from dentrebair.engine.providers.exa import ExaSearchProvider
            from dentrebair.integrations.search.exa import ExaSearch
            search = [ExaSearchProvider(ExaSearch(s.search_api_key.get_secret_value()))]
    if fetcher is None:
        from dentrebair.integrations.search.fetch import SecureFetcher
        fetcher = SecureFetcher(user_agent=p.get("research.user_agent"), blocked_domains=list(p.get("research.blocked_fetch_domains") or []),
                                max_bytes=int(p.get("research.max_fetch_bytes")), timeout_s=float(p.get("research.fetch_timeout_seconds")),
                                respect_robots=bool(p.get("research.respect_robots_txt", True)))
    budget = EngineBudget(db)
    gateway = ProviderGateway(db, budget, provider_attempts=cfg.provider_attempts, usage=usage)
    sdeps = ScreeningDeps(llm=llm, budget=budget, cfg=cfg, jobs=jobs, reviews=reviews, search=search, fetcher=fetcher)
    if today is not None:
        sdeps.today = today
    registry = load_registry()
    rdeps = ResearchDeps(llm=llm, budget=budget, cfg=cfg, registry=registry, collectors=sdeps, search=search, today=sdeps.today,
                         on_researched=lambda campaign, company: after_routing(db, route(db, budget, cfg, campaign, company),
                                                                               campaign, company))
    pdeps = PlaybookDeps(llm=llm, budget=budget, cfg=cfg, registry=registry, search=search, today=sdeps.today,
                         on_finished=lambda campaign, company: queue_verification(db, campaign, company))
    vdeps = VerificationDeps(llm=llm, budget=budget, cfg=cfg, search=search, today=sdeps.today,
                             on_verified=lambda campaign, company, opp: queue_solution(db, campaign, company, opp))
    handlers = {**sourcing_handlers(SourcingDeps(places=places, registry=registry)), **screening_handlers(sdeps),
                **research_handlers(rdeps), **playbook_handlers(pdeps), **verification_handlers(vdeps),
                **solution_handlers(SolutionDeps(llm=llm, budget=budget, cfg=cfg))}
    names = {"model": [type(llm).__name__] if llm else [], "places": [x.name for x in places], "jobs": [x.name for x in jobs],
             "reviews": [x.name for x in reviews], "search": [x.name for x in search], "fetcher": [type(fetcher).__name__]}
    return EngineRuntime(db=db, cfg=cfg, budget=budget, gateway=gateway, handlers=handlers, providers=names)
