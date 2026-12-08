"""Services and proof registry (FR-09, D-013, D-050): the only capabilities a solution may name and the only proof
trust may cite. Anything not here is never claimed (AT-36); anything proposed is labelled proposed (AT-37)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from dentrebair.engine.base import StrictModel

PATH = Path(__file__).with_name("capabilities.yaml")


class Stat(StrictModel):
    value: str
    label: str


class CaseStudy(StrictModel):
    company: str
    place: str
    industry: str
    title: str
    url: str = Field(pattern=r"^https://dentrebair\.com/")
    stats: list[Stat]


class Guide(StrictModel):
    title: str | None
    url: str = Field(pattern=r"^https://dentrebair\.com/")


class Capability(StrictModel):
    label: str
    proof: list[str]
    guides: list[str]


class Defaults(StrictModel):
    prerequisites: str | None
    integrations: str | None
    limitations: str | None
    security: str | None
    operator_confirmed: bool


class CapabilityRegistry(StrictModel):
    site: str
    capabilities: dict[str, Capability]
    capability_defaults: Defaults
    case_studies: dict[str, CaseStudy]
    guides: dict[str, Guide]

    @model_validator(mode="after")
    def _links(self) -> "CapabilityRegistry":
        for key, cap in self.capabilities.items():
            if set(cap.proof) - set(self.case_studies) or set(cap.guides) - set(self.guides):
                raise ValueError(f"capability {key} names proof that is not in the registry")
        return self

    def proof(self, kind: Literal["case_study", "guide"], key: str | None) -> dict | None:
        """The registry entry, or None when it does not exist."""
        table = self.case_studies if kind == "case_study" else self.guides
        item = table.get(key or "")
        return None if item is None else {"key": key, **item.to_json()}

    def summary(self) -> str:
        """Plain listing for the solution prompt."""
        lines = ["Capabilities (key: label; proof; guides):"]
        for k, c in self.capabilities.items():
            lines.append(f"- {k}: {c.label}; proof: {', '.join(c.proof) or 'none'}; guides: {', '.join(c.guides) or 'none'}")
        lines.append("Case studies (key: company, industry, title):")
        lines += [f"- {k}: {c.company}, {c.industry}, {c.title}" for k, c in self.case_studies.items()]
        lines.append("Guides (key: title):")
        lines += [f"- {k}: {g.title or k}" for k, g in self.guides.items()]
        return "\n".join(lines)


@lru_cache(maxsize=1)
def load_capabilities() -> CapabilityRegistry:
    return CapabilityRegistry.parse_json(yaml.safe_load(PATH.read_text(encoding="utf-8")))
