"""D-063 (L1): LinkedIn or email for each chosen buyer.

Active on LinkedIn (exactly one member on the company's domain, passes ReachHunt's "posted recently" filter, confirmed
by full name once added): LinkedIn route. Anything else: email route, as today. Never a guess.

People, companies and profiles are synthetic fixtures; ReachHunt is a fake and nothing external is called.
"""
from __future__ import annotations

import datetime as dt

import pytest

from dentrebair.engine.linkedin import check_for, queue_existing, run_checks
from tests.test_engine_email_lookup import MEMBER, SARA_ONLY, FakeClient, FakeReachHunt
from tests.test_engine_outreach import DOMAIN, FakeVerifier, done, draft_of, outreach  # noqa: F401
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401

pytestmark = pytest.mark.critical


class ActivityClient(FakeClient):
    """The fake people search, with ReachHunt's recent-activity filter: only members in `active` pass it."""

    def __init__(self, *, active=(MEMBER,), **kw):
        super().__init__(**kw)
        self.active = set(active)

    def search_people(self, keyword, company_keywords, limit=10, *, recent_activity=False):
        self.calls.append(("search_active" if recent_activity else "search", keyword, tuple(company_keywords)))
        return [p for p in self.people if p["id"] in self.active] if recent_activity else self.people


def rh_with(**kw):
    return FakeReachHunt(ActivityClient(**kw))


def row(db, oid):
    return db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s", (oid,))


def kinds(rh):
    return [c[0] for c in rh.client.calls]


@pytest.fixture
def chosen(db, outreach):
    """Sara Haddad chosen as buyer, the LinkedIn check switched on; email steps as in D-062."""
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, linkedin=True)
    done(x, "buyer", "draft")
    return x


# ---------------------------------------------------------------- queueing
def test_choosing_a_buyer_queues_the_linkedin_check(db, chosen):
    r = row(db, chosen.oid)
    assert r["state"] == "queued" and r["route"] is None
    assert chosen.tasks["buyer"]["result"]["linkedin_check"] is True


def test_no_check_when_the_linkedin_check_is_off(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, linkedin=False)
    assert row(db, x.oid) is None and x.tasks["buyer"]["result"]["linkedin_check"] is False


def test_queue_existing_checks_buyers_chosen_before_and_skips_sent_ones(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY)
    assert row(db, x.oid) is None
    assert queue_existing(db) == 1 and row(db, x.oid)["state"] == "queued"
    assert queue_existing(db) == 0                                          # never twice
    db.run("DELETE FROM engine_linkedin_outreach")
    db.run("UPDATE engine_drafts SET status='sent' WHERE opportunity_id=%s", (x.oid,))
    assert queue_existing(db) == 0                                          # already emailed


# ---------------------------------------------------------------- the route
def test_active_and_confirmed_by_full_name_takes_the_linkedin_route(db, chosen):
    rh = rh_with()
    s1 = run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert r["state"] == "adding" and r["member_id"] == MEMBER and r["recent_activity"] is True
    assert r["credits"] == 1000 and s1["credits"] == 1000
    assert ("import", (MEMBER,), "list-enrich") in rh.client.calls
    s2 = run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert (r["state"], r["route"], r["lead_id"]) == ("planned", "linkedin", "lead-1") and s2["linkedin"] == 1
    assert r["profile_url"].endswith("sara-haddad-fixture") and r["decided_at"] is not None
    assert db.one("SELECT profile_url FROM engine_contacts WHERE id=%s", (r["contact_id"],))["profile_url"].endswith("sara-haddad-fixture")
    assert db.one("SELECT count(*) AS n FROM audit_log WHERE action='engine:linkedin_planned'")["n"] == 1


def test_on_linkedin_but_not_active_takes_the_email_route_and_costs_nothing(db, chosen):
    rh = rh_with(active=())
    s = run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert (r["state"], r["route"], r["recent_activity"], r["credits"]) == ("email_only", "email", False, 0)
    assert r["member_id"] == MEMBER and "not posted recently" in r["reason"] and s["email"] == 1
    assert "import" not in kinds(rh)


