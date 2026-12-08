"""Deterministic outreach checks applied before (and independently of) the LLM evaluator."""
from __future__ import annotations

import hashlib
import re

from dentrebair.config import PolicyConfig
from dentrebair.schemas.outreach import EmailDraft, RuleViolation

URL_RE = re.compile(r"https?://[^\s<>\")\]]+", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
NUMBER_RE = re.compile(r"\d[\d,.]*\d|\d")
YEAR_RE = re.compile(r"^(19|20)\d\d$")


def word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'’-]+\b", URL_RE.sub(" ", text or "")))


def content_hash(recipient: str, mailbox_address: str, subject: str, body: str, signature: str, footer: str,
                 image_sha256: str | None = None) -> str:
    """Hash of everything the recipient will see plus who sends it. Any change, including the image, invalidates approval."""
    parts = [recipient.strip().lower(), mailbox_address.strip().lower(), subject, body, signature, footer]
    if image_sha256:
        parts.append("image:" + image_sha256)
    canonical = "\x1f".join(parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _norm_url(u: str) -> str:
    return u.rstrip(".,;:!?)").rstrip("/").lower()


def check_draft(draft: EmailDraft, *, allowed_urls: set[str], valid_refs: set[str], solution_names: set[str],
                supported_text: str, company_name: str, policy: PolicyConfig,
                estimate_numbers: set[str] | None = None, word_range: tuple[int, int] | None = None) -> list[RuleViolation]:
    """allowed_urls: URLs of verified, current evidence; supported_text: evidence excerpts + outcome text.
    word_range: a playbook's own body length (validated to 40-160 words when the playbook was saved)."""
    from dentrebair.execution.render import IMAGE_MARKER, plain_body
    cfg = policy.get("outreach")
    lo, hi = word_range or (cfg["min_words"], cfg["max_words"])
    v: list[RuleViolation] = []
    text = plain_body(draft.body)
    wc = word_count(text)
    if not lo <= wc <= hi:
        v.append(RuleViolation(rule="length", detail=f"body has {wc} words; must be {lo}-{hi}"))

    subj = draft.subject.strip()
    if not 3 <= len(subj) <= cfg["subject_max_chars"]:
        v.append(RuleViolation(rule="subject_length", detail=f"subject length {len(subj)}"))
    if re.match(r"^\s*(re|fwd?|fw)\s*:", subj, re.IGNORECASE):
        v.append(RuleViolation(rule="deceptive_subject", detail="subject implies an existing conversation"))
    if subj.isupper() and len(subj) > 5:
        v.append(RuleViolation(rule="subject_caps", detail="subject is all caps"))

    allowed = {_norm_url(u) for u in allowed_urls}
    for u in URL_RE.findall(draft.body) + list(draft.cited_urls):
        if _norm_url(u) not in allowed:
            v.append(RuleViolation(rule="unknown_url", detail=f"{u} is not a verified evidence URL"))

    if EMAIL_RE.search(draft.body):
        v.append(RuleViolation(rule="contact_details_in_body", detail="body contains an email address"))
    if re.search(r"<[a-zA-Z/!]", draft.body):
        v.append(RuleViolation(rule="raw_html", detail="use the supported formatting (**bold**, - bullets, [text](url)), not HTML"))
    if draft.body.count(IMAGE_MARKER) > 1:
        v.append(RuleViolation(rule="image_marker", detail="the infographic can appear only once"))

    low = draft.body.lower()
    for phrase in cfg["banned_phrases"]:
        if phrase in low:
            v.append(RuleViolation(rule="banned_phrase", detail=phrase))

    # Every number the reader sees must come from the evidence or the agent's own computed estimate.
    supported_numbers = set(NUMBER_RE.findall(supported_text))
    for num in NUMBER_RE.findall(URL_RE.sub(" ", text)):
        if num not in supported_numbers and not YEAR_RE.match(num):
            v.append(RuleViolation(rule="unsupported_figure", detail=f"'{num}' does not appear in the evidence or the computed estimate"))
    if estimate_numbers and any(n in NUMBER_RE.findall(URL_RE.sub(" ", text)) for n in estimate_numbers) and "estimat" not in text.lower():
        v.append(RuleViolation(rule="estimate_not_labelled", detail="savings figures must be labelled as an estimate"))

    for claim in draft.claims:
        bad = [r for r in claim.evidence_refs if r not in valid_refs]
        if bad:
            v.append(RuleViolation(rule="invalid_evidence_ref", detail=f"claim '{claim.text[:60]}' cites {bad}"))
        if not claim.evidence_refs and not (claim.solution_ref and claim.solution_ref in solution_names):
            v.append(RuleViolation(rule="unsupported_claim", detail=f"claim '{claim.text[:80]}' has no evidence or solution reference"))
    if not any(c.evidence_refs for c in draft.claims):
        v.append(RuleViolation(rule="no_evidence", detail="email cites no evidence for the business challenge"))

    if company_name and company_name.lower().split()[0] not in low and company_name.lower().split()[0] not in draft.subject.lower():
        v.append(RuleViolation(rule="not_personalised", detail="company is not named in the subject or body"))
    return v


def build_footer(sender_company: str, postal_address: str, mailbox_address: str) -> str:
    addr = f"\n{postal_address}" if postal_address else ""
    return (f"--\n{sender_company}{addr}\n"
            f"You're receiving this one-off note because of publicly available information about your business.\n"
            f"Prefer not to hear from us? Reply \"unsubscribe\" and we won't contact you again.")
