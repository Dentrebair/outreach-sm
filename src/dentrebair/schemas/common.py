from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    """Base for LLM-facing schemas: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


class Basis(StrEnum):
    CONFIRMED = "CONFIRMED"   # supported by cited evidence
    ASSUMED = "ASSUMED"       # industry knowledge / reconstruction


