"""Phase 5b acceptance tests: sending approved engine drafts, reconciliation, replies and outcomes (FR-11, FR-13, D-002,
D-027, D-053).

Companies, people and addresses are synthetic fixtures. The mailbox is `FakeTransport` (tests/helpers.py), a simulated
Hostinger mailbox: nothing leaves this machine. The mail-server check is the fake verifier from the Phase 5 tests.
"""
from __future__ import annotations

import datetime as dt
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.config import ROOT
from dentrebair.engine import drafts as dr
from dentrebair.engine.enums import DraftStatus, Outcome
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.sending import EngineSender, SendError, events_for, mark_sent_elsewhere, record_outcome, suggested_outcome
from dentrebair.execution.mailboxes import authorise_mailbox, sending_day, sync_mailboxes
from dentrebair.execution.monitor import MailboxMonitor
from dentrebair.execution.suppression import is_suppressed, suppress
from dentrebair.integrations.hostinger.transport import InboundMessage
from dentrebair.persistence.db import J
from tests.conftest import make_settings
from tests.helpers import FakeTransport, make_rt
from tests.engine_kit import BODY_L1, DOMAIN, SUBJECT, FakeVerifier, draft_of, drafted, opp_row, outreach  # noqa: F401

pytestmark = pytest.mark.critical

RECIPIENT = f"s.haddad@{DOMAIN}"


def ready_mailboxes(rt):
    sync_mailboxes(rt)
    for mb in rt.db.all("SELECT id FROM mailboxes"):
        authorise_mailbox(rt.db, str(mb["id"]), "test-operator")
        rt.db.run("UPDATE mailboxes SET provider_ref='AC' || key, health='{\"ok\": true}', last_health_check_at=now() WHERE id=%s",
                  (mb["id"],))


def build(db, policy, drafted, *, live=True, verifier=None, llm=None, approve=True):
    x = drafted
    transport = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=live), policy, transport=transport, llm=llm)
    ready_mailboxes(rt)
    db.run("UPDATE engine_contacts SET is_mock=false")   # stand-ins for real people; FakeTransport sends nothing anywhere
    if approve:
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    v = verifier if verifier is not None else FakeVerifier()
    return SimpleNamespace(x=x, rt=rt, t=transport, v=v, s=EngineSender(rt, x.rt.cfg, verifier=v), db=db)


@pytest.fixture
def w(db, policy, drafted):
    return build(db, policy, drafted)


def send(w, *, ack=False, send_hash=None):
    p = w.s.preview(w.x.did, jurisdiction_ack=ack)
    return w.s.send(w.x.did, mailbox_id=str(p.mailbox["id"]), send_hash=send_hash or p.send_hash, jurisdiction_ack=ack, actor="operator")


def failed(rep):
    return {c.name for c in rep.failed_checks}


def outbox(db, did):
    return db.all("SELECT * FROM outbox WHERE engine_draft_id=%s ORDER BY created_at", (did,))


def today():
    return sending_day(make_settings().sending_timezone)


def counter(db, mailbox_id, dry=False):
    row = db.one("SELECT sent_count FROM mailbox_daily_counters WHERE mailbox_id=%s AND day=%s AND dry_run=%s",
                 (mailbox_id, today(), dry))
    return row["sent_count"] if row else 0


# ================================================================ schema
def test_sql_check_lists_match_enums(db):
    from tests.engine_kit import check_values  # noqa: F401
    assert check_values(db, "engine_outcomes_outcome_check") == {o.value for o in Outcome}
    assert check_values(db, "engine_drafts_status_check") == {s.value for s in DraftStatus}
    sql = (ROOT / "migrations" / "018_engine_sending.sql").read_text()
    assert "LIVE" not in sql.upper().replace("DELIVER", "")             # the migration adds no sending switch


def test_an_outbox_row_belongs_to_at_most_one_pipeline(db, w):
    """Never both a legacy message and an engine draft. D-090: none is allowed, for a sent email whose company was
    deleted (it keeps its record, detached)."""
    rule = db.one("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname='outbox_one_source'")["d"]
    assert rule == "CHECK ((num_nonnulls(message_id, engine_draft_id) <= 1))"


