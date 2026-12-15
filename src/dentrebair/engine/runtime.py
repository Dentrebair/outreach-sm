"""Builds the engine's providers and task handlers from Settings (credentials) and config/default.yaml (policy).

A provider whose credential is missing is left out: the stage that needs it records an unknown instead of guessing.
Nothing here sends anything.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from dentrebair.agents.llm import LLMGateway, OpenRouterGateway
from dentrebair.engine.image_files import logo_config
from dentrebair.config import PolicyConfig, Settings, get_policy, get_settings
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.buyers import BuyerDeps
from dentrebair.engine.buyers import make_handlers as buyer_handlers
from dentrebair.engine.drafts import DraftDeps, queue_draft
from dentrebair.engine.drafts import make_handlers as draft_handlers
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.gateway import ProviderGateway
from dentrebair.engine.images import ImageDeps, queue_image
from dentrebair.engine.followups import FollowupDeps
from dentrebair.engine.followups import make_handlers as followup_handlers
from dentrebair.engine.images import make_handlers as image_handlers
from dentrebair.engine.linkedin_texts import LinkedInTextDeps
from dentrebair.engine.linkedin_texts import make_handlers as linkedin_text_handlers
from dentrebair.engine.providers.base import Provider
from dentrebair.engine.screening import ScreeningDeps
from dentrebair.engine.screening import make_handlers as screening_handlers
from dentrebair.engine.enums import TaskStatus, TerminationReason
from dentrebair.engine.tasks import Handler, StopTask
from dentrebair.persistence.db import Database


def email_verifier(settings: Settings | None = None, policy: PolicyConfig | None = None) -> Any:
    """Reacher (pattern check and SMTP verification) when EMAIL_FINDER=reacher, else None (buyers stay contact-pending)."""
    s, p = settings or get_settings(), policy or get_policy()
    if s.email_finder != "reacher":
        return None
    from dentrebair.integrations.email_finder.reacher import ReacherClient, ReacherFinder
    return ReacherFinder(ReacherClient(s.reacher_binary, s.reacher_hello_name, s.reacher_from_email,
                                       float(p.get("contacts.finder_timeout_seconds", 90))),
                         int(p.get("contacts.finder_max_candidates", 8)))


def reachhunt_provider(settings: Settings | None = None, db: Database | None = None) -> Any:
    """ReachHunt (D-062) when ENRICHMENT_PROVIDER=reachhunt and a key is set, else None. Its lead lists are remembered
    in the same system control the legacy pipeline uses."""
    s = settings or get_settings()
    if s.enrichment_provider != "reachhunt" or not s.reachhunt_api_key:
        return None
    from dentrebair.integrations.reachhunt.client import ReachHuntClient, ReachHuntEnrichment, ReachHuntLists
    from dentrebair.persistence.repo import Repo
    repo = Repo(db) if db is not None else None
    client = ReachHuntClient(s.reachhunt_api_key.get_secret_value(), timeout_s=60)
    lists = ReachHuntLists(client, {"enrich": s.reachhunt_enrich_list_id, "dm": s.reachhunt_dm_list_id},
                           load=lambda: ((repo.get_control("reachhunt_lists") or {}).get("value", {}) if repo else {}),
                           save=lambda v: repo.set_control("reachhunt_lists", v, "system") if repo else None)
    return ReachHuntEnrichment(client, lists, s.reachhunt_account_id)


def fullenrich_provider(settings: Settings | None = None) -> Any:
    """FullEnrich (D-120) when FULLENRICH_API_KEY is set, else None."""
    s = settings or get_settings()
    if not s.fullenrich_api_key:
        return None
    from dentrebair.integrations.fullenrich.client import FullEnrichClient
    return FullEnrichClient(s.fullenrich_api_key.get_secret_value())


def image_generator(settings: Settings | None = None, policy: PolicyConfig | None = None) -> Any:
    """OpenRouter image generation (D-058), trying `models.image` in order. None without an OpenRouter key.
    Not built inside `build_engine`: the CLI passes it explicitly, so tests and scripts never pay for an image by accident."""
    s, p = settings or get_settings(), policy or get_policy()
    if not s.openrouter_api_key:
        return None
    from dentrebair.integrations.openrouter.client import OpenRouterError
    from dentrebair.integrations.openrouter.images import ImageClient
    client = ImageClient(s.openrouter_api_key.get_secret_value())
    cfg = EngineConfig.load(p).outreach.images
    models = list(p.get("models.image") or [])

    def generate(prompt: str):
        errors, statuses = [], set()
        for model in models:
            try:
                return client.generate(model=model, prompt=prompt, aspect_ratio=cfg.aspect_ratio, resolution=cfg.resolution)
            except OpenRouterError as exc:
                errors.append(f"{model}: {exc}")
                statuses.add(exc.status)
        if statuses == {402}:
            # Out of credits is not transient: a retry would only pay for another brief (seen 2026-12-09).
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE,
                           "OpenRouter has no credits left; add credits, then regenerate the image")
        raise RuntimeError("image generation failed: " + "; ".join(errors or ["no image models configured"]))
    return generate


@dataclass
class EngineRuntime:
    db: Database
    cfg: EngineConfig
    budget: EngineBudget
    gateway: ProviderGateway
    handlers: dict[str, Handler]
    providers: dict[str, list[str]]
    llm: LLMGateway | None = None        # D-069: the pasted-text reader calls it directly, not through a task


def build_engine(db: Database, *, settings: Settings | None = None, policy: PolicyConfig | None = None, llm: LLMGateway | None = None,
                 search: list[Provider] | None = None, fetcher: Any = None, usage: Any = None, today=None,
                 email: Any = None, image: Any = None, reachhunt: Any = None) -> EngineRuntime:
    """`email`: the buyer email verifier (Reacher). Not built from Settings here: the CLI passes it explicitly
    (`email_verifier`), so tests and scripts never make SMTP checks by accident. `image`: the image generator
    (`image_generator`), passed the same way; without it no image task is queued. `reachhunt`: the ReachHunt
    provider (`reachhunt_provider`), passed the same way; without it no ReachHunt lookup or LinkedIn check is
    queued (D-062, D-063)."""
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
    today = today or dt.date.today
    bdeps = BuyerDeps(llm=llm, budget=budget, cfg=cfg, search=search, fetcher=fetcher, email=email, today=today,
                      reachhunt=reachhunt is not None and cfg.buyers.reachhunt.enabled,
                      linkedin=reachhunt is not None and cfg.linkedin.enabled,
                      on_found=lambda campaign, company, opp: queue_draft(db, campaign, company, opp))
    handlers = {**screening_handlers(ScreeningDeps(cfg=cfg, fetcher=fetcher)),
                **buyer_handlers(bdeps),
                **draft_handlers(DraftDeps(llm=llm, budget=budget, cfg=cfg, today=today,
                                           on_drafted=(lambda did: queue_image(db, cfg, did, only_missing=True))
                                           if image and cfg.outreach.images.default_included else None)),
                **linkedin_text_handlers(LinkedInTextDeps(llm=llm, budget=budget, cfg=cfg, today=today)),
                **followup_handlers(FollowupDeps(llm=llm, budget=budget, cfg=cfg, today=today)),
                **image_handlers(ImageDeps(llm=llm, budget=budget, cfg=cfg, generate=image, logo=logo_config(p), usage=usage))}
    names = {"model": [type(llm).__name__] if llm else [], "email": [type(email).__name__] if email else [],
             "image": ["openrouter_image"] if image else [],
             "search": [x.name for x in search], "fetcher": [type(fetcher).__name__]}
    return EngineRuntime(db=db, cfg=cfg, budget=budget, gateway=gateway, handlers=handlers, providers=names, llm=llm)
