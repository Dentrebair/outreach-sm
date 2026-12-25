"""D-063 (L3): the connection request, the first message on acceptance, and the email only when LinkedIn gets no answer.

One approval covers the note, the first message and the email; on the LinkedIn route it may come before the address is
known. The request goes through a one-person ReachHunt campaign that is read back before it starts. Accepted at any time
before the 24-hour wait ends (D-104): the first message goes at once. No acceptance, or no reply to the message, in 24 hours: the
address is found (ReachHunt's paid search waits until then) and the approved email goes through the normal sender.

People, companies and texts are synthetic fixtures; ReachHunt is a fake, the mailbox is `FakeTransport`, and nothing
leaves this machine.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from dentrebair.engine import drafts as dr
from dentrebair.engine.email_lookup import run_lookups
from dentrebair.engine.linkedin_send import campaign_problem, replied_on_linkedin, run_outreach, targets_problem
from dentrebair.engine.sending import EngineSender
from dentrebair.execution.suppression import suppress
from tests.conftest import make_settings
from tests.helpers import FakeTransport, make_rt
from tests.test_engine_email_lookup import SARA_ONLY, FakeReachHunt
from tests.test_engine_linkedin import ActivityClient, chosen  # noqa: F401
from tests.test_engine_linkedin_texts import MESSAGE, NOTE, planned, run_texts  # noqa: F401
from tests.engine_kit import DOMAIN, FakeVerifier, draft_of, outreach  # noqa: F401
from tests.engine_kit import work  # noqa: F401
from tests.test_engine_sending import ready_mailboxes

pytestmark = pytest.mark.critical

MONDAY_10_DUBAI = dt.datetime(2026, 12, 14, 6, 0, tzinfo=dt.timezone.utc)      # 10:00 in Dubai (UTC+4)
SARA_EMAIL = f"sara.haddad@{DOMAIN}"


class CampaignClient(ActivityClient):
    """The fake ReachHunt, with campaigns and conversations. `keep_note=False` drops the note as ReachHunt's older
    `sequence` format did (seen 2026-12-10)."""

    def __init__(self, *, keep_note=True, audience=1, **kw):
        super().__init__(**kw)
        self.keep_note, self.audience = keep_note, audience
        self.campaigns: dict[str, dict] = {}
        self.target: dict = {}
        self.inbox: list[dict] = []          # newest first, as ReachHunt returns them
        self.sent: list[tuple] = []

    def create_connect_campaign(self, name, account_id, list_id, lead_id, note, withdraw_after_days, message=None):
        cid = f"camp-{len(self.campaigns) + 1}"
        self.calls.append(("create_campaign", name, account_id, list_id, lead_id, note, withdraw_after_days))
        self.message = message
        wf = [{"id": "connect", "type": "connect", "note": note if self.keep_note else None}]
        if message is not None:                       # as read back live 2026-12-11
            wf.append({"id": "accepted", "type": "condition", "condition": "invite_accepted", "delayType": "wait_until",
                       "withinDays": 0, "no": [], "yes": [{"id": "dm1", "type": "message",
                                                           "step": {"id": "dm1", "type": "message", "variants": [message]}}]})
        self.campaigns[cid] = {"id": cid, "status": "draft",
                               "workflow": wf,
                               "audience": [{"mode": "include", "count": 0, "total": 0, "leadListId": list_id,
                                             "selection": {"mode": "include", "ids": [lead_id]}}]}
        return {"id": cid}

    def campaign(self, cid):
        return self.campaigns[cid]

    def send_any_time(self, cid, timezone="UTC", now=None):
        self.calls.append(("send_any_time", cid))

    def start_campaign(self, cid):
        self.calls.append(("start_campaign", cid))
        self.campaigns[cid]["status"] = "running"
        self.target = {"prospectId": "lead-1", "status": "pending", "inviteState": None, "invitedAt": None,
                       "conversationId": None, "error": None, "failedAt": None}
        self.extra = [{"prospectId": f"lead-x{i}"} for i in range(self.audience - 1)]
        return {}

    def delete_campaigns(self, ids):
        self.calls.append(("delete_campaigns", tuple(ids)))
        for i in ids:
            self.campaigns.pop(i, None)
        return len(ids)

    def campaign_targets(self, cid):
        return ([self.target] if self.target else []) + getattr(self, "extra", [])

    def conversation_for(self, lead_id, account_id):
        return {"conversationId": "conv-1"}

    def send_message(self, conv, account_id, text):
        self.sent.append((conv, account_id, text))
        self.inbox.insert(0, {"messageId": f"m{len(self.sent)}", "fromMe": True, "text": text, "createdAt": None})
        return {"messageId": f"m{len(self.sent)}"}

    def messages(self, conv, account_id, limit=50):
        """ReachHunt sends the campaign's first message once the request is accepted (if the campaign still runs)."""
        running = any(c.get("status") == "running" for c in self.campaigns.values())
        if (running and str(self.target.get("inviteState") or "").lower() in ("accepted", "connected")
                and getattr(self, "message", None) and not any(m["fromMe"] for m in self.inbox)):
            self.rh_sent = getattr(self, "rh_sent", 0) + 1
            self.inbox.insert(0, {"messageId": "rh-1", "fromMe": True, "text": self.message, "createdAt": None})
        return list(self.inbox)