# ================================================================ preview and binding
def test_preview_shows_the_whole_email_and_its_hash_is_stable(w):
    p = w.s.preview(w.x.did)
    assert p.recipient == RECIPIENT and p.subject == SUBJECT and p.mailbox["key"] == "deepak"     # first in rotation
    assert BODY_L1 in p.text and "Deepak" in p.text and "1 Test Street, Bengaluru" in p.text and "unsubscribe" in p.text
    assert p.send_hash == w.s.preview(w.x.did).send_hash and not p.dry_run
    assert {c.name for c in p.checks if not c.passed} == set()


def test_an_email_that_changed_after_the_preview_is_refused(w):
    p = w.s.preview(w.x.did)
    w.db.run("UPDATE mailboxes SET signature='Someone else' WHERE id=%s", (p.mailbox["id"],))
    rep = w.s.send(w.x.did, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, actor="operator")
    assert rep.status == "BLOCKED" and failed(rep) == {"content_matches_preview"} and w.t.calls == []


def test_tampered_draft_after_approval_is_refused(w):
    w.db.run("UPDATE engine_drafts SET body=body || ' Extra.' WHERE id=%s", (w.x.did,))
    rep = send(w)
    assert rep.status == "BLOCKED" and "draft_approved" in failed(rep) and w.t.calls == []


def test_a_claim_withdrawn_after_approval_stops_the_send(w):
    w.db.run("UPDATE engine_claims SET contradicted=true WHERE company_id=%s", (w.x.co,))
    rep = send(w)
    assert "draft_still_passes" in failed(rep) and "claims no longer approved" in rep.detail and w.t.calls == []


def test_limits_are_counted_again_inside_the_reservation(w, monkeypatch):
    """Two sends racing past the checks: the locked re-count stops the one over the limit."""
    p = w.s.preview(w.x.did)
    passing = [c for c in p.checks]
    monkeypatch.setattr(w.s, "checks", lambda *a, **k: passing)
    w.db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,false,20)", (p.mailbox["id"], today()))
    rep = w.s.send(w.x.did, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, actor="operator")
    assert rep.status == "LIMIT_REACHED" and w.t.calls == [] and outbox(w.db, w.x.did) == []


def test_a_person_is_only_written_to_from_their_mailbox(w):
    info = w.db.one("SELECT id FROM mailboxes WHERE key='info'")["id"]
    w.db.run("UPDATE engine_contacts SET mailbox_id=%s WHERE id=(SELECT contact_id FROM engine_drafts WHERE id=%s)", (info, w.x.did))
    p = w.s.preview(w.x.did)
    assert p.mailbox["key"] == "info"
    deepak = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    rep = w.s.send(w.x.did, mailbox_id=str(deepak), send_hash=p.send_hash, actor="operator")
    assert rep.status == "BLOCKED" and "written to from info@" in rep.detail and w.t.calls == []


def test_an_unapproved_draft_is_not_sent(db, policy, drafted):
    w = build(db, policy, drafted, approve=False)
    rep = send(w)
    assert {"draft_approved", "opportunity_approved"} <= failed(rep) and w.t.calls == []


# ================================================================ dry run and live
def test_dry_run_records_and_calls_nothing(db, policy, drafted):
    w = build(db, policy, drafted, live=False)
    assert w.s.preview(w.x.did).dry_run
    rep = send(w)
    assert rep.status == "DRY_RUN_RECORDED" and w.t.calls == [] and w.v.calls == []
    assert opp_row(db, w.x.oid)["state"] == "approved" and draft_of(db, w.x.oid)["status"] == "approved"
    assert [o["status"] for o in outbox(db, w.x.did)] == ["DRY_RUN_RECORDED"]
    again = send(w)
    assert again.status == "BLOCKED" and "not_duplicate" in failed(again)


