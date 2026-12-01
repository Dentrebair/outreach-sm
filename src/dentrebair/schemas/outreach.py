"""Contacts, outreach drafts and evaluations."""
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from dentrebair.schemas.common import Strict


class Seniority(StrEnum):
    FOUNDER_CEO = "FOUNDER_CEO"
    FUNCTIONAL_DECISION_MAKER = "FUNCTIONAL_DECISION_MAKER"
    ONE_LEVEL_BELOW = "ONE_LEVEL_BELOW"
    OPERATIONAL_CHAMPION = "OPERATIONAL_CHAMPION"


class IdentifiedContact(Strict):
    full_name: str
    role: str
    seniority: Seniority
    relevance_to_challenge: str
    linkedin_url: str | None = Field(default=None, description="Only a URL present in the provided results")
    source_urls: list[str] = Field(description="Result URLs that name this person with this role")
    role_excerpt: str = Field(description="Verbatim text naming the person and role")
    recent_relevant_posts: list[str] = Field(default_factory=list, description="Post URLs present in the results")


class ContactList(Strict):
    contacts: list[IdentifiedContact] = Field(max_length=8)


class DraftClaim(Strict):
    text: str
    evidence_refs: list[str] = Field(default_factory=list)
    solution_ref: str | None = Field(default=None, description="Automation component or outcome name it relies on")


class EmailDraft(Strict):
    subject: str
    body: str = Field(description="Body only: no signature, no opt-out footer")
    claims: list[DraftClaim]
    cited_urls: list[str] = Field(default_factory=list)


class DimensionScore(Strict):
    score: int = Field(ge=1, le=5)
    note: str


class OutreachEvaluation(Strict):
    factual_accuracy: DimensionScore
    evidence_relevance: DimensionScore
    problem_solution_alignment: DimensionScore
    existing_automation_awareness: DimensionScore
    personalisation: DimensionScore
    outcome_clarity: DimensionScore
    tone_and_clarity: DimensionScore
    factual_errors: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    revision_instructions: list[str] = Field(default_factory=list)


class RuleViolation(BaseModel):
    rule: str
    detail: str


class EvaluationVerdict(BaseModel):
    passed: bool
    deterministic_violations: list[RuleViolation]
    llm_evaluation: dict | None
    failed_dimensions: list[str]
    word_count: int
    evaluator_model: str | None = None


class ReplyClass(StrEnum):
    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    NEUTRAL = "NEUTRAL"
    QUESTION = "QUESTION"
    OUT_OF_OFFICE = "OUT_OF_OFFICE"
    OPT_OUT = "OPT_OUT"


class ReplyClassification(Strict):
    label: ReplyClass
    meeting_requested: bool
    summary: str


# ---------------------------------------------------------------- infographic
class StepKind(StrEnum):
    AUTOMATED = "AUTOMATED"
    HUMAN = "HUMAN"
    DASHBOARD = "DASHBOARD"


class InfographicStep(Strict):
    title: str = Field(description="2-5 words, rendered verbatim")
    caption: str = Field(description="At most 10 words, rendered verbatim")
    kind: StepKind
    visual: str = Field(description="What to draw (industry-specific); NOT rendered as text")


class InfographicBrief(Strict):
    heading: str = Field(description="e.g. 'From Enquiry to Dispatch'; at most 7 words")
    subtitle: str = Field(description="What runs automatically and where people stay involved; at most 16 words")
    steps: list[InfographicStep] = Field(min_length=4, max_length=5)
    dashboard_labels: list[str] = Field(default_factory=list, max_length=4, description="Metric labels only, no numbers")
    customer_journey: list[str] = Field(min_length=3, max_length=5, description="Short labels, e.g. 'Instant response'")
    outcome_line: str = Field(description="Short benefit statement; may quote the approved estimate verbatim")
    alt_text: str = Field(description="One sentence describing the image for screen readers / blocked images")
    industry_visuals: str = Field(description="Industry-specific imagery to use (e.g. forklifts, delivery vans)")


class ImageEvaluation(Strict):
    rendered_text: str = Field(description="All text visible in the image, transcribed")
    text_errors: list[str] = Field(default_factory=list, description="Typos, duplicated words, garbled or cut-off text")
    leaked_instructions: list[str] = Field(default_factory=list, description="Design/prompt instructions rendered as text")
    unsupported_figures: list[str] = Field(default_factory=list, description="Numbers not in the approved text list")
    logos_or_brands: list[str] = Field(default_factory=list)
    automates_human_work: bool = Field(description="True if it implies approvals, negotiations or physical work are automated")
    readability: int = Field(ge=1, le=5, description="At ~600px wide inside an email")
    matches_solution: int = Field(ge=1, le=5)
    revision_notes: list[str] = Field(default_factory=list)