class AccountReachHunt(FakeReachHunt):
    def account_id(self):
        return "acct-1"


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def li(db, oid):
    return db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s", (oid,))


def go(w, now):
    return run_outreach(w.db, w.x.rt.cfg, w.rh, w.s, now=now)


def build(db, policy, x, *, live=True, keep_note=True, approve=True):
    transport = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=live), policy, transport=transport)
    ready_mailboxes(rt)
    db.run("UPDATE engine_contacts SET is_mock=false")   # stand-ins for real people; FakeTransport sends nothing anywhere
    if approve:                                          # the LinkedIn DM and the email are approved separately
        dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    rh = AccountReachHunt(CampaignClient(keep_note=keep_note))
    rh.client.imported = True                            # Sara was added to the lead list by the LinkedIn check (L1)
    return SimpleNamespace(x=x, db=db, rt=rt, t=transport, rh=rh, s=EngineSender(rt, x.rt.cfg, verifier=FakeVerifier()))


@pytest.fixture
def written(db, planned):
    """Sara on the LinkedIn route, her note and first message written; no address for her yet."""
    run_texts(db, planned)
    d = draft_of(db, planned.oid)
    assert (d["linkedin_note"], d["recipient"]) == (NOTE, None)
    return planned


@pytest.fixture
def w(db, policy, written):
    return build(db, policy, written)


def invited(w, at=MONDAY_10_DUBAI):
    """The request handed to ReachHunt and reported sent at `at`."""
    go(w, at)
    w.rh.client.target.update(invitedAt=iso(at), inviteState="pending", conversationId="conv-1")
    go(w, at + dt.timedelta(minutes=5))
    assert li(w.db, w.x.oid)["state"] == "invited"


# ---------------------------------------------------------------- approval before the address is known
def test_a_linkedin_route_draft_is_approved_without_an_address(db, w):
    d = draft_of(db, w.x.oid)
    ap = dr.active_approval(db, w.x.did)
    assert d["status"] == "approved" and d["recipient"] is None and d["recipient_bound"] is False
    assert ap["content_hash"] == dr.email_hash(d) and d["content_hash"] == dr.draft_hash(d)
    assert db.one("SELECT details FROM audit_log WHERE action='engine:draft_approved' ORDER BY at DESC LIMIT 1"
                  )["details"]["recipient_found_later"] is True


def test_an_email_route_draft_still_needs_an_address(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY)
    assert draft_of(db, x.oid)["recipient"] is None
    with pytest.raises(dr.DraftError, match="no recipient"):
        dr.approve(db, x.rt.cfg, str(draft_of(db, x.oid)["id"]), actor="operator")


def test_an_address_typed_after_approval_needs_a_new_approval(db, w):
    dr.set_recipient(db, w.x.rt.cfg, w.x.did, email=SARA_EMAIL, actor="operator")
    d = draft_of(db, w.x.oid)
    assert dr.active_approval(db, w.x.did) is None and d["recipient_bound"] is True and d["status"] != "approved"


# ---------------------------------------------------------------- the connection request
def test_nothing_goes_to_linkedin_while_live_sending_is_off(db, policy, written):
    w = build(db, policy, written, live=False)
    go(w, MONDAY_10_DUBAI)
    r = li(db, w.x.oid)
    assert r["state"] == "planned" and "live sending is off" in r["waiting_for"]
    assert not [c for c in w.rh.client.calls if c[0] == "create_campaign"]