def test_the_activity_filter_is_asked_with_the_search_that_found_the_member(db, chosen):
    rh = rh_with()
    run_checks(db, chosen.rt.cfg, rh)
    plain = [c for c in rh.client.calls if c[0] == "search"]
    active = [c for c in rh.client.calls if c[0] == "search_active"]
    assert len(active) == 1 and active[0][1:] == plain[-1][1:]


@pytest.mark.parametrize("people, why", [
    ([], "nobody with this first name lists"),
    ([{"id": "ACoA-1", "firstName": "Sara", "website": f"https://{DOMAIN}"},
      {"id": "ACoA-2", "firstName": "Sara", "website": f"https://{DOMAIN}"}], "2 people on LinkedIn match"),
    ([{"id": MEMBER, "firstName": "Sara", "website": "https://another-firm.example"}], "nobody with this first name lists"),
    ([{"id": MEMBER, "firstName": "Samir", "website": f"https://{DOMAIN}"}], "nobody with this first name lists"),
])
def test_no_single_match_on_the_company_domain_takes_the_email_route(db, chosen, people, why):
    rh = rh_with(people=people, active=[p["id"] for p in people])
    run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert (r["state"], r["route"], r["credits"]) == ("email_only", "email", 0) and why in r["reason"]
    assert "import" not in kinds(rh) and "search_active" not in kinds(rh)


def test_a_different_full_name_takes_the_email_route(db, chosen):
    rh = rh_with(lead={"id": "lead-1", "platformId": MEMBER, "name": "Sara Khoury",
                       "profileUrl": "https://www.linkedin.com/in/sara-khoury-fixture"})
    run_checks(db, chosen.rt.cfg, rh)
    run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert (r["state"], r["route"]) == ("email_only", "email") and "Sara Khoury" in r["reason"]
    assert db.one("SELECT profile_url FROM engine_contacts WHERE id=%s", (r["contact_id"],))["profile_url"] is None


def test_a_person_never_added_is_given_up_and_takes_the_email_route(db, chosen):
    rh = rh_with()
    rh.client.leads = lambda list_id, search=None: []
    run_checks(db, chosen.rt.cfg, rh)
    s = run_checks(db, chosen.rt.cfg, rh)
    assert row(db, chosen.oid)["state"] == "adding" and s["waiting"] == 1
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=chosen.rt.cfg.buyers.reachhunt.import_wait_hours + 1)
    run_checks(db, chosen.rt.cfg, rh, now=later)
    r = row(db, chosen.oid)
    assert (r["state"], r["route"]) == ("failed", "email") and "never added" in r["reason"]


def test_a_lead_already_in_reachhunt_costs_no_credits(db, chosen):
    rh = rh_with(people=[{"id": MEMBER, "firstName": "Sara", "website": f"https://{DOMAIN}", "alreadyExists": True}])
    run_checks(db, chosen.rt.cfg, rh)
    assert row(db, chosen.oid)["credits"] == 0


# ---------------------------------------------------------------- limits and switches
def test_the_daily_limit_holds_checks_until_tomorrow(db, chosen):
    chosen.rt.cfg.linkedin.max_checks_per_day = 0
    rh = rh_with()
    s = run_checks(db, chosen.rt.cfg, rh)
    assert row(db, chosen.oid)["state"] == "queued" and s["waiting"] == 1 and "daily" in s["deferred"]
    assert rh.client.calls == []


def test_nothing_runs_when_the_linkedin_check_is_switched_off(db, chosen):
    chosen.rt.cfg.linkedin.enabled = False
    rh = rh_with()
    assert "skipped" in run_checks(db, chosen.rt.cfg, rh) and rh.client.calls == []


