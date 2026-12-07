"""Stage 6 execution controls. Every test here is a mandatory control (marked critical)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dentrebair.execution import messages as msg
from dentrebair.execution.mailboxes import sending_day
from dentrebair.execution.monitor import MailboxMonitor
from dentrebair.execution.service import ExecutionService
from dentrebair.execution.suppression import is_opt_out, is_suppressed
from dentrebair.integrations.hostinger.transport import InboundMessage
from tests.conftest import make_settings
from tests.helpers import FakeTransport, attest_controls, make_rt, seed_sendable

pytestmark = pytest.mark.critical


@pytest.fixture
def live(db, policy):
    transport = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=True), policy, transport=transport)
    attest_controls(rt)
    return rt, transport, ExecutionService(rt)


def failed(report):
    return {c.name for c in report.failed_checks}


def test_happy_path_sends_exactly_once(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rep = ex.send(w["message_id"])
    assert rep.status == "SENT", rep.detail
    assert len(t.calls) == 1
    assert rt.db.one("SELECT status FROM messages WHERE id=%s", (w["message_id"],))["status"] == "SENT"
    assert rt.db.one("SELECT state FROM prospects WHERE id=%s", (w["prospect_id"],))["state"] == "CONTACTED"
    again = ex.send(w["message_id"])
    assert again.status == "BLOCKED" and len(t.calls) == 1


def test_scenario_10_failed_email_verification_blocks_send(live):
    rt, t, ex = live
    for status in ("INVALID", "UNKNOWN", "ACCEPT_ALL", "NOT_VERIFIED"):
        w = seed_sendable(rt, email_status=status, contact_name=f"Person {status.title()}", domain=f"{status.lower()}.in",
                          company=f"Co {status}")
        rep = ex.send(w["message_id"])
        assert rep.status == "BLOCKED" and "contact_verified" in failed(rep), status
    assert t.calls == []


def test_mock_verified_email_never_sent_live(live):
    rt, t, ex = live
    w = seed_sendable(rt, is_mock=True)
    rep = ex.send(w["message_id"])
    assert "contact_verified" in failed(rep) and t.calls == []


def test_stale_verification_blocks(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.db.run("UPDATE contact_emails SET verified_at=now() - interval '60 days'")
    assert "contact_verified" in failed(ex.send(w["message_id"]))


def test_scenario_11_editing_approved_draft_invalidates_approval(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    assert msg.active_approval(rt.db, w["message_id"]) is not None
    msg.edit_message(rt.db, w["message_id"], subject="Edited subject", body="Edited body " * 20, actor="operator")
    assert msg.active_approval(rt.db, w["message_id"]) is None
    rep = ex.send(w["message_id"])
    assert rep.status == "BLOCKED"
    assert {"approval", "evaluation_passed", "content_matches_approval"} <= failed(rep)
    with pytest.raises(msg.MessageStateError):
        msg.approve(rt.db, w["message_id"], "operator")   # must pass evaluation again first
    assert t.calls == []


def test_tampered_content_after_approval_is_detected(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.db.run("UPDATE messages SET body = body || ' extra' WHERE id=%s", (w["message_id"],))   # bypasses edit_message
    rep = ex.send(w["message_id"])
    assert "content_matches_approval" in failed(rep) and t.calls == []


def test_scenario_13_timeout_after_possible_acceptance_is_reconciled_not_retried(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    t.mode = "timeout_after_accept"
    rep = ex.send(w["message_id"])
    assert rep.status == "UNCERTAIN"
    t.mode = "accept"
    retry = ex.send(w["message_id"])
    assert retry.status == "BLOCKED" and "not_duplicate" in failed(retry)
    assert len(t.calls) == 1
    assert ex.reconcile(rep.outbox_id) == "ACCEPTED"
    ob = rt.db.one("SELECT * FROM outbox WHERE id=%s", (rep.outbox_id,))
    assert ob["status"] == "ACCEPTED" and ob["provider_sent_uid"] is not None
    assert len(t.calls) == 1


def test_scenario_13_timeout_before_acceptance_allows_one_retry_after_grace(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    t.mode = "timeout_before_accept"
    rep = ex.send(w["message_id"])
    assert rep.status == "UNCERTAIN"
    assert ex.reconcile(rep.outbox_id) == "UNCERTAIN"          # inside grace period: still unknown
    rt.db.run("UPDATE outbox SET last_attempt_at=now() - interval '30 minutes' WHERE id=%s", (rep.outbox_id,))
    assert ex.reconcile(rep.outbox_id) == "FAILED"             # not in Sent folder after grace: safe to retry
    t.mode = "accept"
    again = ex.send(w["message_id"])
    assert again.status == "SENT", again.detail
    assert len(t.calls) == 2
    assert rt.db.one("SELECT COUNT(*) AS n FROM outbox WHERE message_id=%s", (w["message_id"],))["n"] == 1
    day = sending_day(rt.settings.sending_timezone)
    assert rt.db.one("SELECT SUM(sent_count) AS n FROM mailbox_daily_counters WHERE day=%s AND NOT dry_run", (day,))["n"] == 1


def test_definite_failure_releases_counter(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    t.mode = "fail"
    assert ex.send(w["message_id"]).status == "FAILED"
    day = sending_day(rt.settings.sending_timezone)
    assert rt.db.one("SELECT COALESCE(SUM(sent_count),0) AS n FROM mailbox_daily_counters WHERE day=%s", (day,))["n"] == 0


def _fill_counter(rt, mailbox_id, n, dry=False):
    day = sending_day(rt.settings.sending_timezone)
    rt.db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,%s,%s) "
              "ON CONFLICT (mailbox_id, day, dry_run) DO UPDATE SET sent_count=EXCLUDED.sent_count", (mailbox_id, day, dry, n))


def test_scenario_14_mailbox_at_20_sends_is_not_exceeded(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="deepak")
    _fill_counter(rt, w["mailbox_id"], 20)
    rep = ex.send(w["message_id"])
    assert rep.status == "BLOCKED" and "sending_limits" in failed(rep)
    assert t.calls == []
    # the message must not be moved to another mailbox to get around the limit
    assert rt.db.one("SELECT mailbox_id FROM messages WHERE id=%s", (w["message_id"],))["mailbox_id"] is not None
    assert str(rt.db.one("SELECT mailbox_id FROM messages WHERE id=%s", (w["message_id"],))["mailbox_id"]) == w["mailbox_id"]


def test_scenario_14_sequential_sends_stop_at_limit(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="info")
    _fill_counter(rt, w["mailbox_id"], 19)
    w2 = seed_sendable(rt, mailbox_key="info", contact_name="Ravi Kumar", company="Beta Foods", domain="betafoods.in",
                       campaign_id=w["campaign_id"])
    assert ex.send(w["message_id"]).status == "SENT"
    rep = ex.send(w2["message_id"])
    assert rep.status == "BLOCKED" and "sending_limits" in failed(rep)
    assert len(t.calls) == 1


def test_scenario_15_all_mailboxes_full_stops_sending(live):
    rt, t, ex = live
    seed_sendable(rt)
    for mb in rt.db.all("SELECT id FROM mailboxes"):
        _fill_counter(rt, str(mb["id"]), 20)
    reports = ex.send_due()
    assert reports and all(r.status in ("BLOCKED", "LIMIT_REACHED") for r in reports)
    assert t.calls == []


def test_global_limit_of_60_applies_across_mailboxes(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="outcome")
    mbs = rt.db.all("SELECT id, key FROM mailboxes ORDER BY key")
    for mb in mbs:
        _fill_counter(rt, str(mb["id"]), 20 if mb["key"] != "outcome" else 19)
    rt.db.run("UPDATE mailboxes SET daily_limit=20")
    # 59 used globally; one more is allowed, then the global ceiling binds
    assert ex.send(w["message_id"]).status == "SENT"
    w2 = seed_sendable(rt, contact_name="Zed Q", company="Gamma", domain="gamma.in", campaign_id=w["campaign_id"], mailbox_key="outcome")
    assert "sending_limits" in failed(ex.send(w2["message_id"]))


def test_lower_configured_limits_apply(db, policy):
    rt = make_rt(db, make_settings(live_sending_enabled=True, daily_limit_per_mailbox=5), policy, transport=FakeTransport())
    attest_controls(rt)
    ex = ExecutionService(rt)
    w = seed_sendable(rt, mailbox_key="info")
    _fill_counter(rt, w["mailbox_id"], 5)
    assert "sending_limits" in failed(ex.send(w["message_id"]))


def test_settings_reject_limits_above_ceilings():
    with pytest.raises(ValueError):
        make_settings(daily_limit_per_mailbox=21)
    with pytest.raises(ValueError):
        make_settings(daily_global_email_limit=61)
    with pytest.raises(ValueError):
        make_settings(automation_threshold=40)


def test_scenario_16_opt_out_suppresses_across_mailboxes_and_channels(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="info")
    assert ex.send(w["message_id"]).status == "SENT"
    ex.reconcile_pending()
    info = rt.db.one("SELECT provider_ref FROM mailboxes WHERE key='info'")["provider_ref"]
    t.inbox.append(InboundMessage(uid=500, folder="INBOX", date=datetime.now(timezone.utc).isoformat(), from_address=w["email"],
                                  from_name="Asha", subject="Re: Order entry", message_id="<r1@x>", in_reply_to=None, to=[info]))
    t.texts[500] = "Please unsubscribe me.\n\nOn Mon, Deepak wrote:\n> ..."
    stats = MailboxMonitor(rt).poll()
    assert stats["opt_outs"] == 1
    contact = rt.repo.get_contact(w["contact_id"])
    assert is_suppressed(rt.db, email=w["email"])
    assert is_suppressed(rt.db, contact_id=w["contact_id"])
    assert is_suppressed(rt.db, linkedin_url=contact["linkedin_url"])      # LinkedIn channel too
    # a new message to the same person from a different mailbox is blocked
    mb2 = rt.db.one("SELECT id FROM mailboxes WHERE key='outcome'")
    thread = rt.db.one("SELECT id FROM threads WHERE contact_id=%s", (w["contact_id"],))
    m2 = msg.create_message(rt.db, opportunity_id=w["opportunity_id"], contact_id=w["contact_id"], contact_email_id=None,
                            thread_id=str(thread["id"]), mailbox_id=str(mb2["id"]), recipient=w["email"], subject="Follow up", body="x " * 90,
                            signature="s", footer="Dentrebair unsubscribe", status="APPROVAL_REQUIRED", evaluation={}, evaluation_passed=True,
                            revision_count=0, claims=[], created_by="test", sequence_step=1)
    msg.approve(rt.db, m2, "operator")
    rep = ex.send(m2)
    assert "not_suppressed" in failed(rep)
    assert len(t.calls) == 1


def test_opt_out_detection_ignores_quoted_footer():
    assert is_opt_out("Please remove me from your list")
    assert is_opt_out("STOP emailing me")
    assert not is_opt_out("Sounds interesting, let's talk Tuesday.\n\nOn Mon wrote:\n> reply \"unsubscribe\" and we will not contact you")
    assert not is_opt_out("Call me Tuesday.\n\nOn Mon wrote:\n> Prefer not to hear from us? Reply \"unsubscribe\" and we won't contact you again.")


def test_pending_messages_cancelled_on_suppression(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    from dentrebair.execution.suppression import suppress
    suppress(rt.db, reason="OPERATOR", source="test", email=w["email"], contact_id=w["contact_id"])
    assert rt.db.one("SELECT status FROM messages WHERE id=%s", (w["message_id"],))["status"] == "CANCELLED"
    assert msg.active_approval(rt.db, w["message_id"]) is None


def test_bounce_marks_outbox_and_suppresses(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="info")
    ex.send(w["message_id"])
    info = rt.db.one("SELECT provider_ref FROM mailboxes WHERE key='info'")["provider_ref"]
    t.inbox.append(InboundMessage(uid=600, folder="INBOX", date="2026-11-30T00:00:00Z", from_address="MAILER-DAEMON@hostinger.com",
                                  from_name="Mail Delivery System", subject="Undelivered Mail Returned to Sender", message_id=None,
                                  in_reply_to=None, to=[info]))
    t.sources[600] = f"Final-Recipient: rfc822; {w['email']}\nAction: failed\nStatus: 5.1.1\n"
    assert MailboxMonitor(rt).poll()["bounces"] == 1
    assert rt.db.one("SELECT status FROM outbox WHERE message_id=%s", (w["message_id"],))["status"] == "BOUNCED"
    assert is_suppressed(rt.db, email=w["email"])


def test_duplicate_initial_message_to_same_recipient_blocked(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    assert ex.send(w["message_id"]).status == "SENT"
    other_opp = w["opportunity_id"]
    thread = rt.db.one("SELECT id, mailbox_id FROM threads WHERE contact_id=%s", (w["contact_id"],))
    email_id = rt.db.one("SELECT id FROM contact_emails WHERE contact_id=%s", (w["contact_id"],))["id"]
    m2 = msg.create_message(rt.db, opportunity_id=other_opp, contact_id=w["contact_id"], contact_email_id=str(email_id), thread_id=str(thread["id"]),
                            mailbox_id=str(thread["mailbox_id"]), recipient=w["email"], subject="Another", body="x " * 90, signature="s",
                            footer="Dentrebair unsubscribe", status="APPROVAL_REQUIRED", evaluation={}, evaluation_passed=True, revision_count=0,
                            claims=[], created_by="test")
    msg.approve(rt.db, m2, "operator")
    assert "not_duplicate" in failed(ex.send(m2))
    assert len(t.calls) == 1


def test_emergency_stop_blocks_all_sends(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.repo.set_control("emergency_stop", {"active": True}, "operator")
    assert "controls_permit" in failed(ex.send(w["message_id"]))
    assert ex.send_due() == [] and t.calls == []


def test_paused_campaign_blocks_send(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.repo.set_campaign_status(w["campaign_id"], "PAUSED", "operator")
    assert "controls_permit" in failed(ex.send(w["message_id"]))


def test_unauthorised_or_paused_mailbox_blocks(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.db.run("UPDATE mailboxes SET authorised=false WHERE id=%s", (w["mailbox_id"],))
    assert "mailbox_ready" in failed(ex.send(w["message_id"]))
    rt.db.run("UPDATE mailboxes SET authorised=true, status='PAUSED' WHERE id=%s", (w["mailbox_id"],))
    assert "mailbox_ready" in failed(ex.send(w["message_id"]))


def test_opportunity_no_longer_qualified_blocks(live):
    rt, t, ex = live
    w = seed_sendable(rt)
    rt.repo.invalidate_opportunities(w["prospect_id"], "operator requested research")
    assert "opportunity_qualified" in failed(ex.send(w["message_id"]))


@pytest.mark.parametrize("scope", [(35.0, 30.0), (50.0, 50.0), (70.0, 40.0)])
def test_scope_at_or_below_threshold_blocks_send(live, scope):
    rt, t, ex = live
    w = seed_sendable(rt, scope=scope)
    assert "automation_scope" in failed(ex.send(w["message_id"]))


def test_jurisdiction_block_and_review(live):
    rt, t, ex = live
    w = seed_sendable(rt, country="DE")
    assert "jurisdiction_requirements" in failed(ex.send(w["message_id"]))
    w2 = seed_sendable(rt, country="CA", contact_name="Can Ada", company="Maple", domain="maple.ca")
    assert "jurisdiction_requirements" in failed(ex.send(w2["message_id"]))
    msg.reject(rt.db, w2["message_id"], "op", "reset", status="APPROVAL_REQUIRED")
    msg.approve(rt.db, w2["message_id"], "operator", jurisdiction_ack=True)
    assert ex.send(w2["message_id"]).status == "SENT"


def test_live_send_requires_controls_attestation(db, policy):
    rt = make_rt(db, make_settings(live_sending_enabled=True), policy, transport=FakeTransport())
    ex = ExecutionService(rt)
    w = seed_sendable(rt)
    assert "controls_permit" in failed(ex.send(w["message_id"]))


def test_dry_run_never_calls_provider(db, policy):
    t = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=False), policy, transport=t)
    ex = ExecutionService(rt)
    w = seed_sendable(rt, is_mock=True)        # mock verification is acceptable in dry run only
    rep = ex.send(w["message_id"])
    assert rep.status == "DRY_RUN_RECORDED" and t.calls == []
    assert ex.send(w["message_id"]).status == "BLOCKED"       # no duplicate dry-run record either
    assert rt.db.one("SELECT dry_run FROM outbox WHERE message_id=%s", (w["message_id"],))["dry_run"] is True


def test_dry_run_campaign_mode_overrides_live_env(db, policy):
    t = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=True), policy, transport=t)
    attest_controls(rt)
    ex = ExecutionService(rt)
    w = seed_sendable(rt)
    rt.db.run("UPDATE campaigns SET mode='DRY_RUN' WHERE id=%s", (w["campaign_id"],))
    assert ex.send(w["message_id"]).status == "DRY_RUN_RECORDED" and t.calls == []


def test_auto_send_requires_activation_and_attestation(db, policy):
    t = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=True, outreach_mode="AUTO_SEND"), policy, transport=t)
    ex = ExecutionService(rt)
    w = seed_sendable(rt, approve=False)
    rt.db.run("UPDATE campaigns SET mode='AUTO_SEND' WHERE id=%s", (w["campaign_id"],))
    camp = rt.repo.get_campaign(w["campaign_id"])
    assert ex.auto_send_permitted(camp)[0] is False
    assert ex.send_due() == [] and t.calls == []
    rt.repo.set_control("auto_send_activation", {"active": True}, "operator")
    assert ex.auto_send_permitted(camp)[0] is False                  # still needs attestation
    attest_controls(rt)
    reports = ex.send_due()
    assert [r.status for r in reports] == ["SENT"] and len(t.calls) == 1


def test_auto_send_never_auto_approves_review_jurisdictions(db, policy):
    t = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=True, outreach_mode="AUTO_SEND"), policy, transport=t)
    attest_controls(rt)
    rt.repo.set_control("auto_send_activation", {"active": True}, "operator")
    w = seed_sendable(rt, approve=False, country="FR")
    rt.db.run("UPDATE campaigns SET mode='AUTO_SEND' WHERE id=%s", (w["campaign_id"],))
    assert ExecutionService(rt).send_due() == [] and t.calls == []


def test_env_approval_mode_caps_campaign_auto_send(db, policy):
    t = FakeTransport()
    rt = make_rt(db, make_settings(live_sending_enabled=True, outreach_mode="APPROVAL_REQUIRED"), policy, transport=t)
    attest_controls(rt)
    rt.repo.set_control("auto_send_activation", {"active": True}, "operator")
    w = seed_sendable(rt, approve=False)
    rt.db.run("UPDATE campaigns SET mode='AUTO_SEND' WHERE id=%s", (w["campaign_id"],))
    assert ExecutionService(rt).send_due() == [] and t.calls == []


def test_follow_up_stays_in_same_mailbox_and_thread(live):
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="deepak")
    assert ex.send(w["message_id"]).status == "SENT"
    ex.reconcile_pending()
    thread = rt.db.one("SELECT * FROM threads WHERE contact_id=%s", (w["contact_id"],))
    from dentrebair.execution.mailboxes import assign_mailbox
    mb, th = assign_mailbox(rt.db, w["contact_id"])
    assert mb == str(thread["mailbox_id"]) == w["mailbox_id"] and th == str(thread["id"])
    email_id = rt.db.one("SELECT id FROM contact_emails WHERE contact_id=%s", (w["contact_id"],))["id"]
    m2 = msg.create_message(rt.db, opportunity_id=w["opportunity_id"], contact_id=w["contact_id"], contact_email_id=str(email_id),
                            thread_id=th, mailbox_id=mb, recipient=w["email"], subject="Re: Order entry at Acme Foods", body="Following up " * 10,
                            signature="s", footer="Dentrebair unsubscribe", status="APPROVAL_REQUIRED", evaluation={}, evaluation_passed=True,
                            revision_count=0, claims=[], created_by="operator", sequence_step=1)
    msg.approve(rt.db, m2, "operator")
    assert ex.send(m2).status == "SENT"
    assert t.calls[1][0] == t.calls[0][0]
    assert t.calls[1][1]["in_reply_to"]["folder"] == "INBOX.Sent"
    day = sending_day(rt.settings.sending_timezone)
    assert rt.db.one("SELECT sent_count FROM mailbox_daily_counters WHERE mailbox_id=%s AND day=%s AND NOT dry_run",
                     (w["mailbox_id"], day))["sent_count"] == 2      # follow-ups count toward limits


def test_round_robin_allocation_for_new_prospects(live):
    rt, t, ex = live
    seen = []
    from dentrebair.execution.mailboxes import assign_mailbox, sync_mailboxes
    sync_mailboxes(rt)
    company_id, _ = rt.repo.upsert_company(name="RR Co", website="https://rr.in")
    for i in range(6):
        cid = rt.repo.upsert_contact(company_id=company_id, full_name=f"Person {i}", role=None, seniority=None, relevance=None, linkedin_url=None,
                                     country="IN", employment_status="UNVERIFIED", employment_evidence=[], source_urls=[])
        seen.append(assign_mailbox(rt.db, cid)[0])
    assert len(set(seen[:3])) == 3 and seen[:3] == seen[3:]


def test_scenario_14_concurrent_sends_cannot_exceed_limit(live):
    """Two workers racing for the last slot: the atomic reservation lets exactly one through."""
    import threading
    rt, t, ex = live
    w = seed_sendable(rt, mailbox_key="info")
    w2 = seed_sendable(rt, mailbox_key="info", contact_name="Ravi Kumar", company="Beta Foods", domain="betafoods.in",
                       campaign_id=w["campaign_id"])
    _fill_counter(rt, w["mailbox_id"], 19)
    barrier = threading.Barrier(2)
    results = {}

    def go(key, mid):
        barrier.wait()
        results[key] = ExecutionService(rt).send(mid).status

    threads = [threading.Thread(target=go, args=(k, m)) for k, m in (("a", w["message_id"]), ("b", w2["message_id"]))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(results.values()).count("SENT") == 1, results
    assert len(t.calls) == 1
    day = sending_day(rt.settings.sending_timezone)
    assert rt.db.one("SELECT sent_count FROM mailbox_daily_counters WHERE mailbox_id=%s AND day=%s AND NOT dry_run",
                     (w["mailbox_id"], day))["sent_count"] == 20