def test_nothing_goes_before_approval(db, policy, written):
    w = build(db, policy, written, approve=False)
    go(w, MONDAY_10_DUBAI)
    assert "your approval of the LinkedIn note" in li(db, w.x.oid)["waiting_for"] and not w.rh.client.campaigns


def test_the_request_goes_with_the_approved_note_to_one_person(db, w):
    s = go(w, MONDAY_10_DUBAI)
    create = next(c for c in w.rh.client.calls if c[0] == "create_campaign")
    assert create[2:] == ("acct-1", "list-enrich", "lead-1", NOTE, 21) and len(create[1]) <= 60
    assert ("start_campaign", "camp-1") in w.rh.client.calls and s["requests"] == 1
    calls = [c[0] for c in w.rh.client.calls]
    assert calls.index("send_any_time") < calls.index("start_campaign")      # D-084: any day, any hour, before it starts
    r = li(db, w.x.oid)
    assert (r["state"], r["rh_campaign_id"]) == ("inviting", "camp-1") and r["inviting_at"] == MONDAY_10_DUBAI


def test_a_campaign_that_lost_the_note_is_deleted_and_the_email_path_starts(db, policy, written):
    w = build(db, policy, written, keep_note=False)
    go(w, MONDAY_10_DUBAI)
    assert ("delete_campaigns", ("camp-1",)) in w.rh.client.calls
    assert not any(c[0] == "start_campaign" for c in w.rh.client.calls)
    r = li(db, w.x.oid)
    assert r["state"] == "emailing" and r["rh_campaign_id"] is None


def test_campaign_read_back_rules():
    good = {"workflow": [{"type": "connect", "note": NOTE}],
            "audience": [{"mode": "include", "count": 0, "leadListId": "L", "selection": {"mode": "include", "ids": ["lead-1"]}}]}
    assert campaign_problem(good, NOTE, "L", "lead-1") is None
    held = {"type": "condition", "condition": "invite_accepted", "delayType": "wait_until", "no": [],
            "yes": [{"type": "message", "step": {"variants": [MESSAGE]}}]}
    two = {**good, "workflow": [{"type": "connect", "note": NOTE}, held]}
    assert campaign_problem(two, NOTE, "L", "lead-1", MESSAGE) is None
    assert "not the approved text" in campaign_problem(two, NOTE, "L", "lead-1", MESSAGE + " ")
    assert "until the request is accepted" in campaign_problem(
        {**two, "workflow": [{"type": "connect", "note": NOTE}, {**held, "delayType": "within"}]}, NOTE, "L", "lead-1", MESSAGE)
    assert "not the approved text" in campaign_problem(
        {**two, "workflow": [{"type": "connect", "note": NOTE}, {**held, "no": [{"type": "message"}]}]}, NOTE, "L", "lead-1", MESSAGE)
    assert "steps" in campaign_problem(good, NOTE, "L", "lead-1", MESSAGE)
    assert "note" in campaign_problem({**good, "workflow": [{"type": "connect", "note": NOTE + " "}]}, NOTE, "L", "lead-1")
    assert "steps" in campaign_problem({**good, "workflow": [{"type": "connect", "note": NOTE}, {"type": "message"}]}, NOTE, "L", "lead-1")
    assert "one person" in campaign_problem({**good, "audience": [{"mode": "include", "leadListId": "L",
                                                                   "selection": {"mode": "filter"}}]}, NOTE, "L", "lead-1")
    assert "one person" in campaign_problem(good, NOTE, "L", "lead-2")
    assert "lead list" in campaign_problem(good, NOTE, "M", "lead-1")
    assert targets_problem([], "lead-1") is None and targets_problem([{"prospectId": "lead-1"}], "lead-1") is None
    assert "2 people" in targets_problem([{"prospectId": "lead-1"}, {"prospectId": "lead-2"}], "lead-1")


def test_a_started_campaign_with_anyone_else_in_it_is_deleted(db, policy, written):
    w = build(db, policy, written)
    w.rh.client.audience = 2
    go(w, MONDAY_10_DUBAI)
    assert ("delete_campaigns", ("camp-1",)) in w.rh.client.calls and li(db, w.x.oid)["state"] == "emailing"


