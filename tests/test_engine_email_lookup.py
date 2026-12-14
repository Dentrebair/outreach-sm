"""D-062: ReachHunt is the third way to find a buyer's email, used only after (1) the published address and (2)
Reacher's pattern check failed with a real answer.

People, companies and addresses are synthetic fixtures; ReachHunt and Reacher are fakes and nothing external is called.
"""
from __future__ import annotations

import datetime as dt

import pytest

from dentrebair.engine import drafts as dr
from dentrebair.engine.email_lookup import (escalation, find_now, queue, first_name_matches, full_name_matches, retry_pending,
                                            run_lookups, same_company_name)
from dentrebair.integrations.email_finder.reacher import NO_CONNECT
from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentResult
from tests.test_engine_outreach import (DOMAIN, SARA_QUOTE, FakeVerifier, buyers, done, draft_of, emails_of, opp_row,  # noqa: F401
                                        outreach, person)
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401

pytestmark = pytest.mark.critical

SARA_ONLY = buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE))
MEMBER = "ACoA-FIXTURE-SARA"


class NoConnectVerifier(FakeVerifier):
    """Reacher on a machine whose outbound port 25 is blocked."""

    def find(self, req):
        self.calls.append(("find", req.full_name, req.company_domain))
        return EnrichmentResult(email=None, status=EmailStatus.UNKNOWN, provider=self.name, is_mock=True,
                                failure_reason=NO_CONNECT, checked_at=dt.datetime.now(dt.timezone.utc))


class FakeClient:
    def __init__(self, people=None, lead=None):
        self.people = people if people is not None else [
            {"id": "ACoA-OTHER", "firstName": "Sara", "website": "https://another-firm.example", "jobTitle": "Manager"},
            {"id": MEMBER, "firstName": "Sara", "website": f"https://www.{DOMAIN}/", "jobTitle": "Operations Manager"}]
        self.lead_row = lead if lead is not None else {"id": "lead-1", "platformId": MEMBER, "name": "Sara Haddad",
                                                       "profileUrl": "https://www.linkedin.com/in/sara-haddad-fixture"}
        self.calls: list[tuple] = []
        self.imported = False

    def search_people(self, keyword, company_keywords, limit=10):
        self.calls.append(("search", keyword, tuple(company_keywords)))
        return self.people

    def import_people(self, member_ids, list_id, account_id=None):
        self.calls.append(("import", tuple(member_ids), list_id))
        self.imported = True
        return {"queued": 1}

    def leads(self, list_id, search=None):
        self.calls.append(("leads", search))
        return [self.lead_row] if self.imported else []

    def find_email_async(self, lead_id):
        self.calls.append(("find", lead_id))
        return {"accepted": True}

    def lead(self, lead_id):
        self.calls.append(("lead", lead_id))
        return self.lead_row


class FakeLists:
    def get(self, kind):
        return f"list-{kind}"


class FakeReachHunt:
    def __init__(self, client=None):
        self.client, self.lists = client or FakeClient(), FakeLists()

    def account_id(self):
        return None


def lookup(db, oid):
    return db.one("SELECT * FROM engine_email_lookups WHERE opportunity_id=%s", (oid,))


def kinds(rh):
    return [c[0] for c in rh.client.calls]


# ---------------------------------------------------------------- when ReachHunt is used
def test_reachhunt_is_queued_only_after_both_steps_failed_with_a_real_answer(db, outreach):
    v = FakeVerifier(find_status="ACCEPT_ALL")
    x = outreach(email=v, people=SARA_ONLY, reachhunt=True)
    done(x, "buyer", "draft")
    assert v.calls == [("find", "Sara Haddad", DOMAIN)]
    row = lookup(db, x.oid)
    assert row["status"] == "queued" and "common address patterns: ACCEPT_ALL" in row["reason"]
    assert x.tasks["buyer"]["result"]["reachhunt"] is True and opp_row(db, x.oid)["contact_pending"] is True


def test_an_unconfirmed_published_address_also_sends_the_buyer_to_reachhunt(db, outreach):
    x = outreach(email=FakeVerifier(verify="ACCEPT_ALL"), reachhunt=True)
    assert "published address sara.haddad@" in lookup(db, x.oid)["reason"]


