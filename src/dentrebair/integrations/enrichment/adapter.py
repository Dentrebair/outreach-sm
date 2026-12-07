"""Professional email discovery/verification provider interface.

Two kinds of provider:
  * synchronous  - `find_and_verify` returns a result immediately (MockEnrichment, for development);
  * asynchronous - `request` queues people for lookup and `collect` later returns what was found
                   (ReachHunt: the sync starts "find email" for each queued lead through the API).

`MockEnrichment` results carry is_mock=True and provider="mock"; pre-send checks refuse them for
live sending.
"""
from __future__ import annotations

import hashlib
import re
from abc import ABC
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel


class EmailStatus(StrEnum):
    VALID = "VALID"
    INVALID = "INVALID"
    ACCEPT_ALL = "ACCEPT_ALL"        # catch-all domain: deliverability unknown
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    NOT_VERIFIED = "NOT_VERIFIED"


class EnrichmentRequest(BaseModel):
    full_name: str
    first_name: str | None = None
    last_name: str | None = None
    company_domain: str
    company_name: str | None = None
    linkedin_url: str | None = None


class EnrichmentResult(BaseModel):
    email: str | None
    status: EmailStatus
    provider: str
    provider_ref: str | None = None
    confidence: float | None = None
    failure_reason: str | None = None
    is_mock: bool = False
    checked_at: datetime
    checks: int | None = None          # addresses checked with the mail server (Reacher)
    found_by: str | None = None        # ReachHunt: "finder" (costs credits) or "linkedin" (free)


class EnrichmentBatch(BaseModel):
    requests: list[EnrichmentRequest]


class RequestReceipt(BaseModel):
    queued: list[str]              # LinkedIn handles queued for lookup
    already_queued: list[str]
    skipped: dict[str, str]        # full_name -> reason (e.g. no LinkedIn profile)


class CollectedLead(BaseModel):
    handle: str | None             # LinkedIn public profile name, matched to contacts.linkedin_handle
    profile_url: str | None
    lead_id: str
    platform_id: str | None
    checked: bool                  # the provider has looked for an email
    result: EnrichmentResult | None
    enriching: bool = False        # an email search is running now (only on single-lead reads)


class CollectRequest(BaseModel):
    pass


class CollectResponse(BaseModel):
    leads: list[CollectedLead]


ROLE_ACCOUNTS = {"info", "sales", "contact", "hello", "admin", "support", "office", "enquiries", "inquiries", "team", "hr", "jobs", "careers"}


def is_role_account(email: str) -> bool:
    return email.split("@", 1)[0].lower() in ROLE_ACCOUNTS


class EnrichmentProvider(ABC):
    name: str
    is_live: bool
    asynchronous: bool = False

    def find_and_verify(self, req: EnrichmentRequest) -> EnrichmentResult:
        raise NotImplementedError(f"{self.name} is asynchronous: use request() and collect()")

    def request(self, batch: EnrichmentBatch) -> RequestReceipt:
        raise NotImplementedError(f"{self.name} is synchronous: use find_and_verify()")

    def collect(self) -> list[CollectedLead]:
        raise NotImplementedError(f"{self.name} is synchronous: use find_and_verify()")


class DisabledEnrichment(EnrichmentProvider):
    name = "disabled"
    is_live = False

    def find_and_verify(self, req: EnrichmentRequest) -> EnrichmentResult:
        return EnrichmentResult(email=None, status=EmailStatus.NOT_VERIFIED, provider=self.name,
                                failure_reason="no email enrichment provider configured (ENRICHMENT_PROVIDER)",
                                checked_at=datetime.now(timezone.utc))


class MockEnrichment(EnrichmentProvider):
    """Deterministic fake for development. Names containing 'invalid'/'unknown'/'catchall' simulate failures."""

    name = "mock"
    is_live = False

    def find_and_verify(self, req: EnrichmentRequest) -> EnrichmentResult:
        parts = re.findall(r"[a-z]+", req.full_name.lower())
        if not parts:
            return EnrichmentResult(email=None, status=EmailStatus.ERROR, provider=self.name, is_mock=True,
                                    failure_reason="no name", checked_at=datetime.now(timezone.utc))
        email = f"{parts[0]}.{parts[-1]}@{req.company_domain}" if len(parts) > 1 else f"{parts[0]}@{req.company_domain}"
        low = email.lower()
        status = (EmailStatus.INVALID if "invalid" in low else EmailStatus.UNKNOWN if "unknown" in low
                  else EmailStatus.ACCEPT_ALL if "catchall" in low else EmailStatus.VALID)
        return EnrichmentResult(email=email, status=status, provider=self.name, is_mock=True,
                                provider_ref="mock-" + hashlib.sha1(low.encode()).hexdigest()[:10], confidence=0.9,
                                failure_reason=None if status == EmailStatus.VALID else f"mock {status.value}",
                                checked_at=datetime.now(timezone.utc))
