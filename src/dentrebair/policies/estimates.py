"""Savings figures the agent may state: computed only from its own workload model, always labelled as an estimate.

The range runs from the conservative to the central automation scope applied to the remaining monthly manual
workload. Drafts and infographics may quote this exact phrase; any other number is an unsupported figure.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SavingsEstimate:
    low_hours: int
    high_hours: int
    phrase: str          # e.g. "an estimated 40-60 staff hours a month"
    basis: str           # shown to the operator, not required in the email


def _round(h: float) -> int:
    if h >= 20:
        return int(round(h / 5.0) * 5)
    return int(round(h))


def savings_estimate(scope: dict, min_hours: int = 2) -> SavingsEstimate | None:
    """scope: the ScopeResult dict stored in the qualification artifact."""
    remaining = float(scope.get("remaining_manual_minutes") or 0)
    cons, cen = scope.get("conservative_pct"), scope.get("central_pct")
    if remaining <= 0 or cons is None or cen is None or not scope.get("credible", False):
        return None
    lo, hi = _round(remaining * float(cons) / 100 / 60), _round(remaining * float(cen) / 100 / 60)
    if hi < min_hours:
        return None
    lo = max(lo, 1)
    phrase = f"an estimated {hi} staff hours a month" if lo >= hi else f"an estimated {lo}-{hi} staff hours a month"
    basis = (f"{remaining / 60:.0f} manual hours a month remain in the process after simplification; "
             f"automatable share {float(cons):.0f}% (conservative) to {float(cen):.0f}% (central)")
    return SavingsEstimate(lo, hi, phrase, basis)
