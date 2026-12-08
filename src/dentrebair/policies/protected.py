"""Guards the learning loop against weakening mandatory controls."""
from __future__ import annotations

from dentrebair.config import PolicyConfig

# Always protected, regardless of config contents.
ALWAYS_PROTECTED = (
    "qualification.automation_threshold", "qualification.gates", "evidence", "contacts.eligible_verification_statuses",
    "contacts.max_verification_age_days", "sending", "permissions", "jurisdictions", "protected_keys", "engine",
)


def touches_protected(target_type: str, target_key: str, policy: PolicyConfig) -> str | None:
    """Return the protected key a proposal would modify, or None."""
    if target_type == "PROMPT":
        return None
    keys = set(ALWAYS_PROTECTED) | set(policy.get("protected_keys", []) or [])
    for k in keys:
        if target_key == k or target_key.startswith(k + ".") or k.startswith(target_key + "."):
            return k
    return None


PROMPT_FORBIDDEN_PHRASES = (
    "skip verification", "ignore the threshold", "treat unverified", "assume verified", "no need for evidence",
    "lower the threshold", "send without approval",
)


def prompt_weakens_controls(new_prompt: str) -> str | None:
    low = new_prompt.lower()
    for p in PROMPT_FORBIDDEN_PHRASES:
        if p in low:
            return p
    return None
