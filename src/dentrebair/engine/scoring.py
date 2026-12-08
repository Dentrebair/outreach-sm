"""Screening output schema and the code that scores and routes it (D-043, D-046).

The model rates each of the three dimensions 0-10 or leaves it null, citing evidence labels. Code then:
  * nulls any score that cites no real evidence label (an unknown stays unknown, AT-01);
  * nulls momentum unless it cites evidence dated within the momentum window (AT-65);
  * computes score = sum(score/10 x weight) / sum(known weights) x 100, null when nothing is known (AT-02);
  * computes coverage = known weight / total weight;
  * routes: research, deprioritised, targeted_search, insufficient_evidence or monitor.
Review counts and website quality never enter the arithmetic (AT-07).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import Field

from dentrebair.engine.base import StrictModel
from dentrebair.engine.config import DIMENSIONS, ScreeningConfig


class DimensionAssessment(StrictModel):
    score: int | None = Field(ge=0, le=10)
    rationale: str = Field(max_length=600)
    evidence: list[str] = Field(default_factory=list, max_length=12)


class ScreeningOutput(StrictModel):
    """Exactly the three D-043 dimensions; anything else (solution fit, expenditure, buyer access) is refused (AT-66)."""

    commercial_viability: DimensionAssessment
    operational_complexity: DimensionAssessment
    momentum: DimensionAssessment
    promising_signal: str | None = Field(max_length=400)
    promising_signal_evidence: list[str] = Field(default_factory=list, max_length=6)
    targeted_query: str | None = Field(max_length=200)


Route = Literal["research", "deprioritised", "targeted_search", "insufficient_evidence", "monitor"]


@dataclass
class Grounded:
    dimensions: dict[str, dict]
    notes: list[str] = field(default_factory=list)
    promising_signal: str | None = None
    targeted_query: str | None = None


def ground(out: ScreeningOutput, *, labels: set[str], dated: dict[str, dt.date | None], today: dt.date,
           cfg: ScreeningConfig) -> Grounded:
    """Keep only scores backed by real evidence labels. `dated` maps label -> published date."""
    g = Grounded(dimensions={})
    window_start = today - dt.timedelta(days=cfg.momentum_window_days)
    for name in DIMENSIONS:
        d: DimensionAssessment = getattr(out, name)
        cited = [e for e in d.evidence if e in labels]
        unknown = [e for e in d.evidence if e not in labels]
        if unknown:
            g.notes.append(f"{name}: cited labels that do not exist were ignored: {', '.join(unknown)}")
        score = d.score
        if score is not None and not cited:
            g.notes.append(f"{name}: score {score} cited no evidence, recorded as unknown")
            score = None
        if name == "momentum" and score is not None:
            recent = [e for e in cited if (dated.get(e) is not None and window_start <= dated[e] <= today)]
            if not recent:
                g.notes.append(f"momentum: no cited evidence dated within {cfg.momentum_window_days} days, recorded as unknown")
                score = None
            cited = recent if score is not None else cited
        g.dimensions[name] = {"score": score, "rationale": d.rationale, "evidence": cited}
    signal_cited = [e for e in out.promising_signal_evidence if e in labels]
    if out.promising_signal and signal_cited and out.targeted_query and out.targeted_query.strip():
        g.promising_signal, g.targeted_query = out.promising_signal, out.targeted_query.strip()
    elif out.promising_signal:
        g.notes.append("promising signal ignored: it needs cited evidence and a targeted query")
    return g


def compute(dimensions: dict[str, dict], cfg: ScreeningConfig) -> tuple[Decimal | None, Decimal]:
    """(score 0-100 or None, coverage 0-1)."""
    return weighted(dimensions, cfg.weights)


def weighted(dimensions: dict[str, dict], weights: dict[str, int]) -> tuple[Decimal | None, Decimal]:
    """Score normalised over the known weights, and coverage = known weight / total weight. Nothing known -> None."""
    known = {k: v["score"] for k, v in dimensions.items() if v["score"] is not None}
    total = sum(weights.values())
    known_w = sum(weights[k] for k in known)
    coverage = (Decimal(known_w) / Decimal(total)).quantize(Decimal("0.001"), ROUND_HALF_UP)
    if not known:
        return None, coverage
    raw = sum(Decimal(s) / 10 * weights[k] for k, s in known.items()) / Decimal(known_w) * 100
    return raw.quantize(Decimal("0.1"), ROUND_HALF_UP), coverage


def route(dimensions: dict[str, dict], score: Decimal | None, coverage: Decimal, cfg: ScreeningConfig, *,
          targeted_query: str | None, followup_done: bool) -> Route:
    required_known = all(dimensions[k]["score"] is not None for k in cfg.required)
    if required_known and coverage >= cfg.min_coverage and score is not None:
        return "research" if score >= cfg.proceed_score else "deprioritised"
    if followup_done:
        return "monitor"                      # still missing after the one targeted search (AT-05)
    return "targeted_search" if targeted_query else "insufficient_evidence"
