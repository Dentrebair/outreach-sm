"""D-120: FullEnrich finds a work email for people ReachHunt could not find (not on LinkedIn, or its email search came
back empty), or for everyone when ReachHunt is not set up. Only DELIVERABLE and HIGH_PROBABILITY addresses become the
recipient; others are kept and shown.

People, companies and addresses are synthetic fixtures; FullEnrich, ReachHunt and Reacher are fakes (the client test
uses httpx's MockTransport) and nothing external is called.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from dentrebair.engine.email_lookup import find_now, hand_over, queue_fullenrich, run_fullenrich, run_lookups
from dentrebair.integrations.fullenrich.client import FullEnrichClient, FullEnrichError, best_work_email
from tests.engine_kit import DOMAIN, FakeVerifier, draft_of, emails_of, outreach  # noqa: F401
from tests.test_engine_email_lookup import SARA_ONLY, FakeClient, FakeReachHunt

pytestmark = pytest.mark.critical

LATER = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)      # past the 5-minute wait between checks


class FakeFullEnrich:
    def __init__(self, email=f"Sara.Haddad@{DOMAIN}", rating="DELIVERABLE", status="FINISHED", credits=1):
        self.email, self.rating, self.status, self.credits_used = email, rating, status, credits
        self.started: list[dict] = []
        self.ready = True
        self.calls: list[str] = []

    def start(self, name, contacts):
        self.calls.append("start")
        self.started.extend(contacts)
        return "job-1"

    def result(self, job):
        self.calls.append("result")
        if not self.ready:
            return None
        info = {"most_probable_work_email": {"email": self.email, "status": self.rating}} if self.email else {}
        return {"status": self.status, "cost": {"credits": self.credits_used if self.email else 0},
                "data": [{"custom": {"lookup_id": self.started[-1]["custom"]["lookup_id"]} if self.started else {},
                          "contact_info": info}]}


def fe_row(db, oid):
    return db.one("SELECT * FROM engine_email_lookups WHERE opportunity_id=%s AND provider='fullenrich'", (oid,))


def rh_row(db, oid):
    return db.one("SELECT * FROM engine_email_lookups WHERE opportunity_id=%s AND provider='reachhunt'", (oid,))


@pytest.fixture
def queued(db, outreach):
    return outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, reachhunt=True)


def contact_of(db, x):
    return str(draft_of(db, x.oid)["contact_id"])


# ---------------------------------------------------------------- when FullEnrich looks
def test_reachhunt_finding_nobody_hands_the_search_to_fullenrich(db, queued):
    stats = run_lookups(db, queued.rt.cfg, FakeReachHunt(FakeClient(people=[])), fallback=True)
    assert rh_row(db, queued.oid)["status"] == "not_found" and stats["to_fullenrich"] == 1
    row = fe_row(db, queued.oid)
    assert row["status"] == "queued" and row["reason"].startswith("ReachHunt found no email")


def test_without_fallback_reachhunt_ends_as_before(db, queued):
    run_lookups(db, queued.rt.cfg, FakeReachHunt(FakeClient(people=[])))
    assert rh_row(db, queued.oid)["status"] == "not_found" and fe_row(db, queued.oid) is None


def test_queued_reachhunt_lookups_go_to_fullenrich_when_reachhunt_is_not_set_up(db, queued):
    assert hand_over(db) == 1
    assert rh_row(db, queued.oid)["status"] == "failed" and fe_row(db, queued.oid)["status"] == "queued"


# ---------------------------------------------------------------- the search
def test_a_deliverable_address_becomes_the_recipient(db, queued):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich()
    assert run_fullenrich(db, queued.rt.cfg, fe)["started"] == 1
    sent = fe.started[0]
    assert (sent["first_name"], sent["last_name"], sent["domain"]) == ("Sara", "Haddad", DOMAIN)
    row = fe_row(db, queued.oid)
    assert row["status"] == "finding" and row["job_id"] == "job-1"
    stats = run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    row = fe_row(db, queued.oid)
    assert row["status"] == "found" and row["email_status"] == "VALID" and row["credits"] == 1 and stats["attached"] == 1
    assert [(e["email"], e["status"], e["source"]) for e in emails_of(db, queued.oid)] == [
        (f"sara.haddad@{DOMAIN}", "VALID", "fullenrich")]
    assert draft_of(db, queued.oid)["recipient"] == f"sara.haddad@{DOMAIN}"


@pytest.mark.parametrize("rating,used,status", [("HIGH_PROBABILITY", True, "VALID"), ("CATCH_ALL", False, "ACCEPT_ALL"),
                                                ("INVALID", False, "INVALID")])
def test_only_deliverable_and_high_probability_are_used(db, queued, rating, used, status):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich(rating=rating)
    run_fullenrich(db, queued.rt.cfg, fe)
    run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    assert fe_row(db, queued.oid)["email_status"] == status
    assert (draft_of(db, queued.oid)["recipient"] == f"sara.haddad@{DOMAIN}") is used


def test_an_address_off_the_company_domain_is_kept_but_not_used(db, queued):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich(email="sara@gmail.example")
    run_fullenrich(db, queued.rt.cfg, fe)
    run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    assert "not on the company's domain" in fe_row(db, queued.oid)["detail"] and not draft_of(db, queued.oid)["recipient"]


def test_no_email_ends_without_a_charge(db, queued):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich(email=None)
    run_fullenrich(db, queued.rt.cfg, fe)
    run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    row = fe_row(db, queued.oid)
    assert row["status"] == "not_found" and row["credits"] == 0 and "no charge" in row["detail"]


def test_checks_wait_between_polls_and_while_fullenrich_works(db, queued):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich()
    run_fullenrich(db, queued.rt.cfg, fe)
    assert run_fullenrich(db, queued.rt.cfg, fe)["waiting"] == 1 and fe.calls == ["start"]      # within 5 minutes
    fe.ready = False
    assert run_fullenrich(db, queued.rt.cfg, fe, now=LATER)["waiting"] == 1 and fe_row(db, queued.oid)["status"] == "finding"


def test_out_of_credits_stops_the_run(db, queued):
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich(status="CREDITS_INSUFFICIENT")
    run_fullenrich(db, queued.rt.cfg, fe)
    stats = run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    assert fe_row(db, queued.oid)["status"] == "failed" and "out of credits" in stats["stopped"]


def test_a_single_name_is_not_sent(db, queued):
    db.run("UPDATE engine_contacts SET full_name='Sara' WHERE id=%s", (contact_of(db, queued),))
    queue_fullenrich(db, contact_of(db, queued), queued.oid, "test")
    fe = FakeFullEnrich()
    run_fullenrich(db, queued.rt.cfg, fe)
    assert fe.calls == [] and "first and a last name" in fe_row(db, queued.oid)["detail"]


# ---------------------------------------------------------------- Find email
def press(db, x, rh, fe):
    return find_now(db, x.rt.cfg, rh, FakeVerifier(find_status="INVALID"), opportunity_id=x.oid,
                    contact_id=contact_of(db, x), actor="operator", fe=fe)


def test_find_email_uses_fullenrich_when_reachhunt_is_not_set_up(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, reachhunt=False)
    fe = FakeFullEnrich()
    assert press(db, x, None, fe)["started"] == 1 and fe_row(db, x.oid)["reason"].startswith("Find email pressed")


def test_find_email_goes_to_fullenrich_after_reachhunt_found_nothing(db, queued):
    rh = FakeReachHunt(FakeClient(people=[]))
    run_lookups(db, queued.rt.cfg, rh)                    # ended before FullEnrich was set up
    rh.client.calls.clear()
    fe = FakeFullEnrich()
    press(db, queued, rh, fe)
    assert fe.calls == ["start"] and rh.client.calls == [] and rh_row(db, queued.oid)["status"] == "not_found"


def test_find_email_runs_reachhunt_then_fullenrich_in_one_click(db, queued):
    fe = FakeFullEnrich()
    out = press(db, queued, FakeReachHunt(FakeClient(people=[])), fe)
    assert out["to_fullenrich"] == 1 and out["fullenrich"]["started"] == 1


# ---------------------------------------------------------------- the client
def mock(handler):
    return FullEnrichClient("test-key", transport=httpx.MockTransport(handler))


def test_client_sends_the_contact_and_reads_the_result():
    seen = {}

    def handler(req):
        seen.setdefault("auth", req.headers["Authorization"])
        if req.method == "POST":
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"enrichment_id": "e-1"})
        if req.url.path.endswith("/e-1") and "done" not in seen:
            seen["done"] = True
            return httpx.Response(400, json={"code": "error.enrichment.in_progress", "message": "still running"})
        return httpx.Response(200, json={"status": "FINISHED", "cost": {"credits": 1}, "data": [
            {"custom": {"lookup_id": "l1"}, "contact_info": {"most_probable_work_email": {"email": "A@B.example",
                                                                                         "status": "DELIVERABLE"}}}]})
    c = mock(handler)
    assert c.start("n", [{"first_name": "A", "last_name": "B", "domain": "b.example", "linkedin_url": None,
                          "custom": {"lookup_id": "l1"}}]) == "e-1"
    assert seen["auth"] == "Bearer test-key"
    item = seen["body"]["data"][0]
    assert item["enrich_fields"] == ["contact.work_emails"] and "linkedin_url" not in item
    assert c.result("e-1") is None
    assert best_work_email(c.result("e-1")["data"][0]) == ("a@b.example", "DELIVERABLE")


def test_client_raises_on_a_refused_key():
    c = mock(lambda req: httpx.Response(401, json={"message": "invalid api key"}))
    with pytest.raises(FullEnrichError) as e:
        c.credits()
    assert e.value.status == 401


# ---------------------------------------------------------------- D-121: Find emails for everyone not on LinkedIn
def test_people_not_on_linkedin_are_found_in_one_click(db, queued):
    from dentrebair.engine.email_lookup import find_not_on_linkedin, not_on_linkedin
    camp = str(db.one("SELECT campaign_id FROM engine_opportunities WHERE id=%s", (queued.oid,))["campaign_id"])
    assert not_on_linkedin(db, camp) == []                            # nobody known to be off LinkedIn yet
    run_lookups(db, queued.rt.cfg, FakeReachHunt(FakeClient(people=[])))   # ReachHunt: nobody on LinkedIn
    assert rh_row(db, queued.oid)["detail"].startswith("not found on LinkedIn")
    assert [str(r["opportunity_id"]) for r in not_on_linkedin(db, camp)] == [queued.oid]
    fe = FakeFullEnrich()
    out = find_not_on_linkedin(db, queued.rt.cfg, fe, camp, actor="operator")
    assert out["queued"] == 1 and out["started"] == 1 and fe_row(db, queued.oid)["status"] == "finding"
    assert not_on_linkedin(db, camp) == []                            # not asked twice
    run_fullenrich(db, queued.rt.cfg, fe, now=LATER)
    assert draft_of(db, queued.oid)["recipient"] == f"sara.haddad@{DOMAIN}"