def test_requests_wait_only_for_the_daily_limit(db, w):
    w.x.rt.cfg.linkedin.send.max_requests_per_day = 0
    go(w, MONDAY_10_DUBAI)
    assert "connection requests are used" in li(db, w.x.oid)["waiting_for"] and not w.rh.client.campaigns


def test_a_request_goes_at_any_hour(db, w):
    """D-080: Send sends the connection request at once, even at midnight in the prospect's country."""
    go(w, dt.datetime(2026, 12, 14, 20, 0, tzinfo=dt.timezone.utc))            # midnight in Dubai
    assert li(db, w.x.oid)["state"] == "inviting" and w.rh.client.campaigns


# ---------------------------------------------------------------- accepted: the first message at once
def test_accepted_within_the_wait_sends_the_first_message_at_once_at_any_hour(db, w):
    invited(w)
    r = li(db, w.x.oid)
    assert r["accept_due_at"] == MONDAY_10_DUBAI + dt.timedelta(hours=24)
    w.rh.client.target["inviteState"] = "accepted"
    late = MONDAY_10_DUBAI + dt.timedelta(hours=23, minutes=59)
    go(w, late)
    assert w.rh.client.sent == [] and w.rh.client.rh_sent == 1                 # ReachHunt's campaign sent it, not the app
    r = li(db, w.x.oid)
    assert r["state"] == "messaged" and r["reply_due_at"] == late + dt.timedelta(hours=24)
    go(w, late + dt.timedelta(minutes=5))
    assert w.rh.client.sent == [] and w.rh.client.rh_sent == 1                 # never twice


def test_the_first_message_is_not_sent_twice_after_an_unconfirmed_hand_over(db, w):
    invited(w)
    w.rh.client.target["inviteState"] = "accepted"
    w.rh.client.inbox.insert(0, {"messageId": "m0", "fromMe": True, "text": MESSAGE, "createdAt": iso(MONDAY_10_DUBAI)})
    db.run("UPDATE engine_linkedin_outreach SET state='accepted', message_attempt_at=now(), conversation_id='conv-1'")
    go(w, MONDAY_10_DUBAI + dt.timedelta(minutes=10))
    assert w.rh.client.sent == [] and li(db, w.x.oid)["state"] == "messaged"


def test_the_linkedin_texts_cannot_change_once_the_request_has_gone(db, w):
    invited(w)
    d = draft_of(db, w.x.oid)
    with pytest.raises(dr.DraftError, match="cannot change now"):
        dr.edit(db, w.x.rt.cfg, w.x.did, subject=d["subject"], body=d["body"], actor="operator",
                linkedin_message=MESSAGE.replace("same day", "same afternoon"))
    from dentrebair.engine.linkedin_texts import queue_texts
    with pytest.raises(dr.DraftError, match="cannot be regenerated"):
        queue_texts(db, w.x.did, actor="operator", again=True)
    dr.edit(db, w.x.rt.cfg, w.x.did, subject=d["subject"] + " again", body=d["body"], actor="operator")   # the email can


def test_rejecting_the_linkedin_dm_after_the_request_stops_the_campaign(db, w):
    invited(w)
    dr.reject_part(db, w.x.rt.cfg, w.x.did, "linkedin", actor="operator", reason="wrong tone")
    w.rh.client.target["inviteState"] = "accepted"
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=1))
    assert ("delete_campaigns", ("camp-1",)) in w.rh.client.calls
    r = li(db, w.x.oid)
    assert r["state"] == "emailing" and r["rh_campaign_id"] is None and getattr(w.rh.client, "rh_sent", 0) == 0


def test_a_reply_on_linkedin_ends_the_email_path(db, w):
    invited(w)
    w.rh.client.target["inviteState"] = "accepted"
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=1))
    w.rh.client.inbox.insert(0, {"messageId": "r1", "fromMe": False, "text": "Interesting, tell me more",
                                 "createdAt": iso(MONDAY_10_DUBAI + dt.timedelta(hours=2))})
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=2, minutes=5))
    r = li(db, w.x.oid)
    assert r["state"] == "replied" and replied_on_linkedin(db, str(r["contact_id"]))
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=9))
    assert li(db, w.x.oid)["state"] == "replied" and w.t.calls == []


