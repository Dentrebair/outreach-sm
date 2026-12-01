"""Discovery, evidence, investigation and process-reconstruction artifacts."""
from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import Field

from dentrebair.schemas.common import Basis, Claim, EvidenceClass, Strict, TemporalStatus


class SignalType(StrEnum):
    SEASONAL_DEMAND = "SEASONAL_DEMAND"
    ORDER_VOLUME_GROWTH = "ORDER_VOLUME_GROWTH"
    OPERATIONAL_BOTTLENECK = "OPERATIONAL_BOTTLENECK"
    MANUAL_REPETITIVE_WORK = "MANUAL_REPETITIVE_WORK"
    CUSTOMER_COMPLAINTS = "CUSTOMER_COMPLAINTS"
    LABOUR_INTENSIVE_HIRING = "LABOUR_INTENSIVE_HIRING"
    COST_MARGIN_PRESSURE = "COST_MARGIN_PRESSURE"
    EXPANSION = "EXPANSION"
    CAPACITY_CONSTRAINT = "CAPACITY_CONSTRAINT"
    SUPPLY_FULFILMENT_COMPLEXITY = "SUPPLY_FULFILMENT_COMPLEXITY"


# ----------------------------------------------------------------- discovery
class SearchQueryPlan(Strict):
    queries: list[str] = Field(max_length=20)
    rationale: str


class CandidateSignal(Strict):
    type: SignalType
    summary: str
    source_url: str = Field(description="Must be one of the search result URLs provided")
    date: str | None = Field(default=None, description="ISO date if stated in the result, else null")


class Candidate(Strict):
    name: str
    website: str | None = None
    linkedin_url: str | None = None
    country: str | None = Field(default=None, description="ISO 3166-1 alpha-2 if known")
    signals: list[CandidateSignal] = Field(default_factory=list)


class CandidateList(Strict):
    candidates: list[Candidate]


class IdentityCheck(Strict):
    is_company_website: bool
    company_name_on_site: str | None
    matches_candidate: bool
    industry_relevant: bool
    geography_match: bool | None
    size_plausible: bool | None
    commercially_active: bool
    country: str | None = None
    products_services: str | None = None
    supporting_excerpts: list[str] = Field(default_factory=list, max_length=5)
    notes: str = ""


# ----------------------------------------------------------------- evidence
class ExtractedEvidence(Strict):
    claim: str
    excerpt: str = Field(description="Verbatim quote from the source, 1-3 sentences")
    classification: EvidenceClass
    temporal_status: TemporalStatus
    topic: str = Field(description="products|customers|revenue|challenge|process|technology|people|growth|resolution|other")
    observed_date: date | None = None
    confidence: float = Field(ge=0, le=1)


class EvidenceExtraction(Strict):
    page_published_date: date | None = None
    is_about_target_company: bool
    items: list[ExtractedEvidence] = Field(default_factory=list, max_length=15)


class ResearchPlan(Strict):
    queries: list[str] = Field(max_length=10)
    rationale: str


# ----------------------------------------------------------------- investigation
class Challenge(Strict):
    ref: str = Field(description="C1, C2, ...")
    statement: str
    classification: EvidenceClass
    temporal_status: TemporalStatus
    evidence_refs: list[str]
    affected_process: str
    is_operational: bool = Field(description="False if the issue is a deliberate policy/ethical/strategic choice rather than an operational problem")
    consequences: list[Claim] = Field(default_factory=list)
    resolution_evidence_refs: list[str] = Field(default_factory=list)


class TechItem(Strict):
    name: str
    function_covered: str
    classification: EvidenceClass
    evidence_refs: list[str] = Field(default_factory=list)


class OpenQuestion(Strict):
    question: str
    decision_relevant: bool = Field(description="True only if the answer could change the qualification decision")
    suggested_queries: list[str] = Field(default_factory=list, max_length=3)


class InvestigationReport(Strict):
    products_services: list[Claim]
    customers: list[Claim]
    revenue_model: Claim | None = None
    challenges: list[Challenge]
    existing_technology: list[TechItem]
    historical_or_resolved: list[Claim] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    summary: str


# ----------------------------------------------------------------- process reconstruction
class ProcessActivity(Strict):
    ref: str = Field(description="A1, A2, ...")
    name: str
    role: str
    department: str
    system: str | None = None
    is_manual: bool
    is_decision: bool = False
    is_approval: bool = False
    basis: Basis
    evidence_refs: list[str] = Field(default_factory=list)
    existing_automation_fraction: float = Field(ge=0, le=1, description="Share of this activity already automated by existing tools")
    existing_automation_tech: list[str] = Field(default_factory=list)


class Effect(Strict):
    order: int = Field(ge=1, le=2)
    department: str
    description: str
    classification: EvidenceClass
    evidence_refs: list[str] = Field(default_factory=list)


class RootCause(Strict):
    statement: str
    classification: EvidenceClass
    evidence_refs: list[str] = Field(default_factory=list)
    alternative_explanations: list[str] = Field(default_factory=list)


class ProcessModel(Strict):
    challenge_ref: str
    process_name: str
    objective: str
    trigger: str
    inputs: list[str]
    outputs: list[str]
    roles: list[str]
    systems: list[str]
    activities: list[ProcessActivity]
    dependencies: list[str] = Field(default_factory=list)
    exceptions: list[str] = Field(default_factory=list)
    bottlenecks: list[str] = Field(default_factory=list)
    failure_modes: list[str] = Field(default_factory=list)
    root_cause: RootCause
    effects: list[Effect] = Field(default_factory=list)
    material_uncertainties: list[str] = Field(default_factory=list)
