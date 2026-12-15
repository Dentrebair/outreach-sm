"""FullEnrich API client (D-120): finds a work email from a name and the company, no LinkedIn profile needed.

Built from FullEnrich's v2 API docs (https://docs.fullenrich.com, read 2026-12-15):
  * Base URL https://app.fullenrich.com/api/v2, `Authorization: Bearer <API key>`; 401 for a missing or wrong key.
  * POST /contact/enrich/bulk {name, data: [{first_name, last_name, domain, company_name, linkedin_url, enrich_fields,
    custom}]} -> {enrichment_id}. A contact needs first_name + last_name + (domain or company_name), or linkedin_url.
    Up to 100 contacts a request. enrich_fields ["contact.work_emails"] asks for the work email only (phones cost 10
    credits, a work email 1, and nothing is charged when nothing is found).
  * GET /contact/enrich/bulk/{enrichment_id} -> {id, name, status, cost: {credits}, data: [{input, custom, contact_info:
    {most_probable_work_email: {email, status}, work_emails: [...]}}]}. While it runs: HTTP 400 with code
    error.enrichment.in_progress. status: CREATED, IN_PROGRESS, CANCELED, CREDITS_INSUFFICIENT, FINISHED, RATE_LIMIT,
    UNKNOWN. The docs ask callers to check no more than every 5 to 10 minutes.
  * Email status: DELIVERABLE (about 2% bounce), HIGH_PROBABILITY (about 9%, a catch-all domain but likely valid),
    CATCH_ALL, INVALID, INVALID_DOMAIN, UNVERIFIED.
  * GET /account/credits -> {balance}.
  * 60 calls a minute; 429 code error.rate.limit.
"""
from __future__ import annotations

from typing import Any

import httpx

from dentrebair.orchestrator.tools import RetryableToolError

BASE_URL = "https://app.fullenrich.com/api/v2"
IN_PROGRESS = "error.enrichment.in_progress"
ENDED = ("FINISHED", "CANCELED", "CREDITS_INSUFFICIENT")
# FullEnrich's rating -> the app's email status (engine_contact_emails.status)
STATUS = {"DELIVERABLE": "VALID", "HIGH_PROBABILITY": "VALID", "CATCH_ALL": "ACCEPT_ALL", "INVALID": "INVALID",
          "INVALID_DOMAIN": "INVALID", "UNVERIFIED": "NOT_VERIFIED"}
TEST_CONTACT = {"first_name": "Grégoire", "last_name": "Démogé", "domain": "fullenrich.com", "company_name": "FullEnrich",
                "linkedin_url": "https://www.linkedin.com/in/demoge/"}
"""The docs' free test contact: enriching it costs no credits (used by `dentrebair check fullenrich`)."""


class FullEnrichError(Exception):
    def __init__(self, status: int | None, message: str):
        self.status = status
        super().__init__(f"FullEnrich {status}: {message}")


class FullEnrichClient:
    def __init__(self, api_key: str, *, timeout_s: float = 30, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=BASE_URL, timeout=timeout_s, transport=transport,
                                  headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def _call(self, method: str, path: str, **kw) -> tuple[int, dict]:
        try:
            resp = self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise RetryableToolError(f"FullEnrich transport error: {exc}")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableToolError(f"FullEnrich {resp.status_code}: {body.get('message') or resp.text[:200]}")
        return resp.status_code, body

    def start(self, name: str, contacts: list[dict[str, Any]]) -> str:
        """Start one enrichment for up to 100 contacts (work email only). Each contact: first_name, last_name, domain
        and/or company_name, optional linkedin_url, and `custom` (string values, echoed back with the result)."""
        data = [{k: v for k, v in {**c, "enrich_fields": ["contact.work_emails"]}.items() if v not in (None, "", {})}
                for c in contacts[:100]]
        code, body = self._call("POST", "/contact/enrich/bulk", json={"name": name[:100], "data": data})
        if code not in (200, 201, 202) or not body.get("enrichment_id"):
            raise FullEnrichError(code, str(body.get("message") or body.get("code") or body)[:300])
        return str(body["enrichment_id"])

    def result(self, enrichment_id: str) -> dict | None:
        """The enrichment's result, or None while FullEnrich is still working on it."""
        code, body = self._call("GET", f"/contact/enrich/bulk/{enrichment_id}")
        if code == 400 and body.get("code") == IN_PROGRESS:
            return None
        if code != 200:
            raise FullEnrichError(code, str(body.get("message") or body.get("code") or body)[:300])
        return None if body.get("status") in ("CREATED", "IN_PROGRESS") else body

    def credits(self) -> float:
        code, body = self._call("GET", "/account/credits")
        if code != 200 or "balance" not in body:
            raise FullEnrichError(code, str(body.get("message") or body)[:300])
        return float(body["balance"])


def best_work_email(item: dict) -> tuple[str | None, str | None]:
    """(email, FullEnrich status) of one result row's most probable work email, else the first listed."""
    info = item.get("contact_info") or {}
    best = info.get("most_probable_work_email") or next(iter(info.get("work_emails") or []), None) or {}
    email = (best.get("email") or "").strip().lower() or None
    return email, (best.get("status") or None) if email else None