# ---------------------------------------------------------------- no answer: find the address, send the email
def test_not_accepted_in_24_hours_finds_the_address_and_sends_the_approved_email(db, w):
    invited(w)
    ap = dr.active_approval(db, w.x.did)
    assert not replied_on_linkedin(db, str(li(db, w.x.oid)["contact_id"]))       # D-080: the search is not held
    due = MONDAY_10_DUBAI + dt.timedelta(hours=24)
    go(w, due - dt.timedelta(minutes=1))                                          # D-104: no paid lookup before 24 hours
    assert db.one("SELECT count(*) AS n FROM engine_email_lookups WHERE opportunity_id=%s", (w.x.oid,))["n"] == 0
    go(w, due)
    r = li(db, w.x.oid)
    assert r["state"] == "emailing" and not replied_on_linkedin(db, str(r["contact_id"]))
    lk = db.one("SELECT * FROM engine_email_lookups WHERE contact_id=%s", (r["contact_id"],))
    assert lk["status"] == "queued" and "LinkedIn got no answer" in lk["reason"]
    w.rh.client.lead_row.update(foundEmail=SARA_EMAIL, emailStatus="valid")
    run_lookups(db, w.x.rt.cfg, w.rh)
    run_lookups(db, w.x.rt.cfg, w.rh)
    d = draft_of(db, w.x.oid)
    assert d["recipient"] == SARA_EMAIL and d["version"] == draft_of(db, w.x.oid)["version"]
    assert str(dr.active_approval(db, w.x.did)["id"]) == str(ap["id"])        # the same approval, no new version
    s = go(w, due + dt.timedelta(minutes=10))
    assert s["emailed"] == 1 and len(w.t.calls) == 1 and w.t.calls[0][1]["to"] == SARA_EMAIL
    r = li(db, w.x.oid)
    assert r["state"] == "emailed" and draft_of(db, w.x.oid)["status"] == "sent"


def test_the_wait_chosen_on_the_controls_page_applies_to_a_request_already_sent(db, w):
    """D-105: 4 hours chosen after the request went: the email path starts 4 hours after it was sent."""
    invited(w)
    w.rt.repo.set_control("email_after_linkedin", {"hours": 4}, "operator")
    due = MONDAY_10_DUBAI + dt.timedelta(hours=4)
    go(w, due - dt.timedelta(minutes=1))
    assert li(db, w.x.oid)["state"] == "invited"
    go(w, due)
    r = li(db, w.x.oid)
    assert r["state"] == "emailing"


def test_a_found_address_off_the_company_domain_is_not_used(db, w):
    invited(w)
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=24))
    w.rh.client.lead_row.update(foundEmail="sara.haddad@gmail.example", emailStatus="valid")
    run_lookups(db, w.x.rt.cfg, w.rh)
    run_lookups(db, w.x.rt.cfg, w.rh)
    assert draft_of(db, w.x.oid)["recipient"] is None
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=24, minutes=10))
    assert li(db, w.x.oid)["state"] == "no_address" and w.t.calls == []


def test_no_reply_to_the_first_message_in_24_hours_sends_the_email(db, w):
    db.run("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at) "
           "SELECT contact_id, %s, 'VALID', 'pattern', 'fake', now() FROM engine_drafts WHERE id=%s", (SARA_EMAIL, w.x.did))
    em = db.one("SELECT id FROM engine_contact_emails WHERE email=%s", (SARA_EMAIL,))
    assert dr.use_found_email(db, w.x.rt.cfg, w.x.oid, str(draft_of(db, w.x.oid)["contact_id"]), str(em["id"]), SARA_EMAIL,
                              actor="test")
    invited(w)
    w.rh.client.target["inviteState"] = "accepted"
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=1))
    assert li(db, w.x.oid)["state"] == "messaged" and w.t.calls == []
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=26))
    assert li(db, w.x.oid)["state"] == "emailed" and len(w.t.calls) == 1


def _found_address(db, w):
    db.run("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at) "
           "SELECT contact_id, %s, 'VALID', 'pattern', 'fake', now() FROM engine_drafts WHERE id=%s", (SARA_EMAIL, w.x.did))
    em = db.one("SELECT id FROM engine_contact_emails WHERE email=%s", (SARA_EMAIL,))
    dr.use_found_email(db, w.x.rt.cfg, w.x.oid, str(draft_of(db, w.x.oid)["contact_id"]), str(em["id"]), SARA_EMAIL, actor="test")


