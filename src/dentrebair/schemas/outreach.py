"""Contacts, outreach drafts and evaluations."""
from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from dentrebair.schemas.common import Strict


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
