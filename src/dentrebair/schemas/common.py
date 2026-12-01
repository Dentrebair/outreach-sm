from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    """Base for LLM-facing schemas: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


class EvidenceClass(StrEnum):
    VERIFIED_FACT = "VERIFIED_FACT"              # stated by the company / authoritative source, excerpt verified
    REPORTED_EXPERIENCE = "REPORTED_EXPERIENCE"  # customer review, employee post, interview
    SUPPORTED_INFERENCE = "SUPPORTED_INFERENCE"  # reasoned from cited evidence
    HYPOTHESIS = "HYPOTHESIS"                    # plausible, not supported by evidence
    UNKNOWN = "UNKNOWN"

    @property
    def is_evidential(self) -> bool:
        return self in (EvidenceClass.VERIFIED_FACT, EvidenceClass.REPORTED_EXPERIENCE)


class TemporalStatus(StrEnum):
    CURRENT = "CURRENT"
    HISTORICAL = "HISTORICAL"
    RESOLVED = "RESOLVED"
    UNKNOWN = "UNKNOWN"


class Basis(StrEnum):
    CONFIRMED = "CONFIRMED"   # supported by cited evidence
    ASSUMED = "ASSUMED"       # industry knowledge / reconstruction


class Level(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class Claim(Strict):
    text: str
    classification: EvidenceClass
    evidence_refs: list[str] = Field(default_factory=list, description="Evidence handles such as E3")
    confidence: float = Field(ge=0, le=1)


class Range(Strict):
    low: float
    central: float
    high: float

    @model_validator(mode="after")
    def _ordered(self) -> "Range":
        if not (self.low <= self.central <= self.high):
            raise ValueError(f"range must satisfy low <= central <= high, got {self.low}/{self.central}/{self.high}")
        return self


class FractionRange(Range):
    @model_validator(mode="after")
    def _unit(self) -> "FractionRange":
        if self.low < 0 or self.high > 1:
            raise ValueError("fraction range must be within [0, 1]")
        return self