def test_the_email_goes_as_soon_as_it_is_due_any_hour_any_day(db, w):
    """D-071: no working-hours or weekend rule for the email."""
    invited(w, at=dt.datetime(2026, 12, 18, 13, 0, tzinfo=dt.timezone.utc))      # Friday 17:00 Dubai; due 21:00
    _found_address(db, w)
    go(w, dt.datetime(2026, 12, 19, 20, 0, tzinfo=dt.timezone.utc))               # Sunday 00:00 Dubai
    assert li(db, w.x.oid)["state"] == "emailed" and len(w.t.calls) == 1


@pytest.mark.parametrize("by", ["profile", "domain"])
def test_a_suppressed_person_gets_nothing(db, w, by):
    if by == "profile":
        suppress(db, reason="opt-out", source="test", linkedin_url=li(db, w.x.oid)["profile_url"])
    else:
        suppress(db, reason="opt-out", source="test", domain=DOMAIN)
    go(w, MONDAY_10_DUBAI)
    assert li(db, w.x.oid)["state"] == "withdrawn" and not w.rh.client.campaigns


def test_the_approved_draft_itself_refuses_an_address_off_the_domain_or_unrated(db, w):
    """The second guard, in the draft: whatever finds an address, an approval made without one only takes an address
    rated valid on the company's own domain."""
    cid = str(draft_of(db, w.x.oid)["contact_id"])
    for email, status in (("sara@elsewhere.example", "VALID"), (SARA_EMAIL, "ACCEPT_ALL")):
        db.run("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at) "
               "VALUES (%s,%s,%s,'pattern','fake',now()) ON CONFLICT (contact_id, email) DO UPDATE SET status=EXCLUDED.status",
               (cid, email, status))
        em = db.one("SELECT id FROM engine_contact_emails WHERE contact_id=%s AND email=%s", (cid, email))
        assert dr.use_found_email(db, w.x.rt.cfg, w.x.oid, cid, str(em["id"]), email, actor="test") is False
    d = draft_of(db, w.x.oid)
    assert d["recipient"] is None and d["status"] == "approved" and dr.active_approval(db, w.x.did) is not None


# ---------------------------------------------------------------- D-111: one request per person
def _same_person_in_another_list(db, x, state="invited"):
    """The same company and person in a second uploaded list, whose request already went (SQL copies, FIXTURE)."""
    with db.tx() as c:
        c.execute("CREATE TEMP TABLE k2 ON COMMIT DROP AS SELECT * FROM engine_research_campaigns "
                  "WHERE id=(SELECT campaign_id FROM engine_opportunities WHERE id=%s)", (x.oid,))
        c.execute("UPDATE k2 SET id=gen_random_uuid(), name='Upload Dentrebair_first_list.xlsx 2026-12-13'")
        kid = c.execute("INSERT INTO engine_research_campaigns SELECT * FROM k2 RETURNING id").fetchone()["id"]
        c.execute("CREATE TEMP TABLE o2 ON COMMIT DROP AS SELECT * FROM engine_opportunities WHERE id=%s", (x.oid,))
        c.execute("UPDATE o2 SET id=gen_random_uuid(), campaign_id=%s", (kid,))
        oid = c.execute("INSERT INTO engine_opportunities SELECT * FROM o2 RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO engine_linkedin_outreach(opportunity_id, contact_id, state, route, lead_id, rh_campaign_id, inviting_at) "
                  "SELECT %s, contact_id, %s, 'linkedin', lead_id, 'camp-other', now() FROM engine_linkedin_outreach "
                  "WHERE opportunity_id=%s", (oid, state, x.oid))


def test_a_person_already_invited_from_another_list_gets_no_second_request(db, w):
    _same_person_in_another_list(db, w.x)
    go(w, MONDAY_10_DUBAI)
    assert not any(c[0] in ("create_campaign", "start_campaign") for c in w.rh.client.calls)
    r = li(db, w.x.oid)
    assert r["state"] == "withdrawn" and r["waiting_for"] == "Already contacted on LinkedIn from your list first list, so not sent again"


