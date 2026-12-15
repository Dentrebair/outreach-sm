"""ReachHunt: client contract, email enrichment flow, DM-audience gating and suppression propagation."""
from __future__ import annotations

import json
import httpx
import pytest

from dentrebair.integrations.enrichment.adapter import EmailStatus
from dentrebair.integrations.reachhunt.client import (ReachHuntClient, ReachHuntError, ReachHuntLists, linkedin_handle,
                                                      map_email_status)
from dentrebair.orchestrator.tools import RetryableToolError

PROFILE = "https://in.linkedin.com/in/ravi-menon-ops"


# ---------------------------------------------------------------- client contract (from the OpenAPI spec)
def client(handler):
    return ReachHuntClient("rh-key", transport=httpx.MockTransport(handler))


def ok(data):
    return httpx.Response(200, json={"status": True, "data": data, "error": None})


def test_import_usernames_request_shape():
    seen = {}

    def handler(req):
        seen.update(path=req.url.path, auth=req.headers["authorization"], body=json.loads(req.content))
        return ok({"lead": {"id": "L1"}, "job": {"id": "J1"}})
    client(handler).import_usernames("L1", ["ravi-menon-ops", "asha-rao"], "acc1")
    assert seen["path"] == "/api/v1/leads/L1/import" and seen["auth"] == "Bearer rh-key"
    assert seen["body"] == {"sourceType": "plain_text", "content": "ravi-menon-ops\nasha-rao", "platform": "linkedin", "accountId": "acc1"}


def test_add_and_remove_leads_request_shapes():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, json.loads(req.content)))
        return ok({"deleted": 1} if req.method == "DELETE" else {})
    c = client(handler)
    c.add_leads("DM1", ["urn-1"], "acc1")
    assert c.remove_leads("DM1", ["lead-1"]) == 1
    assert seen == [("POST", "/api/v1/leads/DM1/prospects", {"platformIds": ["urn-1"], "accountId": "acc1"}),
                    ("DELETE", "/api/v1/leads/DM1/prospects", {"ids": ["lead-1"]})]


def test_leads_paginate():
    def handler(req):
        page = int(req.url.params["page"])
        return ok({"items": [{"id": f"p{page}"}], "page": page, "limit": 100, "total": 2, "totalPages": 2})
    assert [x["id"] for x in client(handler).leads("L1")] == ["p1", "p2"]


def test_refusal_envelope_and_limits():
    with pytest.raises(ReachHuntError):
        client(lambda r: httpx.Response(200, json={"status": False, "data": None, "error": "API keys cannot be used for this request"})).accounts()
    with pytest.raises(RetryableToolError):
        client(lambda r: httpx.Response(429, json={"status": False, "data": None, "error": "Weekly limit reached"})).accounts()
    with pytest.raises(ReachHuntError):
        client(lambda r: httpx.Response(401, json={"status": False, "data": None, "error": "Not authenticated"})).accounts()


@pytest.mark.parametrize("url,handle", [(PROFILE, "ravi-menon-ops"), ("https://www.linkedin.com/in/Asha%20Rao/", "asha rao"),
                                        ("https://www.linkedin.com/company/acme", None), (None, None)])
def test_linkedin_handle(url, handle):
    assert linkedin_handle(url) == handle


def test_email_status_mapping():
    assert map_email_status("valid") == EmailStatus.VALID
    assert map_email_status("catch_all") == EmailStatus.ACCEPT_ALL
    assert map_email_status("invalid") == EmailStatus.INVALID
    assert map_email_status("something_new") == EmailStatus.UNKNOWN and map_email_status(None) == EmailStatus.UNKNOWN


# ---------------------------------------------------------------- fake ReachHunt workspace
class FakeReachHunt:
    def __init__(self):
        self.lists: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def accounts(self):
        return [{"id": "acc1", "platform": "linkedin", "status": "connected"}]

    def lead_lists(self):
        return [{"id": k, "name": v["name"], "platform": "linkedin"} for k, v in self.lists.items()]

    def create_lead_list(self, name):
        lid = f"list{len(self.lists) + 1}"
        self.lists[lid] = {"name": name, "leads": {}}
        self.calls.append(("create", name))
        return {"id": lid}

    def import_usernames(self, list_id, usernames, account_id):
        self.calls.append(("import", list_id, tuple(usernames), account_id))
        for u in usernames:
            self.lists[list_id]["leads"][f"lead-{u}"] = {"id": f"lead-{u}", "handle": u, "profileUrl": f"https://www.linkedin.com/in/{u}",
                                                         "platformId": f"urn-{u}", "emailCheckedAt": None, "foundEmail": None,
                                                         "emailStatus": None, "linkedinEmail": None}

    def leads(self, list_id):
        return list(self.lists[list_id]["leads"].values())

    def add_leads(self, list_id, platform_ids, account_id):
        self.calls.append(("add", list_id, tuple(platform_ids)))
        for pid in platform_ids:
            self.lists[list_id]["leads"][pid] = {"id": pid, "platformId": pid}

    def remove_leads(self, list_id, ids):
        self.calls.append(("remove", list_id, tuple(ids)))
        return sum(1 for i in ids if self.lists[list_id]["leads"].pop(i, None) is not None)

    def _lead(self, lead_id):
        return next(ll["leads"][lead_id] for ll in self.lists.values() if lead_id in ll["leads"])

    def lead(self, lead_id):
        """GET /leads/prospects/{id} (docs re-read 2026-12-07): the lead, with enrichingEmail."""
        return dict(self._lead(lead_id))

    def find_email_async(self, lead_id):
        """POST /leads/prospects/{id}/email/find/async: starts a search; results land on the lead later."""
        self.calls.append(("find", lead_id))
        if self.out_of_credits:
            raise ReachHuntError(200, "{'code': 'credits', 'message': 'Not enough credits'}")
        self._lead(lead_id)["enrichingEmail"] = True
        return {"accepted": True, "prospectId": lead_id}

    def finish_search(self, handle, email=None, status="valid"):
        """ReachHunt's search ends: with an email it is written to the lead; without one, nothing but enrichingEmail changes."""
        lead = self._lead(f"lead-{handle}")
        lead["enrichingEmail"] = False
        if email:
            lead.update(foundEmail=email, emailStatus=status, emailCheckedAt="2026-12-07T10:00:00Z")

    out_of_credits = False

    def operator_enriches(self, handle, email, status="valid"):
        """What clicking "Enrich email" in the ReachHunt app does to a lead."""
        for ll in self.lists.values():
            lead = ll["leads"].get(f"lead-{handle}")
            if lead:
                lead.update(foundEmail=email, emailStatus=status if email else None, emailCheckedAt="2026-11-30T10:00:00Z")


