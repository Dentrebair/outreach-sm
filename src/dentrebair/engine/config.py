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
    stage_searches: dict[Stage, int]

    @model_validator(mode="after")
    def _ceilings(self) -> "BudgetDefaults":
        if any(v < 0 for v in self.stage_searches.values()):
            raise ValueError("stage search ceilings must be >= 0")
        return self


class EngineConfig(StrictModel):
    budgets: BudgetDefaults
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