def test_live_send_goes_out_exactly_once_and_moves_the_opportunity_to_sent(w):
    rep = send(w)
    assert rep.status == "SENT", rep.detail
    assert len(w.t.calls) == 1
    ref, payload = w.t.calls[0]
    assert ref == "ACdeepak" and payload["to"] == RECIPIENT and payload["subject"] == SUBJECT and "unsubscribe" in payload["text"]
    assert any(a["cid"] for a in payload.get("attachments", [])) or "signature_logo" not in payload
    d = draft_of(w.db, w.x.oid)
    assert (d["status"], d["sent_via"]) == ("sent", "hostinger") and opp_row(w.db, w.x.oid)["state"] == "sent"
    assert w.db.one("SELECT status FROM engine_draft_approvals WHERE draft_id=%s", (w.x.did,))["status"] == "consumed"
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    assert counter(w.db, mb) == 1
    assert w.db.one("SELECT mailbox_id FROM engine_contacts WHERE id=%s", (d["contact_id"],))["mailbox_id"] == mb
    assert send(w).status == "BLOCKED" and len(w.t.calls) == 1
    with pytest.raises(dr.DraftError, match="sent"):
        dr.edit(w.db, w.x.rt.cfg, w.x.did, subject=SUBJECT, body=BODY_L1.replace("Glad", "Happy"), actor="operator")
    with pytest.raises(dr.DraftError, match="sent"):
        dr.reject(w.db, w.x.did, actor="operator", reason="x")
    assert draft_of(w.db, w.x.oid)["status"] == "sent"


def test_the_person_keeps_their_mailbox_and_new_people_rotate(w):
    assert send(w).status == "SENT"
    d = draft_of(w.db, w.x.oid)
    assert w.s.mailbox_for({"contact_id": None})["key"] == "info"          # someone new: next in rotation
    assert w.s.mailbox_for(d)["key"] == "deepak"



def test_the_rotation_skips_a_mailbox_that_is_full_today(w):
    """D-125: follow-ups can fill one mailbox; a new person then goes from one with room left."""
    assert w.s.mailbox_for({"contact_id": None})["key"] == "deepak"         # next in rotation while it has room
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    w.db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,false,20)",
             (mb, today()))
    assert w.s.mailbox_for({"contact_id": None})["key"] == "info"
    w.db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) "
             "SELECT id, %s, false, 20 FROM mailboxes WHERE key<>'deepak'", (today(),))
    assert w.s.mailbox_for({"contact_id": None})["key"] == "deepak"         # all full: rotation order, send reports it

# ================================================================ refusals
def test_suppressed_address_or_domain_is_not_sent(w):
    suppress(w.db, reason="OPERATOR", source="test", domain=DOMAIN)
    rep = send(w)
    assert {"not_suppressed", "recipient_allowed"} <= failed(rep) and w.t.calls == []


def test_jurisdiction_block_and_review(w):
    w.db.run("UPDATE engine_companies SET country='DE' WHERE id=%s", (w.x.co,))
    assert "jurisdiction_requirements" in failed(send(w))
    w.db.run("UPDATE engine_companies SET country='FR' WHERE id=%s", (w.x.co,))
    rep = send(w)
    assert "jurisdiction_requirements" in failed(rep) and "tick the box" in rep.detail
    assert send(w, ack=True).status == "SENT"


def test_mailbox_global_and_campaign_limits(w):
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    w.db.run("UPDATE engine_contacts SET mailbox_id=%s WHERE id=(SELECT contact_id FROM engine_drafts WHERE id=%s)",
             (mb, w.x.did))                                                 # written to from deepak before
    w.db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,false,20)",
             (mb, today()))
    assert "sending_limits" in failed(send(w))
    w.db.run("DELETE FROM mailbox_daily_counters")
    w.s.cfg.sending.campaign_daily_limit = 0
    rep = send(w)
    assert "sending_limits" in failed(rep) and "campaign 0/0" in rep.detail and w.t.calls == []


def test_live_needs_health_and_no_emergency_stop(w):
    w.db.run("UPDATE mailboxes SET last_health_check_at=now() - interval '2 days'")
    assert "mailbox_ready" in failed(send(w))
    w.db.run("UPDATE mailboxes SET last_health_check_at=now()")
    w.rt.repo.set_control("emergency_stop", {"active": True}, "test")
    assert "controls_permit" in failed(send(w)) and w.t.calls == []