def test_running_out_of_credits_stops_the_run(db, chosen):
    rh = rh_with()

    def broke(*a, **k):
        raise RuntimeError("ReachHunt 402: not enough credits")
    rh.client.import_people = broke
    s = run_checks(db, chosen.rt.cfg, rh)
    assert "credits" in s["stopped"] and row(db, chosen.oid)["state"] == "queued"


def test_the_email_path_is_unchanged_by_the_check(db, chosen):
    """L1 only records the route; the draft and the D-062 email lookup carry on as before until LinkedIn sending exists."""
    before = draft_of(db, chosen.oid)
    run_checks(db, chosen.rt.cfg, rh_with())
    run_checks(db, chosen.rt.cfg, rh_with())
    after = draft_of(db, chosen.oid)
    assert (after["version"], after["status"], after["recipient"]) == (before["version"], before["status"], before["recipient"])


# ---------------------------------------------------------------- the review page
def test_the_review_page_shows_the_buyers_channel(db, policy, chosen):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    from tests.test_engine_sending import build
    chosen.did = str(draft_of(db, chosen.oid)["id"])
    w = build(db, policy, chosen, approve=False)
    rh = rh_with()
    run_checks(db, chosen.rt.cfg, rh)
    run_checks(db, chosen.rt.cfg, rh)
    assert check_for(db, chosen.oid)["route"] == "linkedin"
    page = TestClient(create_app(w.rt)).get(f"/engine/opportunities/{chosen.oid}").text
    assert 'title="LinkedIn first; email if no answer">' in page and 'Channel</span></dt>' in page     # D-108: icon rows
    assert "No address yet" in page and 'aria-label="Find email"' in page   # L3: looked for only if needed, or on request (D-067)
    assert "LinkedIn: LinkedIn first, then email if no answer in time. Active on LinkedIn and confirmed by full name (1,000 credits)" in page


# ---------------------------------------------------------------- matching seen live (2026-12-11)
def test_a_title_in_the_first_name_field_is_matched_then_confirmed_by_full_name(db, chosen):
    """LinkedIn showed Ravi Thanki's first name as "CA": the domain match goes on, the full name decides."""
    rh = rh_with(people=[{"id": MEMBER, "firstName": "Dr.", "website": f"https://{DOMAIN}"}])
    run_checks(db, chosen.rt.cfg, rh)
    assert row(db, chosen.oid)["state"] == "adding"
    run_checks(db, chosen.rt.cfg, rh)
    assert row(db, chosen.oid)["route"] == "linkedin"
    other = rh_with(people=[{"id": MEMBER, "firstName": "Dr.", "website": f"https://{DOMAIN}"}],
                    lead={"id": "lead-1", "platformId": MEMBER, "name": "Dr. Karim Nasser", "profileUrl": None})
    db.run("UPDATE engine_linkedin_outreach SET state='queued', route=NULL, started_at=NULL")
    run_checks(db, chosen.rt.cfg, other)
    run_checks(db, chosen.rt.cfg, other)
    assert row(db, chosen.oid)["route"] == "email" and "Karim Nasser" in row(db, chosen.oid)["reason"]


def test_the_company_is_also_searched_by_its_first_word(db, chosen):
    """"KGRN" found the buyer where "KGRN Chartered Accountants" found no one."""
    from dentrebair.engine.identity import search_name
    name = search_name(db.one("SELECT name FROM engine_companies WHERE id=%s", (chosen.co,))["name"])
    first = name.split()[0]
    rh = rh_with()
    everyone = rh.client.people
    rh.client.search_people = lambda keyword, words, limit=10, *, recent_activity=False: (
        rh.client.calls.append(("search_active" if recent_activity else "search", keyword, tuple(words))) or
        (everyone if list(words) == [first] else []))
    run_checks(db, chosen.rt.cfg, rh)
    r = row(db, chosen.oid)
    assert r["state"] == "adding" and r["member_id"] == MEMBER
    assert [c[2] for c in rh.client.calls if c[0] == "search"] == [(name,), (first,)]
    assert [c[2] for c in rh.client.calls if c[0] == "search_active"] == [(first,)]
