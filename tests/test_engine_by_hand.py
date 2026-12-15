"""D-114: the operator's own sends ("Already sent"), follow-ups outside the thread, the stage filter, and finished
companies moved to Contacts. Synthetic fixtures; `FakeTransport` and the fake ReachHunt send nothing anywhere."""
from __future__ import annotations

import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.engine import board
from dentrebair.engine import followups as fu
from dentrebair.engine.linkedin_send import ByHandError, mark_replied_by_hand, mark_sent_by_hand as li_by_hand
from dentrebair.engine.sending import SendError, mark_sent_by_hand
from dentrebair.execution.monitor import MailboxMonitor
from tests.test_engine_followups import rows, turn_on, write_all
from tests.test_engine_linkedin import chosen  # noqa: F401
from tests.test_engine_linkedin_send import go, li, w as li_w, written  # noqa: F401
from tests.test_engine_linkedin_texts import planned  # noqa: F401
from tests.test_engine_outreach import drafted, outreach  # noqa: F401
from tests.test_engine_research import make  # noqa: F401
from tests.test_engine_sending import RECIPIENT, build, inbound, outbox, send

NOW = dt.datetime.now(dt.timezone.utc)


@pytest.fixture
def u(db, policy, drafted):
    """The email drafted, nothing sent."""
    return build(db, policy, drafted, approve=False)


def mailbox(db):
    return str(db.one("SELECT id FROM mailboxes ORDER BY address LIMIT 1")["id"])


def subject_and_body(user):
    did = re.search(r"^draft_id: (\S+)$", user, re.M).group(1)
    assert "Thread: none" in user
    return {"draft_id": did, "body": "Hi Sara,\n\nA quick note in case my last email got buried (FIXTURE).\n\nWorth a look?",
            "subject": "Quote turnaround (FIXTURE)"}


# ---------------------------------------------------------------- email sent by hand
def test_an_email_sent_by_hand_counts_without_sending_and_its_reply_is_seen(u):
    with pytest.raises(SendError, match="pick the mailbox"):
        mark_sent_by_hand(u.db, u.x.did, mailbox_id="00000000-0000-0000-0000-000000000000", recipient=RECIPIENT, actor="operator")
    oid = mark_sent_by_hand(u.db, u.x.did, mailbox_id=mailbox(u.db), recipient=RECIPIENT, actor="operator")
    [ob] = outbox(u.db, u.x.did)
    assert str(ob["id"]) == oid and ob["manual"] and ob["status"] == "ACCEPTED" and ob["recipient"] == RECIPIENT
    assert u.t.calls == []                                                         # nothing sent from here
    d = u.db.one("SELECT status, sent_via FROM engine_drafts WHERE id=%s", (u.x.did,))
    assert (d["status"], d["sent_via"]) == ("sent", "elsewhere")
    assert u.db.one("SELECT state FROM engine_opportunities WHERE id=%s", (u.x.oid,))["state"] == "sent"
    with pytest.raises(SendError, match="already recorded"):
        mark_sent_by_hand(u.db, u.x.did, mailbox_id=mailbox(u.db), recipient=RECIPIENT, actor="operator")
    u.t.inbox.append(inbound(700, RECIPIENT))                                      # their reply, to the operator's own email
    u.t.texts[700] = "Thanks, tell me more."
    MailboxMonitor(u.rt).poll()
    ev = u.db.one("SELECT kind, outbox_id FROM mailbox_events WHERE provider_uid=700")
    assert ev["kind"] == "REPLY" and str(ev["outbox_id"]) == oid


def test_a_follow_up_to_an_email_sent_by_hand_goes_as_a_new_email_with_its_own_subject(u):
    mark_sent_by_hand(u.db, u.x.did, mailbox_id=mailbox(u.db), recipient=RECIPIENT, actor="operator")
    u.x.llm.responses["engine_followup"] = subject_and_body
    turn_on(u.db, at=dt.datetime.now(dt.timezone.utc))
    fu.queue_due(u.db, u.s)
    write_all(u)
    [row] = rows(u.db, u.x.did)
    assert row["subject"].startswith("Re: ") and row["ai_subject"] == "Quote turnaround (FIXTURE)"
    page = TestClient(create_app(u.rt)).get("/followups").text
    assert 'name="subject"' in page and "Use the AI's subject: Quote turnaround (FIXTURE)" in page
    said = fu.send(u.db, u.s, str(row["id"]), body=row["body"], seen=fu.body_hash(row["body"]), actor="operator",
                   subject="Quote turnaround (FIXTURE)")
    assert said == "sent"
    payload = u.t.calls[-1][1]
    assert payload["subject"] == "Quote turnaround (FIXTURE)" and "in_reply_to" not in payload


