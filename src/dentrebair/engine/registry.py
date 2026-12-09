"""Static archetype registry (D-030): industries with Maps search terms, and archetype profiles.

Its content is an industry assumption, never a company fact. Matching a company to an industry from its Maps
categories is an inference and is stored as such (engine_companies.industry).
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from dentrebair.engine.base import StrictModel
from dentrebair.engine.enums import Lens
from dentrebair.engine.intelligence import IndustryIntelligence, load_taxonomy

PATH = Path(__file__).with_name("registry.yaml")


class Archetype(StrictModel):
    label: str
    lenses: list[Lens] = Field(min_length=1, max_length=4)
    workflows: list[str] = Field(min_length=1)
    constraints: list[str]
    priority_lenses: list[str]
    economic_drivers: list[str]
    existing_software: list[str]
    non_ai_alternatives: list[str]
    evidence_needed: list[str] = Field(min_length=1)


class Industry(StrictModel):
    label: str
    maps_terms: list[str] = Field(min_length=1)
    category_keywords: list[str] = Field(min_length=1)
    archetypes: list[str] = Field(min_length=1)
    intelligence: IndustryIntelligence = Field(default_factory=IndustryIntelligence)


class Registry(StrictModel):
    basis: Literal["industry_assumption"]
    archetypes: dict[str, Archetype]
    industries: dict[str, Industry]

    @model_validator(mode="after")
    def _known_archetypes(self) -> "Registry":
        for key, ind in self.industries.items():
            unknown = set(ind.archetypes) - set(self.archetypes)
            if unknown:
                raise ValueError(f"industry {key} names unknown archetypes {sorted(unknown)}")
            tax = load_taxonomy()
            for kind, ids in (("pattern", ind.intelligence.patterns), ("economic", ind.intelligence.economic),
                              ("urgency", ind.intelligence.urgency)):
                wrong = [m for m in ids if tax.kind(m) != kind]
                if wrong:
                    raise ValueError(f"industry {key}: {wrong} are not {kind} modules")
        return self

    def priorities(self, industry: str | None) -> IndustryIntelligence:
        """An industry's research priorities (D-054); empty for an unknown or unmapped industry."""
        ind = self.industries.get(industry or "")
        return ind.intelligence if ind else IndustryIntelligence()

    def match_industry(self, categories: list[str], search_term: str | None = None) -> str | None:
        """The industry whose keywords match the most Maps categories (ties: registry order). None if nothing matches."""
        texts = [c.lower() for c in categories] + ([search_term.lower()] if search_term else [])
        best, best_hits = None, 0
        for key, ind in self.industries.items():
            hits = sum(1 for t in texts for kw in ind.category_keywords if kw in t)
            if hits > best_hits:
                best, best_hits = key, hits
        return best


@lru_cache(maxsize=1)
def load_registry(path: Path = PATH) -> Registry:
    return Registry.parse_json(yaml.safe_load(path.read_text(encoding="utf-8")))