def test_reachhunt_looks_at_once_when_reacher_cannot_reach_the_mail_server(db, outreach):
    """D-080: a blocked port 25 no longer stalls the lookup."""
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=True)
    assert lookup(db, x.oid)["status"] == "queued" and x.tasks["buyer"]["result"]["reachhunt"] is True
    assert "port 25" in lookup(db, x.oid)["reason"]


def test_reachhunt_looks_at_once_without_reacher(db, outreach):
    x = outreach(email=None, people=SARA_ONLY, reachhunt=True)
    assert lookup(db, x.oid)["status"] == "queued" and x.tasks["buyer"]["status"] == "completed"
    assert "Reacher is not configured" in lookup(db, x.oid)["reason"]


def test_no_reachhunt_when_reacher_confirmed_an_address(db, outreach):
    y = outreach(email=FakeVerifier(found=f"s.haddad@{DOMAIN}"), people=SARA_ONLY, reachhunt=True)
    assert lookup(db, y.oid) is None and draft_of(db, y.oid)["recipient"] == f"s.haddad@{DOMAIN}"


def test_no_reachhunt_when_it_is_not_configured(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, reachhunt=False)
    assert lookup(db, x.oid) is None
    assert any("ReachHunt is not configured" in n for n in x.tasks["buyer"]["result"]["notes"])


def test_escalation_rules():
    v, now = FakeVerifier(), dt.datetime.now(dt.timezone.utc)
    r = lambda status, why=None, email=None: EnrichmentResult(email=email, status=EmailStatus(status), provider="x",  # noqa: E731
                                                              failure_reason=why, checked_at=now)
    assert escalation(None, v, DOMAIN, r("INVALID", "server rejected every common pattern"))[0] is True
    assert escalation(None, v, DOMAIN, r("INVALID", "domain does not accept mail"))[0] is True
    assert escalation(None, v, DOMAIN, r("UNKNOWN", "mail server did not give a clear answer"))[0] is True
    assert escalation(None, v, DOMAIN, r("UNKNOWN", NO_CONNECT))[0] is True          # D-080: port 25 blocked
    assert escalation(None, None, DOMAIN, None)[0] is True                            # D-080: no checker here
    assert escalation(None, v, None, r("INVALID"))[0] is True                       # D-094: no website, ReachHunt looks
    assert escalation(None, v, DOMAIN, r("VALID", email=f"a@{DOMAIN}"))[0] is False


def test_names_shown_by_linkedin():
    assert first_name_matches("CA Ravi", "Ravi Thanki") and not first_name_matches("Ravindra", "Ravi Thanki")
    assert full_name_matches("CA Ravi Thanki", "Ravi Thanki") and not full_name_matches("Ravi Kumar", "Ravi Thanki")
    assert full_name_matches("Vineeth P M", "Vineeth P. M.")


# ---------------------------------------------------------------- the lookup
@pytest.fixture
def queued(db, outreach):
    return outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, reachhunt=True)


def test_found_valid_address_becomes_the_recipient_as_a_new_version(db, queued):
    x, rh = queued, FakeReachHunt()
    before = draft_of(db, x.oid)
    s1 = run_lookups(db, x.rt.cfg, rh)
    row = lookup(db, x.oid)
    assert row["status"] == "adding" and row["member_id"] == MEMBER and row["credits"] == 1000 and s1["credits"] == 1000
    assert ("import", (MEMBER,), "list-enrich") in rh.client.calls          # only the match on the company's domain
    run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] == "finding" and ("find", "lead-1") in rh.client.calls
    rh.client.lead_row = {**rh.client.lead_row, "foundEmail": f"Sara.Haddad@{DOMAIN}", "emailStatus": "valid",
                          "emailCheckedAt": "2026-12-10T08:00:00Z"}
    s3 = run_lookups(db, x.rt.cfg, rh)
    row = lookup(db, x.oid)
    assert row["status"] == "found" and row["email_status"] == "VALID" and row["credits"] == 21000 and s3["attached"] == 1
    assert [(e["email"], e["status"], e["source"]) for e in emails_of(db, x.oid)] == [(f"sara.haddad@{DOMAIN}", "VALID", "reachhunt")]
    d = draft_of(db, x.oid)
    assert d["recipient"] == f"sara.haddad@{DOMAIN}" and d["version"] == before["version"] + 1
    assert dr.recipient_problem(db, d) is None and opp_row(db, x.oid)["contact_pending"] is False
    assert db.one("SELECT profile_url FROM engine_contacts WHERE id=%s", (row["contact_id"],))["profile_url"].endswith("sara-haddad-fixture")


