"""Engine settings from config/default.yaml (`engine:`), validated strictly at load so a bad value fails fast."""
from __future__ import annotations

from decimal import Decimal

from pydantic import Field, model_validator

from dentrebair.config import PolicyConfig
from dentrebair.engine.base import StrictModel
from dentrebair.engine.enums import Stage


class BudgetDefaults(StrictModel):
    company_usd: Decimal = Field(ge=0)
    campaign_usd: Decimal = Field(ge=0)
    sourcing_usd: Decimal = Field(ge=0)
    company_searches: int = Field(ge=0)
    company_reserve_usd: Decimal = Field(ge=0)
    stage_searches: dict[Stage, int]
    upload_company_usd: Decimal = Field(default=Decimal("0.45"), gt=0, le=5)   # D-068: default for an upload
    upload_batch_size: int = Field(default=10, ge=1, le=100)    # D-071: an upload is worked on this many companies at a time

    @model_validator(mode="after")
    def _ceilings(self) -> "BudgetDefaults":
        if any(v < 0 for v in self.stage_searches.values()):
            raise ValueError("stage search ceilings must be >= 0")
        if self.company_reserve_usd >= self.company_usd:
            raise ValueError("the verification and buyer reserve must be smaller than the company budget")
        return self


class ScreeningConfig(StrictModel):
    """The sheet check (D-088): how much of a linked page is kept when its quote is not needed."""
    homepage_chars: int = Field(ge=500)


class BuyerRole(StrictModel):
    who: str                                       # shown to the model: who owns the outcome
    query: str = Field(max_length=80)              # role words for the one buyer search


class ReachHuntLookupConfig(StrictModel):
    """D-062: the third way to find a buyer's email, only after the published address and Reacher's patterns failed."""
    enabled: bool
    # D-106: no daily cap on email lookups; ReachHunt's own limits and credits apply
    import_wait_hours: int = Field(ge=1, le=72)      # an added person who never appears in the lead list is given up after this
    find_wait_hours: int = Field(ge=1, le=72)        # an email search that never finishes is given up after this
    credits_per_lead: int = Field(ge=0)              # ReachHunt docs: 1,000 per new lead
    credits_per_email: int = Field(ge=0)             # ReachHunt docs: 20,000 per email found


class FullEnrichLookupConfig(StrictModel):
    """D-120: the email search after ReachHunt, for people it could not find (not on LinkedIn, or no email found)."""
    enabled: bool
    poll_minutes: int = Field(ge=5, le=60)           # FullEnrich asks callers to check no more than every 5 to 10 minutes
    wait_hours: int = Field(ge=1, le=72)             # a search that never finishes is given up after this
    use_statuses: list[str] = Field(min_length=1)    # FullEnrich ratings used as the recipient without the operator


class LinkedInSendConfig(StrictModel):
    """D-063 (L3): the connection request, the first message and the email when LinkedIn gets no answer."""
    enabled: bool
    accept_wait_hours: float = Field(gt=0, le=72)       # from the request being sent; accepted before: first message at once
    reply_wait_hours: float = Field(gt=0, le=72)        # from the first message
    max_requests_per_day: int = Field(ge=0, le=25)      # connection requests started per day
    withdraw_after_days: int = Field(ge=7, le=60)       # ReachHunt withdraws a request nobody accepted
    invite_timeout_hours: float = Field(gt=0, le=168)   # ReachHunt never sent the request: email instead
    poll_minutes: int = Field(ge=1, le=240)             # `engine linkedin --loop`: how often the steps run
    min_gap_minutes: float = Field(ge=0, le=120)        # D-133: connection requests go one by one, at least this far apart
    max_gap_minutes: float = Field(ge=0, le=180)        # and a random gap up to this, so they never go on a fixed beat

    @model_validator(mode="after")
    def _gap_order(self) -> "LinkedInSendConfig":
        if self.max_gap_minutes < self.min_gap_minutes:
            raise ValueError("max_gap_minutes must be at least min_gap_minutes")
        return self


class LinkedInConfig(StrictModel):
    """D-063: LinkedIn first for buyers who are active there; email only when LinkedIn gets no answer."""
    enabled: bool
    max_checks_per_day: int = Field(ge=0, le=100)    # buyers checked per day (adding a lead costs credits)
    note_max_chars: int = Field(ge=50, le=300)       # LinkedIn's limit for a connection note with Premium is 300
    message_max_words: int = Field(ge=20, le=200)    # the first LinkedIn message, sent once the request is accepted
    send: LinkedInSendConfig