def test_a_fixture_contact_is_never_sent_live(w):
    w.db.run("UPDATE engine_contacts SET is_mock=true")
    assert "recipient_allowed" in failed(send(w)) and w.t.calls == []


def second_draft_at_the_same_company(db, x, recipient):
    """A copy of the opportunity and its approved draft, to another person at the same company (SQL copies, FIXTURE)."""
    with db.tx() as c:
        c.execute("CREATE TEMP TABLE o2 ON COMMIT DROP AS SELECT * FROM engine_opportunities WHERE id=%s", (x.oid,))
        c.execute("UPDATE o2 SET id=gen_random_uuid(), title='Opportunity 2 (FIXTURE)'")
        oid = c.execute("INSERT INTO engine_opportunities SELECT * FROM o2 RETURNING id").fetchone()["id"]
        d = c.execute("SELECT * FROM engine_drafts WHERE id=%s", (x.did,)).fetchone()
        h = dr.content_hash(recipient, d["subject"], d["body"])
        did = c.execute("INSERT INTO engine_drafts(opportunity_id, company_id, campaign_id, recipient, readiness, subject, body, claims, "
                        "arguments, content_hash, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'approved') RETURNING id",
                        (oid, d["company_id"], d["campaign_id"], recipient, d["readiness"], d["subject"], d["body"],
                         J(d["claims"]), J(d["arguments"]), h)).fetchone()["id"]
        c.execute("INSERT INTO engine_draft_approvals(draft_id, content_hash, approved_by) VALUES (%s,%s,'operator')", (did, h))
    return str(did)


def test_one_first_email_per_company_in_30_days(w):
    other = second_draft_at_the_same_company(w.db, w.x, f"ops@{DOMAIN}")
    assert send(w).status == "SENT"
    draft = w.s._draft(other)
    assert w.s.duplicates(draft, False) == ["someone at this company was emailed in the last 30 days"]
    assert w.s.duplicates(draft, True) == ["someone at this company was emailed in the last 30 days"]   # a real email counts in dry runs too
    w.db.run("UPDATE outbox SET created_at=now() - interval '31 days'")
    w.db.run("UPDATE engine_drafts SET sent_at=now() - interval '31 days' WHERE id=%s", (w.x.did,))
    assert w.s.duplicates(draft, False) == []


# ================================================================ typed and stale addresses (D-053)
def typed(db, policy, drafted, verifier):
    w = build(db, policy, drafted, verifier=verifier, approve=False)
    dr.set_recipient(db, w.x.rt.cfg, w.x.did, email=f"ops@{DOMAIN}", actor="operator")
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator")
    return w


def test_typed_address_is_checked_by_the_mail_server_before_a_live_send(db, policy, drafted):
    w = typed(db, policy, drafted, FakeVerifier(verify="INVALID"))
    p = w.s.preview(w.x.did)
    assert p.address_check and "recipient_allowed" in {c.name for c in p.checks if not c.passed}   # runs at send, not on view
    assert w.v.calls == []
    rep = send(w)
    assert rep.status == "BLOCKED" and "does not exist" in rep.detail and w.v.calls == [("verify", f"ops@{DOMAIN}")]
    em = db.one("SELECT status, source FROM engine_contact_emails WHERE email=%s", (f"ops@{DOMAIN}",))
    assert em == {"status": "INVALID", "source": "operator"} and w.t.calls == []


def test_typed_address_on_an_accept_all_domain_goes_out(db, policy, drafted):
    w = typed(db, policy, drafted, FakeVerifier(verify="ACCEPT_ALL"))
    rep = send(w)
    assert rep.status == "SENT" and w.v.calls == [("verify", f"ops@{DOMAIN}")]


def test_typed_address_cannot_go_out_live_without_the_check(db, policy, drafted):
    w = typed(db, policy, drafted, FakeVerifier())
    w.s.verifier = None
    rep = send(w)
    assert rep.status == "BLOCKED" and "not set up" in rep.detail and w.t.calls == []


def test_a_verified_address_older_than_30_days_is_checked_again(w):
    w.db.run("UPDATE engine_contact_emails SET checked_at=now() - interval '40 days' WHERE email=%s", (RECIPIENT,))
    assert send(w).status == "SENT" and w.v.calls[-1] == ("verify", RECIPIENT)


