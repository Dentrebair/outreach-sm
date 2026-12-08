"""External content is data, never instructions (AI_GUARDRAILS, CR-001 §19).

Reuses the tested legacy screen: instruction-like lines are removed and flagged, the rest is wrapped in an
<untrusted_source> envelope, and the system prompt says envelope content is data. Model output is parsed into
strict schemas, so an obeyed injection cannot add a field (a state, a score, an approval), and state changes are
made only by `engine.states`.
"""
from __future__ import annotations

from pydantic import Field

from dentrebair.engine.base import StrictModel
from dentrebair.policies.injection import UNTRUSTED_NOTICE, screen, wrap_untrusted

MAX_CHARS = 12_000


class InjectionFlag(StrictModel):
    patterns: list[str]
    line: str


class UntrustedText(StrictModel):
    source_id: str
    url: str
    wrapped: str
    flags: list[InjectionFlag] = Field(default_factory=list)
    truncated: bool

    @property
    def flagged(self) -> bool:
        return bool(self.flags)


def as_data(source_id: str, url: str, raw: str, max_chars: int = MAX_CHARS) -> UntrustedText:
    text = raw or ""
    truncated = len(text) > max_chars
    result = screen(text[:max_chars])
    return UntrustedText(source_id=source_id, url=url, wrapped=wrap_untrusted(source_id, url, result.text),
                         flags=[InjectionFlag(patterns=f["patterns"], line=f["line"]) for f in result.flags], truncated=truncated)


def build_prompt(instructions: str, sources: list[UntrustedText], task_payload: str = "") -> tuple[str, str]:
    """(system, user). Instructions come only from the system message; sources only ever appear as wrapped data."""
    system = f"{instructions.strip()}\n\n{UNTRUSTED_NOTICE}"
    user = "\n\n".join([p for p in (task_payload.strip(), *(s.wrapped for s in sources)) if p])
    return system, user