def test_a_person_reachhunt_filters_out_is_stopped_not_retried(db, w):
    from dentrebair.integrations.reachhunt.client import ReachHuntError

    def refuse(cid):
        raise ReachHuntError(200, "All 1 leads were filtered out by this campaign's exclusion settings")
    w.rh.client.start_campaign = refuse
    go(w, MONDAY_10_DUBAI)
    r = li(db, w.x.oid)
    assert r["state"] == "withdrawn" and r["rh_campaign_id"] is None and "camp-1" not in w.rh.client.campaigns
    assert r["waiting_for"] == "Already in another ReachHunt campaign, so not sent again"
    go(w, MONDAY_10_DUBAI + dt.timedelta(minutes=5))
    assert sum(c[0] == "create_campaign" for c in w.rh.client.calls) == 1          # no new campaign every run


def test_a_campaign_that_started_on_an_earlier_run_is_kept(db, w):
    """The run stopped after the start: the next run keeps that campaign instead of deleting it and asking again."""
    w.rh.client.campaigns["camp-9"] = {"id": "camp-9", "status": "running"}
    w.rh.client.target = {"prospectId": "lead-1", "status": "pending", "nextActionAt": None}
    db.run("UPDATE engine_linkedin_outreach SET rh_campaign_id='camp-9' WHERE opportunity_id=%s", (w.x.oid,))
    go(w, MONDAY_10_DUBAI)
    assert not any(c[0] in ("create_campaign", "delete_campaigns") for c in w.rh.client.calls)
    assert li(db, w.x.oid)["state"] == "inviting"


def test_an_unexpected_error_is_said_in_plain_words(db, w):
    def boom(*a, **k):
        raise RuntimeError("ReachHunt 400: Campaign name too long")
    w.rh.client.create_connect_campaign = boom
    go(w, MONDAY_10_DUBAI)
    assert li(db, w.x.oid)["waiting_for"] == "ReachHunt: Campaign name too long."


def test_requests_go_one_by_one_10_to_17_minutes_apart(db, w):
    """D-133: a request waits until a random 10 to 17 minutes have passed since the last one went, then goes."""
    import uuid
    from dentrebair.engine.linkedin_send import QUEUED, request_gap
    gaps = {request_gap(w.x.rt.cfg, str(uuid.uuid4())) for _ in range(40)}
    assert all(dt.timedelta(minutes=10) <= g <= dt.timedelta(minutes=17) for g in gaps) and len(gaps) > 30   # never one beat
    _same_person_in_another_list(db, w.x, state="withdrawn")           # an earlier request, 5 minutes ago
    last = MONDAY_10_DUBAI - dt.timedelta(minutes=5)
    db.run("UPDATE engine_linkedin_outreach SET inviting_at=%s WHERE rh_campaign_id='camp-other'", (last,))
    gap = request_gap(w.x.rt.cfg, str(li(db, w.x.oid)["id"]))
    go(w, MONDAY_10_DUBAI)
    r = li(db, w.x.oid)
    assert r["state"] == "planned" and r["waiting_for"].startswith(QUEUED) and f"{last + gap:%H:%M} UTC" in r["waiting_for"]
    assert not any(c[0] == "create_campaign" for c in w.rh.client.calls)
    go(w, last + gap - dt.timedelta(seconds=30))
    assert li(db, w.x.oid)["state"] == "planned"
    go(w, last + gap + dt.timedelta(seconds=1))
    assert li(db, w.x.oid)["state"] == "inviting"


def test_a_request_sent_by_another_caller_meanwhile_is_not_sent_again(db, w, monkeypatch):
    """D-144: the list of prospects is read before the request lock; the row is read again under it, so the worker's
    LinkedIn lane and a Send button pressed at the same moment never send two requests."""
    from contextlib import contextmanager
    from dentrebair.engine import linkedin_send

    @contextmanager
    def meanwhile(db_):
        db_.run("UPDATE engine_linkedin_outreach SET state='inviting', rh_campaign_id='camp-other' WHERE opportunity_id=%s",
                (w.x.oid,))
        yield

    monkeypatch.setattr(linkedin_send, "_one_request_at_a_time", meanwhile)
    s = go(w, MONDAY_10_DUBAI)
    assert s["requests"] == 0 and not any(c[0] == "create_campaign" for c in w.rh.client.calls)
    assert li(db, w.x.oid)["rh_campaign_id"] == "camp-other"