# ================================================================ reconciliation
def test_timeout_after_acceptance_is_reconciled_not_retried(w):
    w.t.mode = "timeout_after_accept"
    rep = send(w)
    assert rep.status == "UNCERTAIN" and opp_row(w.db, w.x.oid)["state"] == "approved"
    with pytest.raises(dr.DraftError, match="being confirmed"):
        dr.edit(w.db, w.x.rt.cfg, w.x.did, subject=SUBJECT, body=BODY_L1.replace("Glad", "Happy"), actor="operator")
    w.t.mode = "accept"
    assert send(w).status == "BLOCKED" and len(w.t.calls) == 1          # no second send while uncertain
    assert EngineSender(w.rt, EngineConfig.load(w.rt.policy)).reconcile_pending() == {rep.outbox_id: "ACCEPTED"}
    ob = outbox(w.db, w.x.did)[0]
    assert ob["status"] == "ACCEPTED" and ob["provider_message_id"]
    assert opp_row(w.db, w.x.oid)["state"] == "sent" and draft_of(w.db, w.x.oid)["status"] == "sent"


def test_timeout_before_acceptance_allows_one_retry_after_the_grace_period(w):
    w.t.mode = "timeout_before_accept"
    rep = send(w)
    assert rep.status == "UNCERTAIN"
    assert EngineSender(w.rt, EngineConfig.load(w.rt.policy)).reconcile_pending() == {rep.outbox_id: "UNCERTAIN"}       # inside the grace period
    w.db.run("UPDATE outbox SET last_attempt_at=now() - interval '20 minutes' WHERE id=%s", (rep.outbox_id,))
    assert EngineSender(w.rt, EngineConfig.load(w.rt.policy)).reconcile_pending() == {rep.outbox_id: "FAILED"}
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    assert counter(w.db, mb) == 0 and dr.active_approval(w.db, w.x.did) is not None
    w.t.mode = "accept"
    rep2 = send(w)
    assert rep2.status == "SENT" and outbox(w.db, w.x.did)[0]["attempts"] == 2 and counter(w.db, mb) == 1


def test_a_definite_failure_releases_the_slot_and_is_not_retried(w):
    w.t.mode = "fail"
    assert send(w).status == "FAILED"
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    assert counter(w.db, mb) == 0 and opp_row(w.db, w.x.oid)["state"] == "approved"
    w.t.mode = "accept"
    assert send(w).status == "DUPLICATE" and len(w.t.calls) == 1




# ================================================================ sent elsewhere
def test_sent_elsewhere_is_recorded_and_blocks_a_send_from_here(w):
    mark_sent_elsewhere(w.db, w.x.rt.cfg, w.x.did, actor="operator")
    d = draft_of(w.db, w.x.oid)
    assert (d["status"], d["sent_via"]) == ("sent", "elsewhere") and opp_row(w.db, w.x.oid)["state"] == "sent"
    assert send(w).status == "BLOCKED" and w.t.calls == []
    with pytest.raises(SendError):
        mark_sent_elsewhere(w.db, w.x.rt.cfg, w.x.did, actor="operator")


def test_only_the_approved_version_can_be_recorded_as_sent(db, policy, drafted):
    w = build(db, policy, drafted, approve=False)
    with pytest.raises(SendError, match="approved version"):
        mark_sent_elsewhere(db, w.x.rt.cfg, w.x.did, actor="operator")
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator")
    db.run("UPDATE engine_drafts SET status='blocked' WHERE id=%s", (w.x.did,))       # a recheck found a problem
    with pytest.raises(SendError, match="approved version"):
        mark_sent_elsewhere(db, w.x.rt.cfg, w.x.did, actor="operator")


def test_sent_elsewhere_is_refused_while_a_send_from_here_is_in_flight(w):
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    w.db.run("INSERT INTO outbox(engine_draft_id, idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, payload) "
             "VALUES (%s,'k1','h',%s,%s,false,current_date,'SENDING','{}')", (w.x.did, mb, RECIPIENT))
    with pytest.raises(SendError, match="already sending"):
        mark_sent_elsewhere(w.db, w.x.rt.cfg, w.x.did, actor="operator")