def test_no_match_or_several_matches_add_nobody(db, queued):
    x = queued
    rh = FakeReachHunt(FakeClient(people=[{"id": "A", "firstName": "Sara", "website": "https://another-firm.example"}]))
    run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] == "not_found" and "import" not in kinds(rh) and lookup(db, x.oid)["credits"] == 0
    searches = [c for c in rh.client.calls if c[0] == "search"]
    assert [c[2] for c in searches] == [("Synthetic Freight 1 LLC",), ("Synthetic",), ()]   # company, its first word, name alone


def test_two_people_on_the_domain_are_not_guessed_between(db, queued):
    x = queued
    two = [{"id": "A", "firstName": "Sara", "website": DOMAIN}, {"id": "B", "firstName": "Sara", "website": DOMAIN}]
    rh = FakeReachHunt(FakeClient(people=two))
    run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] == "not_found" and "did not guess" in lookup(db, x.oid)["detail"]
    assert "import" not in kinds(rh)


def test_a_different_full_name_stops_before_the_paid_email_search(db, queued):
    x, rh = queued, FakeReachHunt()
    rh.client.lead_row = {**rh.client.lead_row, "name": "Sara Mansour"}
    run_lookups(db, x.rt.cfg, rh)
    run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] == "not_found" and "find" not in kinds(rh)


@pytest.mark.parametrize("email,status,why", [("sara@gmail.example", "valid", "not on the company's domain"),
                                              (f"sara.haddad@{DOMAIN}", "catch_all", None)])
def test_unusable_found_addresses_are_kept_but_not_used(db, queued, email, status, why):
    x, rh = queued, FakeReachHunt()
    rh.client.lead_row = {**rh.client.lead_row, "foundEmail": email, "emailStatus": status}
    run_lookups(db, x.rt.cfg, rh)
    run_lookups(db, x.rt.cfg, rh)
    row = lookup(db, x.oid)
    assert row["status"] == "found" and "find" not in kinds(rh)
    assert draft_of(db, x.oid)["recipient"] is None and opp_row(db, x.oid)["contact_pending"] is True
    if why:
        assert why in row["detail"]
    else:
        assert row["email_status"] == "ACCEPT_ALL"


def test_the_operators_recipient_is_never_replaced(db, queued):
    x, rh = queued, FakeReachHunt()
    d = draft_of(db, x.oid)
    dr.set_recipient(db, x.rt.cfg, str(d["id"]), email=f"ops@{DOMAIN}", actor="operator")
    rh.client.lead_row = {**rh.client.lead_row, "foundEmail": f"sara.haddad@{DOMAIN}", "emailStatus": "valid"}
    run_lookups(db, x.rt.cfg, rh)
    run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] == "found" and draft_of(db, x.oid)["recipient"] == f"ops@{DOMAIN}"


def test_an_email_search_that_finds_nothing_ends_without_a_charge(db, queued):
    x, rh = queued, FakeReachHunt()
    run_lookups(db, x.rt.cfg, rh)
    run_lookups(db, x.rt.cfg, rh)
    rh.client.lead_row = {**rh.client.lead_row, "enrichingEmail": False, "emailCheckedAt": "2026-12-10T08:00:00Z"}
    run_lookups(db, x.rt.cfg, rh)
    row = lookup(db, x.oid)
    assert row["status"] == "not_found" and row["credits"] == 1000


def test_lookups_have_no_daily_cap(db, queued):
    """D-106: a queued lookup starts however many started today; ReachHunt's own limits apply."""
    x, rh = queued, FakeReachHunt()
    db.run("UPDATE engine_email_lookups SET started_at = now() WHERE contact_id <> (SELECT contact_id FROM engine_email_lookups "
           "WHERE opportunity_id=%s LIMIT 1)", (x.oid,))
    stats = run_lookups(db, x.rt.cfg, rh)
    assert lookup(db, x.oid)["status"] != "queued" and rh.client.calls and "deferred" not in stats