def test_the_draft_page_offers_already_sent_for_the_email(u):
    page = TestClient(create_app(u.rt)).get(f"/engine/opportunities/{u.x.oid}").text
    assert "Already sent: I emailed them myself" in page and 'name="mailbox"' in page


# ---------------------------------------------------------------- LinkedIn sent by hand
def test_a_linkedin_message_sent_by_hand_stops_the_app_on_linkedin_and_the_email_follows_the_wait(db, li_w):
    li_by_hand(db, li_w.x.rt.cfg, li_w.x.oid, actor="operator", now=NOW)
    row = li(db, li_w.x.oid)
    assert (row["state"], row["sent_by_hand"]) == ("messaged", True) and row["reply_due_at"] > NOW
    go(li_w, NOW + dt.timedelta(minutes=5))
    assert li_w.rh.client.campaigns == {} and li(db, li_w.x.oid)["state"] == "messaged"     # no request from the app
    go(li_w, row["reply_due_at"] + dt.timedelta(minutes=1))
    assert li(db, li_w.x.oid)["state"] in ("emailing", "no_address", "emailed")             # the email path, as after a first message
    with pytest.raises(ByHandError):
        li_by_hand(db, li_w.x.rt.cfg, li_w.x.oid, actor="operator")


def test_they_replied_on_linkedin_stops_the_email(db, li_w):
    li_by_hand(db, li_w.x.rt.cfg, li_w.x.oid, actor="operator", now=NOW)
    mark_replied_by_hand(db, li_w.x.oid, actor="operator")
    assert li(db, li_w.x.oid)["state"] == "replied"
    page = TestClient(create_app(li_w.rt)).get(f"/engine/opportunities/{li_w.x.oid}").text
    assert "Sent by you" in page


# ---------------------------------------------------------------- stage label, filter and Contacts
def test_the_last_step_says_send_until_something_went(u):
    [s] = board.statuses(u.db, u.x.cid)
    assert s.steps[-1].name == "Send" and s.steps[-1].status != "done" and not s.movable


def test_finished_companies_move_to_contacts_and_the_list_closes(db, policy, drafted):
    w = build(db, policy, drafted)
    assert send(w).status == "SENT"
    [s] = board.statuses(db, w.x.cid)
    assert s.steps[-1].name == "Sent" and s.bucket == "sent" and s.movable
    db.run("UPDATE engine_research_campaigns SET config = config || '{\"upload\": true}'::jsonb WHERE id=%s", (w.x.cid,))   # shown as a list
    client = TestClient(create_app(w.rt))
    page = client.get(f"/engine?campaign={w.x.cid}").text
    assert "Move to contacts" in page and "Select done" in page and 'data-done="1"' in page and "Sent <b>1</b>" in page
    assert "None at this stage." in client.get(f"/engine?campaign={w.x.cid}&stage=waiting").text
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post(f"/engine/campaigns/{w.x.cid}/companies/move", data={"csrf": csrf, "companies": str(w.x.co)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/contacts?moved=1")
    assert board.statuses(db, w.x.cid) == [] and len(board.statuses(db, w.x.cid, str(w.x.co))) == 1   # gone from the list, still found by id
    contacts = client.get(r.headers["location"]).text
    assert "Moved 1." in contacts and RECIPIENT in contacts and f"/engine/opportunities/{w.x.oid}" in contacts
    assert "No match." in client.get("/contacts?q=nobody-matches-this").text


def test_an_unfinished_company_is_not_moved(u):
    u.db.run("UPDATE engine_research_campaigns SET config = config || '{\"upload\": true}'::jsonb WHERE id=%s", (u.x.cid,))
    client = TestClient(create_app(u.rt))
    page = client.get(f"/engine?campaign={u.x.cid}").text
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post(f"/engine/campaigns/{u.x.cid}/companies/move", data={"csrf": csrf, "companies": str(u.x.co)}, follow_redirects=False)
    assert "moved=0&kept=1" in r.headers["location"] and len(board.statuses(u.db, u.x.cid)) == 1
