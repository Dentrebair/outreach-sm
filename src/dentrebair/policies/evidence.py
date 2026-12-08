"""Evidence integrity rules.

The model must quote; the code checks that the quote exists in the retrieved source. A claim
whose quote cannot be found is downgraded to HYPOTHESIS, so fabricated or paraphrased
"evidence" can never satisfy an evidential gate.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

from dentrebair.schemas.common import EvidenceClass, TemporalStatus

_QUOTES = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "}


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    for a, b in _QUOTES.items():
        text = text.replace(a, b)
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def excerpt_in_source(excerpt: str, content: str, min_chars: int = 20) -> bool:
    """True if the excerpt appears in the source (whitespace/case/quote-normalised).

    Ellipses inside a quote are allowed: each fragment must appear, in order.
    """
    ex = normalise(excerpt)
    body = normalise(content)
    if len(ex.replace(".", "").strip()) < min_chars or not body:
        return False
    fragments = [f.strip(" .") for f in re.split(r"\.\.\.|…", ex) if len(f.strip(" .")) >= 8]
    if not fragments:
        return False
    pos = 0
    for frag in fragments:
        idx = body.find(frag, pos)
        if idx < 0:
            return False
        pos = idx + len(frag)
    return True


@dataclass
class EvidenceRecord:
    """Deterministic view of a stored evidence row, used by the policy layer."""

    ref: str
    url: str
    claim: str
    excerpt: str
    classification: EvidenceClass
    temporal_status: TemporalStatus
    observed_date: date | None
    confidence: float
    excerpt_verified: bool
    injection_flagged: bool = False

    @property
    def usable(self) -> bool:
        """Can support an evidential claim."""
        return self.excerpt_verified and self.classification.is_evidential

    def is_recent(self, recency_days: int | None, today: date | None = None) -> bool | None:
        if recency_days is None:
            return True                 # no date limit
        if self.observed_date is None:
            return None
        today = today or date.today()
        return self.observed_date >= today - timedelta(days=recency_days)


def apply_verification(classification: EvidenceClass, confidence: float, verified: bool, cap: float) -> tuple[EvidenceClass, float]:
    """Downgrade unverifiable evidence."""
    if verified:
        return classification, confidence
    if classification in (EvidenceClass.VERIFIED_FACT, EvidenceClass.REPORTED_EXPERIENCE, EvidenceClass.SUPPORTED_INFERENCE):
        classification = EvidenceClass.HYPOTHESIS
    return classification, min(confidence, cap)


def effective_claim_class(claimed: EvidenceClass, refs: list[str], evidence: dict[str, EvidenceRecord]) -> EvidenceClass:
    """A claim is only as strong as its usable evidence.

    VERIFIED_FACT / REPORTED_EXPERIENCE require at least one usable cited item;
    SUPPORTED_INFERENCE requires at least one verified cited item; otherwise HYPOTHESIS.
    """
    cited = [evidence[r] for r in refs if r in evidence]
    if claimed.is_evidential:
        if any(e.usable for e in cited):
            return claimed
        if any(e.excerpt_verified for e in cited):
            return EvidenceClass.SUPPORTED_INFERENCE
        return EvidenceClass.HYPOTHESIS
    if claimed == EvidenceClass.SUPPORTED_INFERENCE:
        return claimed if any(e.excerpt_verified for e in cited) else EvidenceClass.HYPOTHESIS
    return claimed


def challenge_support(claimed: EvidenceClass, refs: list[str], evidence: dict[str, EvidenceRecord]) -> tuple[bool, str]:
    """Is a business challenge established by evidence?

    A challenge is usually a synthesis (a customer review plus a job post), so the model may rightly label it a
    SUPPORTED_INFERENCE. It is established when the model does not call it a hypothesis AND it cites at least one
    usable item: a verified quote classed as VERIFIED_FACT or REPORTED_EXPERIENCE that is not historical/resolved.
    """
    if claimed in (EvidenceClass.HYPOTHESIS, EvidenceClass.UNKNOWN):
        return False, f"challenge is labelled {claimed.value.lower()}"
    usable = [evidence[r] for r in refs if r in evidence and evidence[r].usable
              and evidence[r].temporal_status not in (TemporalStatus.HISTORICAL, TemporalStatus.RESOLVED)]
    if not usable:
        return False, "no verified fact or reported experience supports the challenge"
    return True, f"supported by {', '.join(e.ref for e in usable)} ({claimed.value.lower()})"


def unknown_refs(refs: list[str], evidence: dict[str, EvidenceRecord]) -> list[str]:
    return [r for r in refs if r not in evidence]