def test_switched_off_does_nothing(db, queued):
    x, rh = queued, FakeReachHunt()
    x.rt.cfg.buyers.reachhunt.enabled = False
    assert "skipped" in run_lookups(db, x.rt.cfg, rh) and rh.client.calls == []


# ---------------------------------------------------------------- after deploying: steps 1 and 2 again
def test_retry_after_port_25_opens_sets_the_recipient(db, outreach):
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)     # no lookup queued by the pipeline
    assert lookup(db, x.oid) is None
    out = retry_pending(db, x.rt.cfg, FakeVerifier(found=f"s.haddad@{DOMAIN}"), reachhunt=True)
    assert out[0]["recipient_set"] is True and out[0]["reachhunt_queued"] is False
    assert draft_of(db, x.oid)["recipient"] == f"s.haddad@{DOMAIN}" and opp_row(db, x.oid)["contact_pending"] is False


def test_retry_that_gets_a_real_no_queues_reachhunt_once(db, outreach):
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)
    out = retry_pending(db, x.rt.cfg, FakeVerifier(find_status="INVALID"), reachhunt=True)
    assert out[0]["reachhunt_queued"] is True and lookup(db, x.oid)["status"] == "queued"
    assert retry_pending(db, x.rt.cfg, FakeVerifier(find_status="INVALID"), reachhunt=True) == []


# ---------------------------------------------------------------- D-067: Find email on the review page
def press(db, x, rh, verifier):
    contact = str(draft_of(db, x.oid)["contact_id"])
    return find_now(db, x.rt.cfg, rh, verifier, opportunity_id=x.oid, contact_id=contact, actor="operator")


def test_find_email_uses_reachhunt_when_the_mail_server_cannot_be_reached(db, outreach):
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)
    assert lookup(db, x.oid) is None                     # ReachHunt switched off for the pipeline here
    rh = FakeReachHunt()
    press(db, x, rh, NoConnectVerifier())
    row = lookup(db, x.oid)
    assert row["status"] == "adding" and "port 25" in row["reason"] and "import" in kinds(rh)
    press(db, x, rh, NoConnectVerifier())                # the next click moves it on one step
    assert lookup(db, x.oid)["status"] == "finding"


def test_find_email_goes_ahead_after_a_linkedin_reply(db, queued, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.replied_on_linkedin", lambda *a: True)
    rh = FakeReachHunt()
    assert run_lookups(db, queued.rt.cfg, rh)["held"] == 1 and lookup(db, queued.oid)["status"] == "queued"
    press(db, queued, rh, FakeVerifier(find_status="INVALID"))
    assert lookup(db, queued.oid)["status"] == "adding"


def test_the_search_is_not_held_while_linkedin_has_its_turn(db, queued):
    """D-080: lookups start at once; only a LinkedIn reply holds them."""
    run_lookups(db, queued.rt.cfg, FakeReachHunt())
    assert lookup(db, queued.oid)["status"] == "adding"


def test_find_email_starts_a_lookup_that_found_nothing_again(db, queued):
    rh = FakeReachHunt(FakeClient(people=[]))
    run_lookups(db, queued.rt.cfg, rh)
    assert lookup(db, queued.oid)["status"] == "not_found"
    rh.client.people = FakeClient().people
    press(db, queued, rh, FakeVerifier(find_status="INVALID"))
    assert lookup(db, queued.oid)["status"] == "adding"


def test_find_email_takes_a_confirmed_address_without_reachhunt(db, outreach):
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)
    rh = FakeReachHunt()
    assert press(db, x, rh, FakeVerifier(found=f"s.haddad@{DOMAIN}")) == {"found": True}
    assert draft_of(db, x.oid)["recipient"] == f"s.haddad@{DOMAIN}" and rh.client.calls == [] and lookup(db, x.oid) is None


