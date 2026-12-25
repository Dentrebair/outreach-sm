"""Contacts, outreach drafts and evaluations."""
from __future__ import annotations

from enum import StrEnum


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
