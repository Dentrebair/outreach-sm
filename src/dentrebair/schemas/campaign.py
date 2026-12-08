from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from dentrebair.config import HARD_MAX_GLOBAL, OutreachMode


class CampaignParams(BaseModel):
    industry: str
    business_category: str = ""
    geography: list[str] = Field(default_factory=list, description="Countries/regions, e.g. ['IN', 'Bengaluru']")
    company_size: str = ""
    business_maturity: str = ""
    target_opportunity: str = ""
    seasonal_event: str = ""
    prospect_count: int = Field(default=20, ge=1, le=500)
    # Preferred evidence age: companies with evidence this recent are handled first; older evidence still qualifies.
    evidence_recency_days: int | None = Field(default=30, ge=7, le=1825)
    max_research_cost_per_prospect: float = Field(default=1.5, gt=0)
    max_campaign_cost: float = Field(default=40.0, gt=0)
    max_search_queries_per_prospect: int | None = None
    sending_mode: OutreachMode = OutreachMode.APPROVAL_REQUIRED
    daily_send_limit: int = Field(default=HARD_MAX_GLOBAL, ge=0, le=HARD_MAX_GLOBAL)
    discover_new_companies: bool = True     # False: research only the companies imported from a file
    notes: str = ""
    playbooks: list[str] = Field(default_factory=list, description="Playbook ids this campaign may use; empty = every active playbook")

    @field_validator("geography", mode="before")
    @classmethod
    def _split(cls, v):
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v