def test_a_list_is_deleted_even_after_a_send_and_the_sent_email_keeps_its_record(w):
    """D-090 (was: refused once anyone was contacted): every company goes; the email that went out stays, detached."""
    from dentrebair.engine import uploads
    w.db.run("UPDATE engine_research_campaigns SET config = config || '{\"upload\": true}'::jsonb WHERE id=%s", (w.x.cid,))
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    w.db.run("INSERT INTO outbox(engine_draft_id, idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, payload) "
             "VALUES (%s,'k1','h',%s,%s,false,current_date,'ACCEPTED','{}')", (w.x.did, mb, RECIPIENT))
    done = uploads.delete_list(w.db, w.x.cid, "operator")
    assert (done["list_deleted"], done["sent_emails_kept"]) == (True, 1)
    assert w.db.one("SELECT count(*) AS n FROM engine_research_campaigns WHERE id=%s", (w.x.cid,))["n"] == 0
    assert w.db.one("SELECT engine_draft_id, recipient FROM outbox WHERE idempotency_key='k1'") == \
        {"engine_draft_id": None, "recipient": RECIPIENT}


# ================================================================ replies, bounces, opt-outs and outcomes (FR-13)
def inbound(uid, sender, subject="Re: " + SUBJECT, ref="ACdeepak", in_reply_to=None):
    return InboundMessage(uid=uid, folder="INBOX", date=dt.datetime.now(dt.timezone.utc).isoformat(), from_address=sender,
                          from_name="Sara", subject=subject, message_id=f"<r{uid}@x>", in_reply_to=in_reply_to, to=[ref])


def test_a_reply_waits_on_the_opportunity_with_a_suggested_outcome(db, policy, drafted):
    llm = ScriptedGateway({"reply_classifier": {"label": "POSITIVE", "meeting_requested": True, "summary": "wants a call (FIXTURE)"}})
    w = build(db, policy, drafted, llm=llm)
    assert send(w).status == "SENT"
    EngineSender(w.rt, EngineConfig.load(w.rt.policy)).reconcile_pending()
    msgid = outbox(db, w.x.did)[0]["provider_message_id"]
    w.t.inbox.append(inbound(700, RECIPIENT, in_reply_to=msgid))
    w.t.texts[700] = "Yes, a short call next week works."
    assert MailboxMonitor(w.rt).poll()["replies"] == 1
    ev = events_for(db, w.x.did)
    assert [(e["kind"], e["classification"]) for e in ev] == [("REPLY", "POSITIVE")]
    assert suggested_outcome(ev[0]) == Outcome.MEETING and opp_row(db, w.x.oid)["state"] == "sent"   # nothing recorded by itself
    record_outcome(db, w.x.oid, Outcome.MEETING, actor="operator", event_id=str(ev[0]["id"]))
    assert opp_row(db, w.x.oid)["state"] == "closed"
    record_outcome(db, w.x.oid, "pilot", actor="operator", note="started (FIXTURE)")
    assert [r["outcome"] for r in db.all("SELECT outcome FROM engine_outcomes ORDER BY created_at")] == ["meeting", "pilot"]


def test_an_opt_out_reply_suppresses_the_address(w):
    assert send(w).status == "SENT"
    w.t.inbox.append(inbound(701, RECIPIENT))
    w.t.texts[701] = "Please unsubscribe me.\n\nOn Mon, Deepak wrote:\n> ..."
    assert MailboxMonitor(w.rt).poll()["opt_outs"] == 1
    assert is_suppressed(w.db, email=RECIPIENT)
    assert suggested_outcome(events_for(w.db, w.x.did)[0]) == Outcome.OPTED_OUT