def test_lists_resolution_order():
    fake = FakeReachHunt()
    store: dict = {}
    lists = ReachHuntLists(fake, {"dm": "configured-dm"}, load=lambda: store, save=store.update)
    assert lists.get("dm") == "configured-dm"
    first = lists.get("enrich")
    assert ("create", "Dentrebair – email enrichment") in fake.calls and store == {"enrich": first}
    assert lists.get("enrich") == first and sum(1 for c in fake.calls if c[0] == "create") == 1
    store.clear()
    assert ReachHuntLists(fake, {}, load=lambda: store, save=store.update).get("enrich") == first   # found by name, not recreated


def test_created_lead_list_answers_201_and_is_kept():
    """ReachHunt answers 201 when a lead list is created (seen live 2026-12-11); that is a success, not an error."""
    def handler(req):
        return httpx.Response(201, json={"status": True, "data": {"lead": {"id": "list-new", "name": "x"}}, "error": None})
    assert client(handler).create_lead_list("x")["id"] == "list-new"


def test_connect_campaign_is_written_in_the_workflow_format_for_one_lead():
    """D-063 (L3): the note survives only in the `workflow` format (seen live 2026-12-10); the audience is one lead."""
    import json as _json
    seen = []

    def handler(req):
        seen.append((req.method, req.url.raw_path.decode(), _json.loads(req.content or b"{}")))
        return httpx.Response(200, json={"status": True, "data": {"campaign": {"id": "c1"}}, "error": None})
    c = client(handler)
    assert c.create_connect_campaign("Dentrebair " + "x" * 80, "acct", "list-1", "lead-9", "Hi Sara", 21)["id"] == "c1"
    method, path, body = seen[0]
    assert (method, path) == ("POST", "/api/v1/campaigns") and len(body["name"]) == 60 and "sequence" not in body
    assert body["workflow"] == [{"id": "connect", "type": "connect", "note": "Hi Sara", "withdrawAfterDays": 21}]
    assert body["audience"] == [{"leadListId": "list-1", "mode": "include", "selection": {"mode": "include", "ids": ["lead-9"]}}]
    c.create_connect_campaign("Dentrebair", "acct", "list-1", "lead-9", "Hi Sara", 21, message="Thanks, Sara.")
    assert seen[-1][2]["workflow"][1] == {"id": "accepted", "type": "condition", "condition": "invite_accepted",
                                          "delayType": "wait_until", "no": [],
                                          "yes": [{"id": "dm1", "type": "message", "step": {"variants": ["Thanks, Sara."]}}]}
    c.send_message("urn:li:1:2", "acct", "Thanks")
    assert seen[-1][1] == "/api/v1/conversations/urn%3Ali%3A1%3A2/messages" and seen[-1][2] == {"accountId": "acct", "text": "Thanks"}


def test_send_any_time_opens_every_day_from_now_for_10_hours_and_keeps_the_limits():
    """D-084: ReachHunt's default schedule (Mon-Fri 9-18) held a Sunday request until Monday (seen 2026-12-13).
    D-109: ReachHunt refuses more than 10 hours a day, so the window is the 10 hours from the current hour."""
    import datetime as _dt
    import json as _json
    limits = {"perHour": 10, "dailyPerAccount": 20, "leadGapMinutes": 10, "timezone": "UTC", "timezoneByLead": True,
              "schedule": [{"day": d, "enabled": 0 < d < 6, "startHour": 9, "endHour": 18} for d in range(7)]}
    seen = []

    def handler(req):
        seen.append((req.method, req.url.raw_path.decode(), _json.loads(req.content or b"{}")))
        return ok({"campaign": {"id": "c1", "send": limits}})
    client(handler).send_any_time("c1", "Asia/Kolkata", _dt.datetime(2026, 12, 14, 3, 0, tzinfo=_dt.timezone.utc))   # 08:30 there
    method, path, body = seen[-1]
    assert (method, path) == ("PATCH", "/api/v1/campaigns/c1")
    assert body["send"]["schedule"] == [{"day": d, "enabled": True, "startHour": 8, "endHour": 18} for d in range(7)]
    assert (body["send"]["timezone"], body["send"]["timezoneByLead"]) == ("Asia/Kolkata", False)
    client(handler).send_any_time("c1", "Asia/Kolkata", _dt.datetime(2026, 12, 14, 17, 0, tzinfo=_dt.timezone.utc))  # 22:30
    assert {(e["startHour"], e["endHour"]) for e in seen[-1][2]["send"]["schedule"]} == {(14, 24)}
    assert {k: body["send"][k] for k in ("perHour", "dailyPerAccount", "leadGapMinutes")} == {"perHour": 10, "dailyPerAccount": 20,
                                                                                            "leadGapMinutes": 10}
