"""Email finding by pattern guessing, verified with Reacher (https://github.com/reacherhq/check-if-email-exists).

Reacher's CLI (v0.11.11, MIT) connects to the domain's mail server on port 25 and asks whether it would accept a
message for the address, without sending one. Output fields used here (from real runs on 2026-12-07):
  is_reachable: safe | risky | invalid | unknown
  smtp: {can_connect_smtp, is_catch_all, is_deliverable, has_full_inbox, is_disabled}
  mx: {accepts_mail}, misc: {is_role_account, is_disposable}

Finding = try the common address patterns for a person's name at the company domain, most likely first, and stop
at the first one the server accepts. A catch-all domain accepts every address, so a guess there proves nothing:
the search stops and the person goes to ReachHunt instead. So does a server that will not answer ("unknown").
"""
from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentRequest, EnrichmentResult
from dentrebair.orchestrator.tools import RetryableToolError

PROVIDER = "reacher"
TITLES = {"dr", "mr", "mrs", "ms", "miss", "prof", "sir", "dame", "jr", "sr", "ii", "iii", "iv", "phd", "mba", "ca", "cpa"}
# This machine could not reach the mail server at all (usually outbound port 25 is blocked): nothing was learned
# about the address, so this is not a failed lookup (D-062).
NO_CONNECT = "could not connect to the mail server"


class ReacherCheck(BaseModel):
    email: str
    is_reachable: str                  # safe | risky | invalid | unknown
    can_connect_smtp: bool = False
    accepts_mail: bool = False
    is_catch_all: bool = False
    is_deliverable: bool = False
    is_disabled: bool = False
    has_full_inbox: bool = False
    is_role_account: bool = False
    is_disposable: bool = False

    @classmethod
    def from_output(cls, data: dict) -> "ReacherCheck":
        smtp = data.get("smtp") if isinstance(data.get("smtp"), dict) and "type" not in data["smtp"] else {}
        mx = data.get("mx") if isinstance(data.get("mx"), dict) and "type" not in data["mx"] else {}
        misc = data.get("misc") if isinstance(data.get("misc"), dict) and "type" not in data["misc"] else {}
        return cls(email=str(data.get("input", "")).lower(), is_reachable=str(data.get("is_reachable", "unknown")).lower(),
                   can_connect_smtp=bool(smtp.get("can_connect_smtp")), accepts_mail=bool(mx.get("accepts_mail")),
                   is_catch_all=bool(smtp.get("is_catch_all")), is_deliverable=bool(smtp.get("is_deliverable")),
                   is_disabled=bool(smtp.get("is_disabled")), has_full_inbox=bool(smtp.get("has_full_inbox")),
                   is_role_account=bool(misc.get("is_role_account")), is_disposable=bool(misc.get("is_disposable")))

    def status(self) -> tuple[EmailStatus, str | None]:
        """Our verification status and, when not VALID, why."""
        if self.is_reachable == "safe":
            return EmailStatus.VALID, None
        if self.is_reachable == "invalid":
            return EmailStatus.INVALID, "mail server rejects this address" if self.can_connect_smtp else "domain does not accept mail"
        if self.is_catch_all:
            return EmailStatus.ACCEPT_ALL, "catch-all domain: the server accepts any address, so existence cannot be confirmed"
        if self.is_reachable == "risky":
            why = [w for w, on in (("role account", self.is_role_account), ("full inbox", self.has_full_inbox),
                                   ("disposable domain", self.is_disposable), ("disabled", self.is_disabled)) if on]
            return EmailStatus.UNKNOWN, "risky: " + (", ".join(why) or "unspecified")
        return EmailStatus.UNKNOWN, "mail server did not give a clear answer" if self.can_connect_smtp else NO_CONNECT


class ReacherClient:
    def __init__(self, binary: str, hello_name: str, from_email: str, timeout_s: float = 90.0):
        self.binary, self.hello_name, self.from_email, self.timeout_s = str(Path(binary).expanduser()), hello_name, from_email, timeout_s

    def check(self, email: str) -> ReacherCheck:
        try:
            proc = subprocess.run([self.binary, "--hello-name", self.hello_name, "--from-email", self.from_email, email],
                                  capture_output=True, text=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            return ReacherCheck(email=email.lower(), is_reachable="unknown")
        except OSError as exc:
            raise RetryableToolError(f"Reacher could not be started ({self.binary}): {exc}")
        try:
            return ReacherCheck.from_output(json.loads(proc.stdout))
        except (ValueError, TypeError):
            raise RetryableToolError(f"Reacher gave no JSON (exit {proc.returncode}): {(proc.stderr or proc.stdout)[:200]}")


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def name_parts(full_name: str) -> tuple[str, str | None]:
    """(first, last) as lowercase ASCII letters, without titles, initials-only parts or bracketed notes."""
    cleaned = re.sub(r"\(.*?\)|,.*$", " ", full_name)
    words = [re.sub(r"[^a-z]", "", _ascii(w)) for w in cleaned.split()]
    words = [w for w in words if len(w) > 1 and w not in TITLES]
    if not words:
        return "", None
    return words[0], (words[-1] if len(words) > 1 else None)


def candidate_addresses(full_name: str, domain: str, limit: int = 8) -> list[str]:
    """Common business address patterns, most likely first."""
    first, last = name_parts(full_name)
    domain = domain.strip().lower().removeprefix("www.")
    if not first or not domain:
        return []
    if not last:
        return [f"{first}@{domain}"]
    f, l = first[0], last[0]
    locals_ = [f"{first}.{last}", f"{first}", f"{f}{last}", f"{first}{last}", f"{f}.{last}", f"{first}{l}",
               f"{first}_{last}", f"{last}.{first}", f"{last}", f"{first}-{last}", f"{last}{f}"]
    return [f"{x}@{domain}" for x in dict.fromkeys(locals_)][:limit]


def _result(email: str | None, status: EmailStatus, reason: str | None, tried: list[str], checks: int | None = None) -> EnrichmentResult:
    note = reason
    if tried:
        note = f"{reason + '; ' if reason else ''}checked {len(tried)}: {', '.join(tried)}"
    return EnrichmentResult(email=email, status=status, provider=PROVIDER, provider_ref=None, confidence=None,
                            failure_reason=note, is_mock=False, checked_at=datetime.now(timezone.utc),
                            checks=checks if checks is not None else len(tried))


class ReacherFinder:
    name = PROVIDER
    is_live = True

    def __init__(self, client: ReacherClient, max_candidates: int = 8):
        self.client, self.max_candidates = client, max_candidates

    def verify(self, email: str) -> EnrichmentResult:
        chk = self.client.check(email)
        status, reason = chk.status()
        return _result(email.lower(), status, reason, [], checks=1)

    def find(self, req: EnrichmentRequest) -> EnrichmentResult:
        """Try each candidate until the server accepts one. Stops early on catch-all, no mail server, or no answer."""
        tried: list[str] = []
        for addr in candidate_addresses(req.full_name, req.company_domain, self.max_candidates):
            chk = self.client.check(addr)
            tried.append(addr.split("@")[0])
            status, reason = chk.status()
            if status == EmailStatus.VALID:
                return _result(addr, status, None, tried)
            if status == EmailStatus.INVALID and chk.can_connect_smtp:
                continue                                   # this pattern does not exist; try the next
            # catch-all, no mail server, unclear answer: guessing further cannot confirm anything
            return _result(None, status, reason, tried)
        return _result(None, EmailStatus.NOT_VERIFIED if not tried else EmailStatus.INVALID,
                       "no usable name or domain" if not tried else "server rejected every common pattern", tried)
