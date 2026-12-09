"""Intelligence taxonomy (PRD amendment v2, D-054): discovery playbooks, diagnostic patterns, economic and urgency
modules. Patterns guide reasoning only; economic and urgency modules name the playbook that runs them when code routes
a gap to it. Mapping a module to an opportunity is never execution.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from dentrebair.engine.base import StrictModel
from dentrebair.engine.enums import PlaybookId

PATH = Path(__file__).with_name("intelligence.yaml")
Kind = Literal["pattern", "economic", "urgency"]


class Module(StrictModel):
    name: str
    investigation: str
    playbook: PlaybookId | None = None


class Taxonomy(StrictModel):
    discovery: dict[PlaybookId, Module]
    patterns: dict[str, Module]
    economic: dict[str, Module]
    urgency: dict[str, Module]
    value_first: dict[PlaybookId, Module]

    @model_validator(mode="after")
    def _ids(self) -> "Taxonomy":
        for prefix, table in (("DP-", self.patterns), ("EM-", self.economic), ("UM-", self.urgency)):
            for key, m in table.items():
                if not key.startswith(prefix):
                    raise ValueError(f"{key} is listed with the {prefix} modules")
                if prefix == "DP-" and m.playbook is not None:
                    raise ValueError(f"{key}: diagnostic patterns never run on their own")
                if prefix != "DP-" and m.playbook is None:
                    raise ValueError(f"{key}: economic and urgency modules name the playbook that runs them")
        return self

    def kind(self, module: str) -> Kind | None:
        return ("pattern" if module in self.patterns else "economic" if module in self.economic
                else "urgency" if module in self.urgency else None)

    def module(self, module: str) -> Module | None:
        return self.patterns.get(module) or self.economic.get(module) or self.urgency.get(module)

    def tag(self, playbook: PlaybookId | str) -> str | None:
        """The amendment's ID for a playbook (PB-05 -> EM-01), if it has one."""
        for table in (self.economic, self.urgency):
            for key, m in table.items():
                if m.playbook == playbook:
                    return key
        return None

    def playbook_label(self, playbook: PlaybookId | str) -> str:
        tag = self.tag(playbook)
        return f"{playbook} ({tag})" if tag else str(playbook)

    def describe(self) -> str:
        """The taxonomy as prompt text."""
        lines = ["Diagnostic patterns (lenses for reasoning, never research tasks):"]
        lines += [f"- {k} {m.name}: {m.investigation}" for k, m in self.patterns.items()]
        lines.append("Economic modules:")
        lines += [f"- {k} {m.name}: {m.investigation}" for k, m in self.economic.items()]
        lines.append("Urgency modules (never invent a deadline, purchasing window or financial pressure):")
        lines += [f"- {k} {m.name}: {m.investigation}" for k, m in self.urgency.items()]
        return "\n".join(lines)


class IndustryIntelligence(StrictModel):
    """An industry's research priorities (amendment v2 §6): guidance, never a restriction or a company fact."""

    patterns: list[str] = Field(default_factory=list, max_length=9)
    economic: list[str] = Field(default_factory=list, max_length=4)
    urgency: list[str] = Field(default_factory=list, max_length=3)

    def modules(self) -> list[str]:
        return [*self.patterns, *self.economic, *self.urgency]


@lru_cache(maxsize=1)
def load_taxonomy(path: Path = PATH) -> Taxonomy:
    return Taxonomy.parse_json(yaml.safe_load(path.read_text(encoding="utf-8")))
