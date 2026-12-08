"""The operator's master configuration: defaults for new campaigns and what Dentrebair offers.

Edited on the Playbooks page and stored in system_controls('master_config'). New campaigns are prefilled from it
(each campaign keeps its own copy in its params); `services_offered` is given to the playbook builder and the
scope-design step so proposals stay within what Dentrebair sells.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

KEY = "master_config"


class MasterConfig(BaseModel):
    target_countries: str = Field(default="All countries", max_length=300)
    industries: str = Field(default="All relevant industries", max_length=300)
    company_size: str = Field(default="1-50 employees", max_length=100)
    research_days: int | None = Field(default=30, ge=7, le=1825)     # preferred evidence age; None: no preference
    services_offered: str = Field(default="AI automation, agentic workflows, system integration and business process optimization",
                                  max_length=1000)
    companies_per_campaign: int = Field(default=20, ge=1, le=500)

    @field_validator("research_days", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        return None if v in ("", None, 0, "0") else v

    def timeframe(self) -> str:
        return f"prefer evidence from the last {self.research_days} days" if self.research_days else "no date preference"

    def geography(self) -> str:
        """For the campaign form: blank means no country filter."""
        t = self.target_countries.strip()
        return "" if not t or t.lower().startswith("all") else t


def load(repo) -> MasterConfig:
    row = repo.get_control(KEY)
    return MasterConfig(**(row["value"] if row else {}))


def save(repo, cfg: MasterConfig, actor: str) -> None:
    repo.set_control(KEY, cfg.model_dump(), actor)
