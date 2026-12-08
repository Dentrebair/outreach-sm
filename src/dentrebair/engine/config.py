"""Engine settings from config/default.yaml (`engine:`), validated strictly at load so a bad value fails fast."""
from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from dentrebair.config import PolicyConfig
from dentrebair.engine.base import StrictModel
from dentrebair.engine.enums import GapKind, PlaybookId, Stage


class BudgetDefaults(StrictModel):
    company_usd: Decimal = Field(ge=0)
    campaign_usd: Decimal = Field(ge=0)
    sourcing_usd: Decimal = Field(ge=0)
    company_searches: int = Field(ge=0)
    company_reserve_usd: Decimal = Field(ge=0)
    stage_searches: dict[Stage, int]

    @model_validator(mode="after")
    def _ceilings(self) -> "BudgetDefaults":
        if any(v < 0 for v in self.stage_searches.values()):
            raise ValueError("stage search ceilings must be >= 0")
        if self.company_reserve_usd >= self.company_usd:
            raise ValueError("the verification and buyer reserve must be smaller than the company budget")
        return self


DIMENSIONS = ("commercial_viability", "operational_complexity", "momentum")


class ScreeningConfig(StrictModel):
    weights: dict[str, int]
    required: list[str]
    proceed_score: Decimal = Field(ge=0, le=100)
    min_coverage: Decimal = Field(ge=0, le=1)
    momentum_window_days: int = Field(ge=1)
    monitor_review_days: int = Field(ge=1)
    google_reviews_min_count: int = Field(ge=0)
    model_tier: str
    max_tokens: int = Field(ge=200)
    homepage_chars: int = Field(ge=500)
    indeed_limit: int = Field(ge=1, le=50)

    @model_validator(mode="after")
    def _dimensions(self) -> "ScreeningConfig":
        if set(self.weights) != set(DIMENSIONS) or any(w <= 0 for w in self.weights.values()):
            raise ValueError(f"screening weights must be positive and cover exactly {DIMENSIONS} (D-043)")
        if not set(self.required) <= set(DIMENSIONS):
            raise ValueError("required dimensions must be screening dimensions")
        return self


OPPORTUNITY_DIMENSIONS = ("evidence_quality", "commercial_value", "awareness_intent", "technical_feasibility", "urgency",
                          "trust_potential", "delivery_economics", "reusable_potential")


class ResearchConfig(StrictModel):
    weights: dict[str, int]
    required: list[str]
    enrichment_threshold: Decimal = Field(ge=0, le=100)
    max_queries: int = Field(ge=0, le=5)
    results_per_query: int = Field(ge=1, le=10)
    model_tier: str
    plan_max_tokens: int = Field(ge=200)
    max_tokens: int = Field(ge=500)
    max_sources: dict[str, int]
    merge_similarity: Decimal = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _dimensions(self) -> "ResearchConfig":
        if set(self.weights) != set(OPPORTUNITY_DIMENSIONS) or any(w <= 0 for w in self.weights.values()):
            raise ValueError(f"opportunity weights must be positive and cover exactly {OPPORTUNITY_DIMENSIONS} (CR-001 §7)")
        if not set(self.required) <= set(OPPORTUNITY_DIMENSIONS):
            raise ValueError("required dimensions must be opportunity dimensions")
        return self


class PlaybookConfig(StrictModel):
    routing: dict[GapKind, PlaybookId]
    searching: list[PlaybookId]
    order: list[PlaybookId]
    max_activations: int = Field(ge=0, le=3)
    max_searches: int = Field(ge=0, le=3)
    results_per_query: int = Field(ge=1, le=10)
    estimated_usd: dict[Literal["search", "template"], Decimal]
    fresh_days: int = Field(ge=1)
    auto_exception: bool
    model_tier: str
    max_tokens: int = Field(ge=500)

    @model_validator(mode="after")
    def _table(self) -> "PlaybookConfig":
        if sorted(self.order) != sorted(PlaybookId) or len(set(self.order)) != len(self.order):
            raise ValueError("playbook order must list every playbook exactly once")
        if set(self.searching) - {PlaybookId.PB01, PlaybookId.PB02, PlaybookId.PB06}:
            raise ValueError("only PB-01, PB-02 and PB-06 may search (D-042, AT-25)")
        if set(self.estimated_usd) != {"search", "template"} or any(v < 0 for v in self.estimated_usd.values()):
            raise ValueError("estimated_usd needs non-negative search and template estimates")
        return self

    def mode(self, playbook: PlaybookId) -> Literal["search", "template"]:
        return "search" if playbook in self.searching else "template"


class VerificationConfig(StrictModel):
    model_tier: str
    max_tokens: int = Field(ge=500)
    max_searches: int = Field(ge=0, le=2)        # CR-001 §11: at most two contradiction-focused searches
    results_per_query: int = Field(ge=1, le=10)


class CostRange(StrictModel):
    low: Decimal = Field(ge=0)
    base: Decimal = Field(ge=0)
    high: Decimal = Field(ge=0)


class SolutionsConfig(StrictModel):
    model_tier: str
    max_tokens: int = Field(ge=500)
    implementation_cost_usd: CostRange | None    # operator's delivery price; unknown blocks payback (D-050)


class EngineConfig(StrictModel):
    budgets: BudgetDefaults
    screening: ScreeningConfig
    research: ResearchConfig
    playbooks: PlaybookConfig
    verification: VerificationConfig
    solutions: SolutionsConfig
    provider_attempts: int = Field(ge=1, le=5)    # tries per provider before moving to an alternative
    task_attempts: int = Field(ge=1, le=10)       # runs per task before dead letter
    lease_seconds: int = Field(ge=30)

    @classmethod
    def load(cls, policy: PolicyConfig | None = None) -> "EngineConfig":
        policy = policy or PolicyConfig.load()
        data = policy.get("engine")
        if not data:
            raise ValueError("config/default.yaml has no `engine:` section")
        return cls.parse_json(data)
