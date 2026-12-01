"""Solution design (LLM output) and qualification result (deterministic)."""
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from dentrebair.schemas.common import FractionRange, Level, Range, Strict


class SimplificationStage(StrEnum):
    ELIMINATE = "ELIMINATE"
    SIMPLIFY = "SIMPLIFY"
    STANDARDISE = "STANDARDISE"


class SimplificationStep(Strict):
    stage: SimplificationStage
    activity_refs: list[str]
    description: str
    elimination_fraction: float = Field(ge=0, le=1, description="Share of the activity's manual workload removed")
    control_preserved: str | None = Field(default=None, description="Business/safety/legal/financial control kept, if any")


class CriterionScore(Strict):
    score: int = Field(ge=0, le=3)
    evidence_refs: list[str] = Field(default_factory=list)
    rationale: str


class AlgorithmAssessment(Strict):
    decision_complexity: CriterionScore
    frequency_scale: CriterionScore
    data_availability: CriterionScore
    measurable_objective: CriterionScore
    identifiable_constraints: CriterionScore
    benefit_over_simpler: CriterionScore
    recommended_algorithm: str | None = Field(default=None, description="Catalogue key, or null if not needed")
    simpler_baseline: str | None = None
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    objective: str | None = None
    expected_improvement: str | None = None


class ActivityWorkload(Strict):
    activity_ref: str
    frequency_per_month: Range
    minutes_per_occurrence: Range
    automatable_fraction: FractionRange = Field(description="Share of remaining manual time realistically automatable")
    residual_review_fraction: FractionRange = Field(description="Share of automated work still needing human review/exceptions")
    integration_feasibility: Level
    assumptions: list[str] = Field(default_factory=list)


class AutomationComponent(Strict):
    name: str
    activity_refs: list[str]
    description: str
    uses_ai: bool
    ai_justification: str | None = Field(default=None, description="Why AI beats deterministic software here; required if uses_ai")
    extends_existing_system: str | None = None


class Outcome(Strict):
    description: str
    measure: str
    linked_challenge_ref: str
    quantified_claim: str | None = Field(default=None, description="Only if directly supported by cited evidence")
    evidence_refs: list[str] = Field(default_factory=list)


class SolutionDesign(Strict):
    challenge_ref: str
    simplification: list[SimplificationStep] = Field(default_factory=list)
    algorithm: AlgorithmAssessment
    workload: list[ActivityWorkload]
    automation: list[AutomationComponent]
    existing_automation_considered: list[str] = Field(description="Existing tools checked for overlap and how the proposal avoids duplicating them")
    required_data: list[str]
    integrations: list[str]
    human_decision_points: list[str]
    expected_outcomes: list[Outcome]
    smallest_useful_implementation: str
    remaining_unknowns: list[str] = Field(default_factory=list)
    estimate_credibility: Level


# ----------------------------------------------------------------- deterministic results
class Decision(StrEnum):
    QUALIFIED = "QUALIFIED"
    ALGORITHM_ONLY = "ALGORITHM_ONLY"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    REJECT = "REJECT"


class GateResult(BaseModel):
    name: str
    passed: bool
    reason: str
    review: bool = False   # failed for lack of information rather than a negative finding


class ActivityScope(BaseModel):
    activity_ref: str
    baseline_manual: float
    eliminated: float
    remaining: float
    newly_automatable: float
    excluded_reason: str | None = None


class ScopeResult(BaseModel):
    baseline_manual_minutes: float
    eliminated_minutes: float
    remaining_manual_minutes: float
    newly_automatable_minutes: float
    central_pct: float | None
    conservative_pct: float | None
    optimistic_pct: float | None
    credible: bool
    issues: list[str] = Field(default_factory=list)
    activities: list[ActivityScope] = Field(default_factory=list)


class AlgorithmResult(BaseModel):
    qualifies: bool
    total: float
    effective_scores: dict[str, int]
    failures: list[str]
    recommended_algorithm: str | None


class QualificationResult(BaseModel):
    challenge_ref: str
    decision: Decision
    reasons: list[str]
    gates: list[GateResult]
    scope: ScopeResult
    algorithm: AlgorithmResult
    redundant_components: list[str] = Field(default_factory=list)
    priority: float | None = None