def test_a_hard_bounce_marks_the_send_and_suppresses_the_address(w):
    assert send(w).status == "SENT"
    w.t.inbox.append(InboundMessage(uid=702, folder="INBOX", date="2026-12-09T00:00:00Z", from_address="MAILER-DAEMON@hostinger.com",
                                    from_name="Mail Delivery System", subject="Undelivered Mail Returned to Sender", message_id=None,
                                    in_reply_to=None, to=["ACdeepak"]))
    w.t.sources[702] = f"Final-Recipient: rfc822; {RECIPIENT}\nAction: failed\nStatus: 5.1.1\n"
    assert MailboxMonitor(w.rt).poll()["bounces"] == 1
    assert outbox(w.db, w.x.did)[0]["status"] == "BOUNCED" and is_suppressed(w.db, email=RECIPIENT)
    assert suggested_outcome(events_for(w.db, w.x.did)[0]) == Outcome.BOUNCED


def test_outcomes_need_a_sent_email_and_the_right_reply(w):
    with pytest.raises(SendError, match="after the email is sent"):
        record_outcome(w.db, w.x.oid, "no_response", actor="operator")
    assert send(w).status == "SENT"
    other = w.db.one("INSERT INTO mailbox_events(mailbox_id, folder, provider_uid, kind) SELECT id, 'INBOX', 1, 'REPLY' FROM mailboxes "
                     "WHERE key='info' RETURNING id")["id"]
    with pytest.raises(SendError, match="another opportunity"):
        record_outcome(w.db, w.x.oid, "positive_response", actor="operator", event_id=str(other))
    with pytest.raises(ValueError):
        record_outcome(w.db, w.x.oid, "made_up", actor="operator")
    record_outcome(w.db, w.x.oid, "no_response", actor="operator")
    assert opp_row(w.db, w.x.oid)["state"] == "closed"


def test_a_rejected_draft_keeps_its_status_when_approval_is_tried(db, drafted):
    dr.reject(db, drafted.did, actor="operator", reason="not a fit")
    with pytest.raises(dr.DraftError):
        dr.approve(db, drafted.rt.cfg, drafted.did, actor="operator")
    assert draft_of(db, drafted.oid)["status"] == "rejected"


# ================================================================ web
def csrf_of(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    return r.text, re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def test_web_send_step_dry_run_then_sent_elsewhere_and_outcome(db, policy, drafted):
    from dentrebair.api.app import create_app
    w = build(db, policy, drafted, live=False)
    client = TestClient(create_app(w.rt))
    page, token = csrf_of(client, f"/engine/opportunities/{w.x.oid}")
    assert 'aria-label="Record a dry run of the email (live sending is off)"' in page and "Live sending is off" in page
    assert "1 Test Street, Bengaluru" in page and "deepak@dentrebair.in" in page
    seen = re.search(r'name="seen" value="([0-9a-f]{64})"', page).group(1)
    assert client.post(f"/engine/drafts/{w.x.did}/send", data={"seen": seen}).status_code in (400, 403)
    r = client.post(f"/engine/drafts/{w.x.did}/send", data={"csrf": token, "seen": "0" * 64}, follow_redirects=False)
    assert r.status_code == 409 and "changed since you opened it" in r.text
    r = client.post(f"/engine/drafts/{w.x.did}/send", data={"csrf": token, "seen": seen}, follow_redirects=False)
    assert r.status_code == 303 and [o["status"] for o in outbox(db, w.x.did)] == ["DRY_RUN_RECORDED"] and w.t.calls == []
    page, token = csrf_of(client, f"/engine/opportunities/{w.x.oid}")
    assert "Dry run recorded" in page
    r = client.post(f"/engine/drafts/{w.x.did}/action", data={"action": "sent_elsewhere", "csrf": token, "seen": seen},
                    follow_redirects=False)
    assert r.status_code == 303 and opp_row(db, w.x.oid)["state"] == "sent"
    page, token = csrf_of(client, f"/engine/opportunities/{w.x.oid}")
    assert "Record the outcome" in page and 'class="rail"' not in page.split('id="email-head"', 1)[1].split("</section>", 1)[0]
    r = client.post(f"/engine/opportunities/{w.x.oid}/outcome", data={"csrf": token, "outcome": "no_response", "note": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and opp_row(db, w.x.oid)["state"] == "closed"
    assert "No response" in client.get(f"/engine/opportunities/{w.x.oid}").text
