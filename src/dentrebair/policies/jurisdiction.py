"""Per-country communication policy. Conservative defaults; not legal advice."""
from __future__ import annotations

from enum import StrEnum

from dentrebair.config import PolicyConfig


class JurisdictionRule(StrEnum):
    ALLOW = "allow"
    REVIEW = "review"
    BLOCK = "block"


def rule_for(country: str | None, policy: PolicyConfig) -> JurisdictionRule:
    cfg = policy.get("jurisdictions")
    if country:
        value = cfg["countries"].get(country.strip().upper())
        if value:
            return JurisdictionRule(value)
    return JurisdictionRule(cfg["default"])