def test_only_the_buyer_is_looked_up_on_reachhunt_and_only_their_address_reaches_the_draft(db, outreach):
    """D-080: the buyer step checks every contact (up to 4) with the mail server side by side. D-104: ReachHunt (paid)
    looks only for the buyer, the person contacted; another contact's address never clears the buyer's contact-pending."""
    x = outreach(email=FakeVerifier(verify="INVALID", find_status="INVALID"), reachhunt=True)
    rows = db.all("SELECT l.status, oc.is_buyer FROM engine_email_lookups l JOIN engine_opportunity_contacts oc "
                  "ON oc.contact_id=l.contact_id AND oc.opportunity_id=l.opportunity_id WHERE l.opportunity_id=%s", (x.oid,))
    assert [r["is_buyer"] for r in rows] == [True]
    other = db.one("SELECT oc.contact_id FROM engine_opportunity_contacts oc WHERE oc.opportunity_id=%s AND NOT oc.is_buyer",
                   (x.oid,))["contact_id"]
    from dentrebair.engine.drafts import use_found_email
    assert use_found_email(db, x.rt.cfg, x.oid, str(other), "00000000-0000-0000-0000-000000000000", "o@x.example",
                           actor="test") is False
    assert opp_row(db, x.oid)["contact_pending"] is True
    with db.tx() as c:                                   # D-104: one queued before the change waits, unpaid
        queue(c, str(other), x.oid, "queued before D-104")
    stats = run_lookups(db, x.rt.cfg, FakeReachHunt(FakeClient()))
    assert stats["held"] >= 1
    assert db.one("SELECT status FROM engine_email_lookups WHERE contact_id=%s", (other,))["status"] == "queued"


# ---------------------------------------------------------------- D-094: a company without a website
def test_a_company_without_a_website_is_matched_by_name_and_country(db, outreach):
    """No website means no domain to compare: the LinkedIn company must be the same name (legal suffix, "&" and case
    aside) in the same country. A same-named firm in another country, or a different name, is not taken."""
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)
    name = db.one("SELECT name, country FROM engine_companies WHERE id=%s", (x.co,))
    with db.tx() as c:
        c.execute("UPDATE engine_companies SET canonical_domain=NULL WHERE id=%s", (x.co,))
    rh = FakeReachHunt(FakeClient(people=[
        {"id": "ACoA-ELSEWHERE", "firstName": "Sara", "company": name["name"], "country": "India", "website": None},
        {"id": "ACoA-OTHER-NAME", "firstName": "Sara", "company": name["name"] + " Gati", "country": "United Arab Emirates"},
        {"id": MEMBER, "firstName": "Sara", "company": name["name"].upper() + " LLC", "country": "United Arab Emirates",
         "website": None, "jobTitle": "Operations Manager"}]))
    press(db, x, rh, None)
    row = lookup(db, x.oid)
    assert name["country"] == "AE"
    assert row["status"] == "adding" and row["member_id"] == MEMBER and "None" not in (row["detail"] or "")
    assert "no website" in row["reason"]


def test_a_found_address_is_used_when_the_company_has_no_website(db, outreach):
    x = outreach(email=NoConnectVerifier(), people=SARA_ONLY, reachhunt=False)
    name = db.one("SELECT name FROM engine_companies WHERE id=%s", (x.co,))["name"]
    with db.tx() as c:
        c.execute("UPDATE engine_companies SET canonical_domain=NULL WHERE id=%s", (x.co,))
    rh = FakeReachHunt(FakeClient(people=[{"id": MEMBER, "firstName": "Sara", "company": name, "country": "AE"}]))
    for _ in range(2):
        press(db, x, rh, None)                            # search and add, then start the email search
    rh.client.lead_row = {**rh.client.lead_row, "foundEmail": "sara@cargo-mail.example", "emailStatus": "valid"}
    press(db, x, rh, None)
    row = lookup(db, x.oid)
    assert row["status"] == "found" and "domain was not checked" in row["reason"] + (row["detail"] or "")
    assert draft_of(db, x.oid)["recipient"] == "sara@cargo-mail.example"


def test_company_names_match_only_when_they_are_the_same_name():
    assert same_company_name("Alcargo Service and Clearance L.L.C.", "alcargo Service & Clearance")
    assert same_company_name("ALCARGO SERVICE & CLEARANCE FZE", "alcargo Service & Clearance")
    assert not same_company_name("Alcargo gati", "alcargo Service & Clearance")
    assert not same_company_name(None, "alcargo")
