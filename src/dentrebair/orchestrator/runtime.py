"""Runtime assembly: one place where integrations, tools, workers and policies are wired together."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from pydantic import BaseModel

from dentrebair.agents.llm import LLMGateway, OpenRouterGateway
from dentrebair.agents.prompts import PromptRegistry
from dentrebair.config import PolicyConfig, Settings, get_policy, get_settings
from dentrebair.integrations.hostinger.client import HostingerMailClient
from dentrebair.integrations.hostinger.transport import (DryRunTransport, HostingerTransport, MailTransport,
                                                         SendOutcome, SentCopy)
from dentrebair.integrations.openrouter.client import OpenRouterClient
from dentrebair.integrations.openrouter.images import ImageClient
from dentrebair.integrations.enrichment.adapter import (DisabledEnrichment, EnrichmentProvider, MockEnrichment)
from dentrebair.integrations.email_finder.reacher import ReacherClient, ReacherFinder
from dentrebair.integrations.reachhunt.client import ReachHuntClient, ReachHuntEnrichment, ReachHuntLists
from dentrebair.integrations.search.base import SearchProvider, SearchQuery, SearchResponse
from dentrebair.integrations.search.brave import BraveSearch
from dentrebair.integrations.search.exa import ExaSearch
from dentrebair.integrations.search.fetch import FixtureFetcher, SecureFetcher
from dentrebair.integrations.search.fixture import FixtureCorpus, FixtureSearch
from dentrebair.orchestrator.tools import Permission, SideEffect, ToolRegistry, ToolSpec
from dentrebair.persistence.db import J, Database
from dentrebair.persistence.repo import Repo
from dentrebair.telemetry.usage import UsageRecorder, openrouter_balance, reachhunt_balance


# ---------------------------------------------------------------- tool I/O models


class SendPayload(BaseModel):
    mailbox_ref: str
    payload: dict


class SendResult(BaseModel):
    status: str
    detail: str = ""
    retryable: bool = False


class FindSentRequest(BaseModel):
    mailbox_ref: str
    recipient: str
    subject: str
    body: str
    since: date


class FindSentResult(BaseModel):
    found: bool
    uid: int | None = None
    message_id: str | None = None


class ListNewRequest(BaseModel):
    mailbox_ref: str
    folder: str = "INBOX"
    after_uid: int = 0
    since: date


class ListNewResult(BaseModel):
    messages: list[dict]


class MessageContentRequest(BaseModel):
    mailbox_ref: str
    folder: str
    uid: int


class TextResult(BaseModel):
    text: str


class HealthRequest(BaseModel):
    mailbox_ref: str


class HealthResult(BaseModel):
    data: dict


@dataclass
class Runtime:
    db: Database
    repo: Repo
    settings: Settings
    policy: PolicyConfig
    llm: LLMGateway | None
    prompts: PromptRegistry
    search: SearchProvider
    fetcher: SecureFetcher | FixtureFetcher
    enrichment: EnrichmentProvider
    transport: MailTransport
    tools: ToolRegistry = field(default_factory=ToolRegistry)
    images: ImageClient | None = None
    email_finder: ReacherFinder | None = None
    usage: UsageRecorder | None = None

    def worker_cfg(self, worker: str) -> dict:
        return self.policy.get(f"workers.{worker}") or {"tier": "reasoning", "max_tokens": 4000}


def _mailbox_id(rt: Runtime, provider_ref: str) -> str | None:
    row = rt.db.one("SELECT id FROM mailboxes WHERE provider_ref=%s", (provider_ref,))
    return str(row["id"]) if row else None


def register_tools(rt: Runtime) -> None:
    reg = rt.tools
    reg.usage = rt.usage
    search_cost = float(rt.policy.get("budgets.search_cost_per_query", 0.0)) if rt.search.is_live else 0.0
    reg.register(ToolSpec("web.search", "Search the public web for business information", SearchQuery, SearchResponse,
                          frozenset({Permission.WEB_SEARCH}),
                          SideEffect.PAID_EXTERNAL_READ if rt.search.is_live else SideEffect.NONE,
                          timeout_s=25, max_retries=2, rate_per_minute=50, cost_per_call_usd=search_cost,
                          budget_kind="search_queries", cache_lookup=lambda q: _search_cache_get(rt, q),
                          service=rt.search.name if rt.search.is_live else None,
                          usage=lambda q, r: {"cost_usd": r.cost_usd if r.cost_usd is not None else (search_cost or None),
                                              "detail": q.query[:200]}),
                 lambda q: _search_and_store(rt, q))
    # ---- mailbox tools: execution service / monitor only
    reg.register(ToolSpec("mail.send", "Send one approved email from a configured mailbox", SendPayload, SendResult,
                          frozenset({Permission.EMAIL_SEND}), SideEffect.EXTERNAL_COMMUNICATION, timeout_s=45, max_retries=0,
                          service="hostinger", usage=lambda q, r: {"cost_usd": None, "mailbox_id": _mailbox_id(rt, q.mailbox_ref),
                                                                   "ok": r.status == "ACCEPTED", "detail": r.status}),
                 lambda p: _send(rt.transport, p))
    reg.register(ToolSpec("mail.find_sent", "Find a sent message in the mailbox Sent folder", FindSentRequest, FindSentResult,
                          frozenset({Permission.MAILBOX_READ}), SideEffect.EXTERNAL_READ, timeout_s=45, max_retries=1),
                 lambda r: _find(rt.transport, r))
    reg.register(ToolSpec("mail.list_new", "List new messages in a mailbox folder", ListNewRequest, ListNewResult,
                          frozenset({Permission.MAILBOX_READ}), SideEffect.EXTERNAL_READ, timeout_s=60, max_retries=1),
                 lambda r: ListNewResult(messages=[m.__dict__ for m in rt.transport.list_new(r.mailbox_ref, r.folder, r.after_uid, r.since)]))
    reg.register(ToolSpec("mail.get_text", "Read a message's text", MessageContentRequest, TextResult,
                          frozenset({Permission.MAILBOX_READ}), SideEffect.EXTERNAL_READ, timeout_s=30, max_retries=1),
                 lambda r: TextResult(text=rt.transport.get_text(r.mailbox_ref, r.folder, r.uid)))
    reg.register(ToolSpec("mail.get_source", "Read a message's raw source", MessageContentRequest, TextResult,
                          frozenset({Permission.MAILBOX_READ}), SideEffect.EXTERNAL_READ, timeout_s=30, max_retries=1),
                 lambda r: TextResult(text=rt.transport.get_source(r.mailbox_ref, r.folder, r.uid)))
    reg.register(ToolSpec("mail.health", "Check that a mailbox is reachable and authorised", HealthRequest, HealthResult,
                          frozenset({Permission.MAILBOX_READ}), SideEffect.EXTERNAL_READ, timeout_s=30, max_retries=1),
                 lambda r: HealthResult(data=rt.transport.health(r.mailbox_ref)))


def _search_key(q: SearchQuery) -> str:
    import hashlib
    import json as _json
    return hashlib.sha256(_json.dumps(q.model_dump(), sort_keys=True).encode()).hexdigest()


def _search_cache_get(rt: "Runtime", q: SearchQuery) -> SearchResponse | None:
    """A recent identical search (same provider, query, count, country, freshness) costs nothing."""
    row = rt.db.one("SELECT response FROM search_cache WHERE provider=%s AND query_hash=%s AND created_at > now() - make_interval(days => %s)",
                    (rt.search.name, _search_key(q), int(rt.policy.get("research.search_cache_days", 7))))
    return SearchResponse.model_validate({**row["response"], "cached": True}) if row else None


def _search_and_store(rt: "Runtime", q: SearchQuery) -> SearchResponse:
    resp = rt.search.search(q)
    rt.db.run("INSERT INTO search_cache(provider, query_hash, query, response) VALUES (%s,%s,%s,%s) ON CONFLICT (provider, query_hash) "
              "DO UPDATE SET response=EXCLUDED.response, created_at=now()", (rt.search.name, _search_key(q), q.query, J(resp)))
    return resp


def _send(transport: MailTransport, p: SendPayload) -> SendResult:
    out: SendOutcome = transport.send(p.mailbox_ref, p.payload)
    return SendResult(status=out.status.value, detail=out.detail, retryable=out.retryable)


def _find(transport: MailTransport, r: FindSentRequest) -> FindSentResult:
    copy: SentCopy | None = transport.find_sent(r.mailbox_ref, r.recipient, r.subject, r.body, r.since)
    return FindSentResult(found=copy is not None, uid=copy.uid if copy else None, message_id=copy.message_id if copy else None)


def build_runtime(settings: Settings | None = None, policy: PolicyConfig | None = None, db: Database | None = None, *,
                  llm: LLMGateway | None = None, search: SearchProvider | None = None, fetcher=None,
                  enrichment: EnrichmentProvider | None = None, transport: MailTransport | None = None, images=None,
                  email_finder: ReacherFinder | None = None) -> Runtime:
    from dentrebair.persistence.db import get_db

    s = settings or get_settings()
    p = policy or get_policy()
    database = db or get_db()

    if images is None and s.openrouter_api_key:
        images = ImageClient(s.openrouter_api_key.get_secret_value())
    if llm is None and s.openrouter_api_key:
        client = OpenRouterClient(s.openrouter_api_key.get_secret_value(), app_url=s.openrouter_app_url,
                                  app_title=s.openrouter_app_title, timeout_s=float(p.get("models.request_timeout_seconds", 120)))
        llm = OpenRouterGateway(client, p)

    if search is None or fetcher is None:
        blocked = list(p.get("research.blocked_fetch_domains") or [])
        if s.search_provider in ("exa", "brave"):
            if not s.search_api_key:
                raise RuntimeError(f"SEARCH_PROVIDER={s.search_provider} requires SEARCH_API_KEY")
            key = s.search_api_key.get_secret_value()
            search = search or (ExaSearch(key) if s.search_provider == "exa" else BraveSearch(key))
            fetcher = fetcher or SecureFetcher(user_agent=p.get("research.user_agent"), blocked_domains=blocked,
                                               max_bytes=int(p.get("research.max_fetch_bytes")),
                                               timeout_s=float(p.get("research.fetch_timeout_seconds")),
                                               respect_robots=bool(p.get("research.respect_robots_txt", True)))
        else:
            corpus = FixtureCorpus.from_dir(s.search_fixture_dir)
            search = search or FixtureSearch(corpus)
            fetcher = fetcher or FixtureFetcher(corpus, blocked)

    if enrichment is None:
        if s.enrichment_provider == "reachhunt":
            if not s.reachhunt_api_key:
                raise RuntimeError("ENRICHMENT_PROVIDER=reachhunt requires REACHHUNT_API_KEY")
            client = ReachHuntClient(s.reachhunt_api_key.get_secret_value())
            repo = Repo(database)
            lists = ReachHuntLists(client, {"enrich": s.reachhunt_enrich_list_id, "dm": s.reachhunt_dm_list_id},
                                   load=lambda: (repo.get_control("reachhunt_lists") or {}).get("value", {}),
                                   save=lambda v: repo.set_control("reachhunt_lists", v, "system"))
            enrichment = ReachHuntEnrichment(client, lists, s.reachhunt_account_id)
        elif s.enrichment_provider == "mock":
            enrichment = MockEnrichment()
        else:
            enrichment = DisabledEnrichment()

    if email_finder is None and s.email_finder == "reacher":
        email_finder = ReacherFinder(ReacherClient(s.reacher_binary, s.reacher_hello_name, s.reacher_from_email,
                                                   float(p.get("contacts.finder_timeout_seconds", 90))),
                                     int(p.get("contacts.finder_max_candidates", 8)))

    if transport is None:
        if s.hostinger_mail_api_token and s.live_sending_enabled:
            transport = HostingerTransport(HostingerMailClient(s.hostinger_mail_api_token.get_secret_value()))
        else:
            transport = DryRunTransport()

    live_balances = {}
    if s.openrouter_api_key:
        live_balances["openrouter"] = openrouter_balance(s.openrouter_api_key.get_secret_value())
    if isinstance(enrichment, ReachHuntEnrichment):
        live_balances["reachhunt"] = reachhunt_balance(enrichment.client)
    usage = UsageRecorder(database, p, live_balances)
    if isinstance(llm, OpenRouterGateway):
        llm.usage = usage
    rt = Runtime(db=database, repo=Repo(database), settings=s, policy=p, llm=llm, prompts=PromptRegistry(database), images=images,
                 search=search, fetcher=fetcher, enrichment=enrichment,
                 transport=transport, email_finder=email_finder, usage=usage)
    register_tools(rt)
    return rt
