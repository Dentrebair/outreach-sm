"""ReachHunt Developer API client and email-enrichment provider.

Built from the official OpenAPI spec (https://docs.reachhunt.ai/openapi.json, v1.0.0, read 2026-11-30):
  * Base URL https://api.reachhunt.ai/api/v1, `Authorization: Bearer <API key>`.
  * Envelope {status, data, error}; refusals can be HTTP 200 with status=false; 401, 402 (plan), 429 (account
    limit), 500.
  * GET  /accounts                                  connected accounts (id, platform, status, throttledUntil)
  * GET  /leads, POST /leads {name, platform}       lead lists
  * POST /leads/{id}/import {sourceType: plain_text, content, accountId}
                                                    "one user ID or username per line"; runs in the background
  * GET  /leads/{id}/prospects?page&limit&search    leads (page pagination, limit <= 100)
  * POST /leads/{id}/prospects {platformIds, accountId}   add leads by network ID
  * DELETE /leads/{id}/prospects {ids}              remove leads
Lead fields foundEmail, linkedinEmail, emailStatus (valid | catch_all | risky | invalid | unknown | null) and
emailCheckedAt were observed live on 2026-11-30 and are documented since (re-read 2026-12-07), together with:
  * POST /leads/prospects/{prospectId}/email/find/async   start an email find for one lead; 202 {accepted}
                                                    refusals: 200 status=false, code invalid | credits
  * GET  /leads/prospects/{prospectId}               one lead; enrichingEmail is true while the search runs
Cost (docs): 20,000 credits per email found; nothing when none is found or LinkedIn already shows it.
Re-read 2026-12-10 for D-062 (one real people search made with the operator's key, free):
  * POST /search/people {keyword, companyKeywords, limit}  free; data {contacts, hasMore, nextFrom, total}. Each contact
    has id (LinkedIn member ID, ACoA...), firstName only (the full name shows once added), jobTitle, company, website.
  * POST /search/people/import {memberIds, targetLeadListId, accountId?}  adds them as leads (an import job);
    1,000 credits per new lead, nothing for one already in the workspace (contact alreadyExists).
Re-read 2026-12-11 for D-063 (L3): POST /campaigns (draft; `workflow` steps, `audience` [{leadListId, mode, selection}]),
GET /campaigns/{id}, POST /campaigns/{id}/start, DELETE /campaigns {ids}, GET /campaigns/{id}/targets (status,
inviteState, invitedAt, conversationId, replied, error), POST /conversations/get-or-create {prospectId, accountId},
POST /conversations/{id}/messages {accountId, text}, GET /conversations/{id}/messages (newest first; fromMe, createdAt).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse

import httpx

from dentrebair.integrations.enrichment.adapter import (CollectedLead, EmailStatus, EnrichmentBatch, EnrichmentProvider,
                                                        EnrichmentResult, RequestReceipt)
from dentrebair.orchestrator.tools import RetryableToolError

BASE_URL = "https://api.reachhunt.ai/api/v1"
ENRICH_LIST_NAME = "Dentrebair – email enrichment"
DM_LIST_NAME = "Dentrebair – approved for DM"
# D-084: every day, 00:00-24:00. ReachHunt's own default (Mon-Fri 9:00-18:00 in the lead's time zone) held a request
# sent on a Sunday until Monday (seen 2026-12-13). 0 is Sunday; an endHour of 24 is accepted (read back 2026-12-13).
MAX_DAY_HOURS = 10     # ReachHunt refuses a day that sends for longer (seen 2026-12-14: "a day can send for at most 10 hours")


def send_window(hour: int) -> tuple[int, int]:
    """D-109: the longest window ReachHunt allows that includes `hour`, so a request goes at once."""
    start = min(max(hour, 0), 24 - MAX_DAY_HOURS)
    return start, start + MAX_DAY_HOURS


class ReachHuntError(Exception):
    def __init__(self, status: int | None, message: str):
        self.status = status
        super().__init__(f"ReachHunt {status}: {message}")


def linkedin_handle(url: str | None) -> str | None:
    """Public profile name from a linkedin.com/in/<handle> URL."""
    if not url:
        return None
    parts = [p for p in urlparse(url).path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "in":
        return unquote(parts[1]).strip().lower() or None
    return None


def map_email_status(raw: str | None) -> EmailStatus:
    v = (raw or "").strip().lower().replace("-", "_")
    if v == "valid":
        return EmailStatus.VALID
    if v in ("invalid", "bounced", "undeliverable"):
        return EmailStatus.INVALID
    if v in ("catch_all", "catchall", "accept_all", "risky"):
        return EmailStatus.ACCEPT_ALL
    return EmailStatus.UNKNOWN


class ReachHuntClient:
    def __init__(self, api_key: str, timeout_s: float = 30.0, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=BASE_URL, timeout=timeout_s, transport=transport,
                                  headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})

    def _call(self, method: str, path: str, **kw) -> Any:
        try:
            resp = self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise RetryableToolError(f"ReachHunt transport error: {exc}")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableToolError(f"ReachHunt {resp.status_code}: {body.get('error') or resp.text[:200]}")
        if resp.status_code not in (200, 201, 202) or not body.get("status"):     # 201: a lead list was created
            raise ReachHuntError(resp.status_code, str(body.get("error") or resp.text[:300]))
        return body.get("data")

    def accounts(self) -> list[dict]:
        data = self._call("GET", "/accounts")
        return data.get("items", []) if isinstance(data, dict) else (data or [])

    def lead_lists(self) -> list[dict]:
        out, page = [], 1
        while True:
            data = self._call("GET", "/leads", params={"page": page, "limit": 100})
            out += data.get("items", [])
            if page >= int(data.get("totalPages") or 1):
                return out
            page += 1

    def create_lead_list(self, name: str) -> dict:
        return self._call("POST", "/leads", json={"name": name, "platform": "linkedin"})["lead"]

    def import_usernames(self, list_id: str, usernames: list[str], account_id: str | None) -> dict:
        body: dict[str, Any] = {"sourceType": "plain_text", "content": "\n".join(usernames), "platform": "linkedin"}
        if account_id:
            body["accountId"] = account_id
        return self._call("POST", f"/leads/{list_id}/import", json=body)

    def leads(self, list_id: str, search: str | None = None) -> list[dict]:
        out, page = [], 1
        while True:
            params: dict[str, Any] = {"page": page, "limit": 100}
            if search:
                params["search"] = search
            data = self._call("GET", f"/leads/{list_id}/prospects", params=params)
            out += data.get("items", [])
            if page >= int(data.get("totalPages") or 1):
                return out
            page += 1

    def lead(self, lead_id: str) -> dict:
        return self._call("GET", f"/leads/prospects/{lead_id}")

    def search_people(self, keyword: str, company_keywords: list[str], limit: int = 10, *,
                      recent_activity: bool = False) -> list[dict]:
        """Free LinkedIn people search. Names stay hidden (firstName only) until a person is added. `recent_activity`
        keeps only people who posted on LinkedIn recently (checked 2026-12-10: a filtered search returns a subset of
        the plain one, the same on repeat; the `total` it reports is not narrowed)."""
        body: dict[str, Any] = {"keyword": keyword, "companyKeywords": company_keywords, "limit": limit}
        if recent_activity:
            body["recentActivity"] = True
        data = self._call("POST", "/search/people", json=body)
        return (data or {}).get("contacts", [])

    def import_people(self, member_ids: list[str], list_id: str, account_id: str | None = None) -> dict:
        """Add people from a search to a lead list (1,000 credits per new lead; no email search here)."""
        body: dict[str, Any] = {"memberIds": member_ids, "targetLeadListId": list_id}
        if account_id:
            body["accountId"] = account_id
        return self._call("POST", "/search/people/import", json=body) or {}

    def find_email_async(self, lead_id: str) -> dict:
        return self._call("POST", f"/leads/prospects/{lead_id}/email/find/async")

    def add_leads(self, list_id: str, platform_ids: list[str], account_id: str | None) -> Any:
        body: dict[str, Any] = {"platformIds": platform_ids}
        if account_id:
            body["accountId"] = account_id
        return self._call("POST", f"/leads/{list_id}/prospects", json=body)

    def remove_leads(self, list_id: str, lead_ids: list[str]) -> int:
        return int(self._call("DELETE", f"/leads/{list_id}/prospects", json={"ids": lead_ids}).get("deleted", 0))

    # ---- D-063 (L3): one-person campaigns for connection requests, and conversations for the first message
    def create_connect_campaign(self, name: str, account_id: str, list_id: str, lead_id: str, note: str,
                                withdraw_after_days: int, message: str | None = None) -> dict:
        """A draft LinkedIn campaign whose audience is one lead of a list: a connection request with this note and,
        with `message`, that message sent as soon as the request is accepted (a `wait_until` `invite_accepted`
        condition). ReachHunt will not start a campaign without a message step ("Write at least one message", seen
        2026-12-11). Written in the `workflow` format: in the older `sequence` format ReachHunt accepts the note and
        drops it (seen 2026-12-10). Names are limited to 60 characters."""
        workflow: list[dict] = [{"id": "connect", "type": "connect", "note": note, "withdrawAfterDays": withdraw_after_days}]
        if message is not None:
            workflow.append({"id": "accepted", "type": "condition", "condition": "invite_accepted", "delayType": "wait_until",
                             "yes": [{"id": "dm1", "type": "message", "step": {"variants": [message]}}], "no": []})
        body = {"name": name[:60], "platform": "linkedin", "accountIds": [account_id],
                "audience": [{"leadListId": list_id, "mode": "include", "selection": {"mode": "include", "ids": [lead_id]}}],
                "workflow": workflow}
        data = self._call("POST", "/campaigns", json=body)
        return data.get("campaign", data) if isinstance(data, dict) else {}

    def campaign(self, campaign_id: str) -> dict:
        data = self._call("GET", f"/campaigns/{campaign_id}")
        return data.get("campaign", data) if isinstance(data, dict) else {}

    def send_any_time(self, campaign_id: str, timezone: str = "UTC", now: Any = None) -> None:
        """D-084, D-109: every day, in a 10-hour window (ReachHunt's most) that starts at or before the current hour in
        `timezone`, so the request goes at once. The hours are kept in that one time zone, not each lead's. ReachHunt's
        per-hour and daily limits are kept as it set them."""
        import datetime as _dt
        from zoneinfo import ZoneInfo
        hour = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(ZoneInfo(timezone)).hour
        start, end = send_window(hour)
        send = dict(self.campaign(campaign_id).get("send") or {})
        send.update(timezone=timezone, timezoneByLead=False,
                    schedule=[{"day": d, "enabled": True, "startHour": start, "endHour": end} for d in range(7)])
        self._call("PATCH", f"/campaigns/{campaign_id}", json={"send": send})

    def start_campaign(self, campaign_id: str) -> dict:
        return self._call("POST", f"/campaigns/{campaign_id}/start") or {}

    def delete_campaigns(self, campaign_ids: list[str]) -> int:
        """A running campaign is stopped first (docs)."""
        return int((self._call("DELETE", "/campaigns", json={"ids": campaign_ids}) or {}).get("deleted", 0))

    def campaign_targets(self, campaign_id: str) -> list[dict]:
        """Where each person in the campaign stands: status, inviteState, invitedAt, conversationId, replied, error."""
        out, page = [], 1
        while True:
            data = self._call("GET", f"/campaigns/{campaign_id}/targets", params={"page": page, "limit": 100})
            out += data.get("items", [])
            if page >= int(data.get("totalPages") or 1):
                return out
            page += 1

    def conversation_for(self, lead_id: str, account_id: str | None) -> dict:
        """The conversation with a lead, or a draft one that becomes real with the first message."""
        body: dict[str, Any] = {"prospectId": lead_id}
        if account_id:
            body["accountId"] = account_id
        data = self._call("POST", "/conversations/get-or-create", json=body)
        return data.get("conversation", data) if isinstance(data, dict) else {}

    def send_message(self, conversation_id: str, account_id: str, text: str) -> dict:
        return self._call("POST", f"/conversations/{quote(conversation_id, safe='')}/messages",
                          json={"accountId": account_id, "text": text}) or {}

    def messages(self, conversation_id: str, account_id: str | None, limit: int = 50) -> list[dict]:
        """Newest first. ReachHunt's stored copy of the conversation (it refreshes from LinkedIn on its own schedule)."""
        params: dict[str, Any] = {"limit": limit}
        if account_id:
            params["accountId"] = account_id
        data = self._call("GET", f"/conversations/{quote(conversation_id, safe='')}/messages", params=params)
        return (data or {}).get("items", [])


class ReachHuntLists:
    """Resolves the two lead lists: configured ID, then remembered ID, then by name, else created."""

    def __init__(self, client: ReachHuntClient, configured: dict[str, str | None], load: Callable[[], dict], save: Callable[[dict], None]):
        self.client, self.configured, self._load, self._save = client, configured, load, save

    def peek(self, kind: str) -> str | None:
        """Like get(), but never creates a list."""
        if self.configured.get(kind):
            return str(self.configured[kind])
        remembered = (self._load() or {}).get(kind)
        if remembered:
            return remembered
        name = ENRICH_LIST_NAME if kind == "enrich" else DM_LIST_NAME
        found = next((ll for ll in self.client.lead_lists() if ll.get("name") == name), None)
        return str(found["id"]) if found else None

    def get(self, kind: str) -> str:
        if self.configured.get(kind):
            return str(self.configured[kind])
        remembered = self._load() or {}
        if remembered.get(kind):
            return remembered[kind]
        name = ENRICH_LIST_NAME if kind == "enrich" else DM_LIST_NAME
        existing = next((ll for ll in self.client.lead_lists() if ll.get("name") == name and ll.get("platform") == "linkedin"), None)
        list_id = str((existing or self.client.create_lead_list(name))["id"])
        self._save({**remembered, kind: list_id})
        return list_id


class ReachHuntEnrichment(EnrichmentProvider):
    name = "reachhunt"
    is_live = True
    asynchronous = True

    def __init__(self, client: ReachHuntClient, lists: ReachHuntLists, account_id: str | None = None):
        self.client, self.lists, self._account_id = client, lists, (account_id or None)

    def account_id(self) -> str | None:
        if self._account_id is None:
            acct = next((a for a in self.client.accounts() if a.get("platform") == "linkedin" and a.get("status") == "connected"), None)
            self._account_id = acct["id"] if acct else None
        return self._account_id

    def request(self, batch: EnrichmentBatch) -> RequestReceipt:
        skipped: dict[str, str] = {}
        wanted: list[str] = []
        for r in batch.requests:
            h = linkedin_handle(r.linkedin_url)
            if h:
                wanted.append(h)
            else:
                skipped[r.full_name] = "no LinkedIn profile URL to look up"
        list_id = self.lists.get("enrich")
        present = {(ld.get("handle") or "").lower() for ld in self.client.leads(list_id)}
        new = [h for h in dict.fromkeys(wanted) if h not in present]
        if new:
            self.client.import_usernames(list_id, new, self.account_id())
        return RequestReceipt(queued=new, already_queued=[h for h in wanted if h in present], skipped=skipped)

    def collect(self) -> list[CollectedLead]:
        return [self._collected(ld) for ld in self.client.leads(self.lists.get("enrich"))]

    def lead(self, lead_id: str) -> CollectedLead:
        data = self.client.lead(lead_id)
        return self._collected(data.get("lead", data) if isinstance(data, dict) else {})

    def start_email_find(self, lead_ids: list[str]) -> int:
        """Start ReachHunt's email find for each lead. Stops at the first credits refusal and reports it."""
        started = 0
        for lead_id in lead_ids:
            try:
                self.client.find_email_async(lead_id)
                started += 1
            except ReachHuntError as exc:
                if "credit" in str(exc).lower():
                    raise ReachHuntError(exc.status, f"out of ReachHunt credits after starting {started} email find(s): {exc}")
                # invalid: lead not found / not a LinkedIn lead; the sync marks it NOT_FOUND when it reads the lead
        return started

    def _collected(self, ld: dict) -> CollectedLead:
        checked_at = ld.get("emailCheckedAt")
        email = ld.get("foundEmail") or ld.get("linkedinEmail")
        result = None
        if checked_at or email:
            when = datetime.fromisoformat(checked_at.replace("Z", "+00:00")) if checked_at else datetime.now(timezone.utc)
            status = map_email_status(ld.get("emailStatus")) if email else EmailStatus.NOT_VERIFIED
            result = EnrichmentResult(email=email.lower() if email else None, status=status, provider=self.name,
                                      provider_ref=str(ld.get("id")),
                                      failure_reason=None if status == EmailStatus.VALID else f"ReachHunt emailStatus={ld.get('emailStatus')!r}",
                                      checked_at=when, found_by="finder" if ld.get("foundEmail") else "linkedin")
        handle = (ld.get("handle") or linkedin_handle(ld.get("profileUrl")) or "") or None
        return CollectedLead(handle=handle.lower() if handle else None, profile_url=ld.get("profileUrl"), lead_id=str(ld.get("id")),
                             platform_id=ld.get("platformId"), checked=bool(checked_at), result=result,
                             enriching=bool(ld.get("enrichingEmail")))

    # ---- DM audience (used by the execution service only)
    def add_to_dm_list(self, platform_ids: list[str]) -> None:
        if platform_ids:
            self.client.add_leads(self.lists.get("dm"), platform_ids, self.account_id())

    def remove_everywhere(self, lead_ids: list[str]) -> int:
        n = 0
        for kind in ("enrich", "dm"):
            if lead_ids:
                n += self.client.remove_leads(self.lists.get(kind), lead_ids)
        return n