class BuyersConfig(StrictModel):
    model_tier: str
    max_tokens: int = Field(ge=500)
    max_searches: int = Field(ge=0, le=2)          # also capped by the buyer stage ceiling and the company's searches
    results_per_query: int = Field(ge=1, le=10)
    page_paths: list[str]                          # company pages tried for named people (free: own fetcher)
    max_pages: int = Field(ge=0, le=4)
    page_chars: int = Field(ge=500)
    roles: dict[str, BuyerRole]                    # opportunity category -> who owns the outcome (CR-001 §13)
    reachhunt: ReachHuntLookupConfig
    fullenrich: FullEnrichLookupConfig


class RankingConfig(StrictModel):
    opportunity: float = Field(ge=0, le=1)
    buyer_access: float = Field(ge=0, le=1)
    recent_days: int = Field(ge=1)                 # D-005: evidence inside the window ranks a company first


class ImagesConfig(StrictModel):
    """D-058: the workflow image generated for each draft (D-016 stage 1: vision review plus operator approval)."""
    enabled: bool
    default_included: bool                         # a new draft's image box starts ticked (and its image is made at once)
    max_attempts: int = Field(ge=1, le=4)          # generations per image task
    max_per_draft: int = Field(ge=1, le=20)        # all generations for one draft, regenerations included
    cost_estimate_usd: float = Field(gt=0, le=1)   # reserved per generation; settled at the provider's reported cost
    review_reserve_usd: float = Field(gt=0, le=1)  # headroom kept for the review before a generation is paid for
    aspect_ratio: str
    resolution: str
    max_width: int = Field(ge=400, le=4000)
    max_bytes: int = Field(ge=20_000, le=2_000_000)
    display_width: int = Field(ge=200, le=800)     # width in the email
    max_words: int = Field(ge=8, le=60)            # all text in the image: pictures and icons carry the story
    min_readability: int = Field(ge=1, le=5)
    min_match: int = Field(ge=1, le=5)
    brief_tier: str
    brief_max_tokens: int = Field(ge=500)
    review_tier: str
    review_max_tokens: int = Field(ge=500)
    automation_solutions: list[str]                # recommended solution kinds whose steps may carry the "Automated" badge


class OutreachConfig(StrictModel):
    model_tier: str
    max_tokens: int = Field(ge=500)
    max_words: int = Field(ge=20, le=200)          # FR-11 default 80
    strong_evidence_score: int = Field(ge=0, le=10)   # L3 "strong evidence": evidence-quality dimension at least this
    urgency_terms: list[str]                       # blocked unless urgency is evidenced (no fabricated urgency)
    roi_terms: list[str]                           # blocked unless economics were computed (no unsupported ROI)
    source_terms: list[str]                        # always blocked: review sites, ratings and review counts (operator, 2026-12-09)
    max_paragraph_words: int = Field(ge=10, le=200)   # short paragraphs separated by blank lines
    images: ImagesConfig
    ranking: RankingConfig


class SendingConfig(StrictModel):
    campaign_daily_limit: int = Field(ge=0, le=60)      # never above the global hard maximum
    verified_max_age_days: int = Field(ge=1, le=365)
    company_gap_days: int = Field(ge=0, le=365)


class PasteConfig(StrictModel):
    """D-069: reading companies from pasted text."""
    model_tier: str
    max_tokens: int = Field(ge=500)
    max_chars: int = Field(ge=1000, le=100000)     # longer text is refused, not cut


class EngineConfig(StrictModel):
    budgets: BudgetDefaults
    screening: ScreeningConfig
    buyers: BuyersConfig
    linkedin: LinkedInConfig
    outreach: OutreachConfig
    sending: SendingConfig
    paste: PasteConfig
    provider_attempts: int = Field(ge=1, le=5)    # tries per provider before moving to an alternative
    task_attempts: int = Field(ge=1, le=10)       # runs per task before dead letter
    lease_seconds: int = Field(ge=30)
    parallel_tasks: int = Field(default=1, ge=1, le=8)   # D-079: tasks run at the same time by the worker

    @classmethod
    def load(cls, policy: PolicyConfig | None = None) -> "EngineConfig":
        policy = policy or PolicyConfig.load()
        data = policy.get("engine")
        if not data:
            raise ValueError("config/default.yaml has no `engine:` section")
        return cls.parse_json(data)
