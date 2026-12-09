"""Services and proof registry (FR-09, D-013, D-050, D-051). Proof (case studies and guides) is the only proof trust may
cite (AT-36); anything proposed is labelled proposed (AT-37). The services are a plain list: not linked to proof, and
not a limit on what a solution may need (D-051)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field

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


class Page(StrictModel):
    """A page on dentrebair.com/automation (D-060): an industry overview or one workflow, in the site's own words."""
    title: str
    industry: str | None
    url: str = Field(pattern=r"^https://dentrebair\.com/")
    about: str


class Defaults(StrictModel):
    prerequisites: str | None
    integrations: str | None
    limitations: str | None
    security: str | None
    operator_confirmed: bool


class CapabilityRegistry(StrictModel):
    site: str
    capabilities: dict[str, str]                     # key -> label
    capability_defaults: Defaults
    case_studies: dict[str, CaseStudy]
    guides: dict[str, Guide]
    pages: dict[str, Page]

    def service(self, name: str) -> str | None:
        """The listed service key for a key or label (case and spacing ignored), or None."""
        n = " ".join(name.lower().replace("_", " ").split())
        return next((k for k, label in self.capabilities.items()
                     if n in (" ".join(k.replace("_", " ").split()), label.lower())), None)

    def proof(self, kind: Literal["case_study", "guide"], key: str | None) -> dict | None:
        """The registry entry, or None when it does not exist."""
        table = self.case_studies if kind == "case_study" else self.guides
        item = table.get(key or "")
        return None if item is None else {"key": key, **item.to_json()}

    def link_options(self, *, overview: bool = True) -> dict[str, dict[str, str]]:
        """Every page a workflow image may open (D-060): key -> {url, line}. Pages, then case studies, then guides.
        `overview=False` leaves out the all-industries page (industry None): it matches no problem, so the image plan
        never picks it; with no match the image has no link (operator, 2026-12-09). The operator may still choose it."""
        out = {k: {"url": p.url, "line": f"{p.industry or 'All industries'} - {p.title}: {p.about}"}
               for k, p in self.pages.items() if overview or p.industry is not None}
        out |= {k: {"url": c.url, "line": f"Case study, {c.industry} - {c.company}: {c.title}"} for k, c in self.case_studies.items()}
        out |= {k: {"url": g.url, "line": f"Guide - {g.title or k}"} for k, g in self.guides.items()}
        return out

    def summary(self) -> str:
        """Plain listing for the solution prompt."""
        lines = ["Listed services (key: label):"]
        lines += [f"- {k}: {label}" for k, label in self.capabilities.items()]
        lines.append("Case studies (key: company, place, industry, title):")
        lines += [f"- {k}: {c.company}, {c.place}, {c.industry}, {c.title}" for k, c in self.case_studies.items()]
        lines.append("Guides (key: title):")
        lines += [f"- {k}: {g.title or k}" for k, g in self.guides.items()]
        return "\n".join(lines)


@lru_cache(maxsize=1)
def load_capabilities() -> CapabilityRegistry:
    return CapabilityRegistry.parse_json(yaml.safe_load(PATH.read_text(encoding="utf-8")))
