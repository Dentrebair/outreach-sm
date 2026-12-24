"""The review page's regenerate and send buttons (operator, 2026-12-11).

Regenerate runs at once (no worker needed) and asks the model for clearly different wording; the connection note and
the first message can each be regenerated on their own, the other kept exactly. Each finished request can be asked
again. Send is the approval of the version on screen (D-066) and runs the same checks as everything else: the LinkedIn one
moves this prospect's next LinkedIn step now; the email one sends now, asks for a missing address first, or on the
LinkedIn route approves the email to go when the wait ends. Edit opens one part in place.

Synthetic fixtures; the model is scripted, ReachHunt a fake and the mailbox `FakeTransport`.
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.engine import drafts as dr
from dentrebair.engine.linkedin_texts import KIND, queue_texts
from tests.test_engine_linkedin import ActivityClient, chosen  # noqa: F401
from tests.test_engine_linkedin_send import build, go, iso, li, written  # noqa: F401
from tests.test_engine_linkedin_texts import MESSAGE, NOTE, give_recipient, planned, run_texts, texts  # noqa: F401
from tests.engine_kit import DOMAIN, draft_of, outreach  # noqa: F401
from tests.engine_kit import work  # noqa: F401

pytestmark = pytest.mark.critical

NEW_NOTE = "Hello Sara, your team prepares each quote by hand. I help small firms with quoting and would like to connect."
NEW_MESSAGE = "Thanks for connecting, Sara.\n\nYour site says quotes are prepared manually. Would one request form help?"


def recording(note=NOTE, message=MESSAGE):
    seen: list[str] = []
    inner = texts(note=note, message=message)

    def fn(user):
        seen.append(user)
        return inner(user)
    return fn, seen


def page(w):
    client = TestClient(create_app(w.rt))
    client.app.state.engine = w.x.rt                     # the scripted model, never a real one
    client.app.state.outreach_deps = lambda: (w.rh, w.s)
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    return client, html, html.split('name="csrf" value="', 1)[1].split('"', 1)[0]


def test_regenerating_the_note_only_keeps_the_first_message(db, written):
    x = written
    x.llm.responses["engine_linkedin"], seen = recording(note=NEW_NOTE, message="Something else entirely?")
    queue_texts(db, x.did, actor="operator", again=True, only="note")
    run_texts(db, x)
    d = draft_of(db, x.oid)
    assert (d["linkedin_note"], d["linkedin_message"]) == (NEW_NOTE, MESSAGE)
    assert "Write a new connection note only" in seen[0] and "clearly different wording" in seen[0]


def test_regenerating_the_message_only_keeps_the_note(db, written):
    x = written
    x.llm.responses["engine_linkedin"], seen = recording(note="Hi Sara, a different note the app must not keep.", message=NEW_MESSAGE)
    queue_texts(db, x.did, actor="operator", again=True, only="message")
    run_texts(db, x)
    d = draft_of(db, x.oid)
    assert (d["linkedin_note"], d["linkedin_message"]) == (NOTE, NEW_MESSAGE)
    assert "Write a new first message only" in seen[0]


def test_each_finished_regenerate_can_be_asked_again(db, written):
    x = written
    v = draft_of(db, x.oid)["version"]
    for note in (NEW_NOTE, NOTE.replace("Hi Sara", "Good day Sara")):
        x.llm.responses["engine_linkedin"] = texts(note=note)
        first = queue_texts(db, x.did, actor="operator", again=True, only="note")
        assert first["queued"] is True
        assert queue_texts(db, x.did, actor="operator", again=True, only="note")["task_id"] == first["task_id"]  # double click
        run_texts(db, x)
    d = draft_of(db, x.oid)
    assert d["version"] == v + 2 and d["linkedin_note"].startswith("Good day Sara")


def test_the_page_regenerates_one_text_at_once(db, policy, written):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    assert 'aria-label="Regenerate the connection note only"' in html and 'aria-label="Regenerate the first message only"' in html
    w.x.llm.responses["engine_linkedin"] = texts(message=NEW_MESSAGE)
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "regenerate", "part": "linkedin_message"})
    assert r.status_code == 303
    d = draft_of(db, w.x.oid)
    assert (d["linkedin_note"], d["linkedin_message"]) == (NOTE, NEW_MESSAGE)
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE kind=%s AND status='queued'", (KIND,))["n"] == 0
    assert 'aria-label="Regenerate the LinkedIn DM"' in client.get(f"/engine/opportunities/{w.x.oid}").text   # still there


def seen_of(html):
    return html.split('name="seen" value="', 1)[1].split('"', 1)[0]


def test_the_page_has_no_approve_button(db, policy, written):
    w = build(db, policy, written, approve=False)
    _, html, _ = page(w)
    assert 'aria-label="Approve' not in html and 'value="approve"' not in html
    assert 'aria-label="Send the connection request with this note now"' in html and 'class="rail"' in html


def test_the_linkedin_send_approves_the_texts_on_screen(db, policy, written, monkeypatch):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "seen": "0" * 64})
    assert r.status_code == 409 and "changed since you opened it" in r.text and not w.rh.client.campaigns
    assert dr.active_approval(db, w.x.did, "linkedin") is None
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    assert r.status_code == 303 and dr.active_approval(db, w.x.did, "linkedin")["approved_by"] == "operator"
    assert [c for c in w.rh.client.calls if c[0] == "start_campaign"] and li(db, w.x.oid)["state"] != "planned"
    assert dr.active_approval(db, w.x.did) is None                    # the email keeps its own Send
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    assert r.status_code == 409 and "already gone" in r.text


def test_the_linkedin_send_icon_reports_why_nothing_went(db, policy, written, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.live_permitted", lambda sender: (False, "live sending is off"))
    w = build(db, policy, written)
    client, html, csrf = page(w)
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    assert r.status_code == 409 and "Not sent: Live sending is off" in r.text and not w.rh.client.campaigns


def test_the_email_send_on_the_linkedin_route_approves_it_for_later(db, policy, written):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    assert 'aria-label="Send the email when LinkedIn gets no answer"' in html and 'name="email" required' not in html
    r = client.post(f"/engine/drafts/{w.x.did}/send", data={"csrf": csrf, "seen": seen_of(html)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("?done=email_queued#email-head")
    assert dr.active_approval(db, w.x.did) is not None and w.t.calls == []
    after = client.get(r.headers["location"].split("#")[0]).text
    assert "The email goes on its own if LinkedIn gets no answer" in after
    assert 'title="Sent: it goes on its own if LinkedIn gets no answer"' in after


def test_send_now_on_the_controls_page_sends_the_email_at_once_on_the_linkedin_route(db, policy, written):
    """D-105: with Send now chosen, the email does not wait for LinkedIn; it asks for an address if there is none."""
    w = build(db, policy, written, live=False, approve=False)
    client, html, csrf = page(w)
    ctl = client.get("/mailboxes").text
    assert "Email after a LinkedIn request" in ctl and 'value="24" class="" aria-pressed="true"' in ctl
    assert client.post("/controls", data={"csrf": csrf, "action": "email_wait", "hours": "7"}).status_code == 422
    r = client.post("/controls", data={"csrf": csrf, "action": "email_wait", "hours": "0"}, follow_redirects=False)
    assert r.status_code == 303 and 'value="0" class="" aria-pressed="true"' in client.get("/mailboxes").text
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    assert "when LinkedIn gets no answer" not in html and 'name="email" required' in html
    r = client.post(f"/engine/drafts/{w.x.did}/send", follow_redirects=False,
                    data={"csrf": csrf, "seen": seen_of(html), "email": f"sara.haddad@{DOMAIN}"})
    assert r.status_code == 303 and "email_queued" not in r.headers["location"], r.text[:300]
    assert [o["status"] for o in db.all("SELECT status FROM outbox WHERE engine_draft_id=%s", (w.x.did,))] == ["DRY_RUN_RECORDED"]
    assert li(db, w.x.oid)["route"] == "linkedin"                     # LinkedIn carries on


def test_the_email_send_asks_for_a_missing_recipient_first(db, policy, written):
    w = build(db, policy, written, live=False, approve=False)
    db.run("UPDATE engine_linkedin_outreach SET route='email', state='emailing' WHERE opportunity_id=%s", (w.x.oid,))
    client, html, csrf = page(w)
    assert 'name="email" required' in html and "Who gets it?" in html
    r = client.post(f"/engine/drafts/{w.x.did}/send", data={"csrf": csrf, "seen": seen_of(html)}, follow_redirects=False)
    assert r.status_code == 409 and "there is no recipient yet" in r.text
    assert dr.active_approval(db, w.x.did) is None and not db.all("SELECT 1 FROM outbox WHERE engine_draft_id=%s", (w.x.did,))
    r = client.post(f"/engine/drafts/{w.x.did}/send", follow_redirects=False,
                    data={"csrf": csrf, "seen": seen_of(html), "email": f"sara.haddad@{DOMAIN}"})
    assert r.status_code == 303, r.text[:300]
    assert draft_of(db, w.x.oid)["recipient"] == f"sara.haddad@{DOMAIN}"
    assert [o["status"] for o in db.all("SELECT status FROM outbox WHERE engine_draft_id=%s", (w.x.did,))] == ["DRY_RUN_RECORDED"]


def test_edit_opens_one_part_in_place(db, policy, written):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    assert 'name="li_note"' not in html and 'name="body"' not in html
    assert f'href="/engine/opportunities/{w.x.oid}?edit=email#email-head"' in html
    email = client.get(f"/engine/opportunities/{w.x.oid}?edit=email").text
    assert 'name="body"' in email and 'form="edit-email"' in email and 'name="li_note"' not in email
    linkedin = client.get(f"/engine/opportunities/{w.x.oid}?edit=linkedin").text
    assert 'name="li_note"' in linkedin and 'name="body"' not in linkedin
    before = draft_of(db, w.x.oid)
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "edit", "li_note": NEW_NOTE})
    after = draft_of(db, w.x.oid)
    assert r.status_code == 303 and after["linkedin_note"] == NEW_NOTE
    assert (after["subject"], after["body"], after["linkedin_message"]) == (before["subject"], before["body"], MESSAGE)


def test_the_image_box_applies_itself(db, policy, written):
    w = build(db, policy, written, approve=False)
    _, html, _ = page(w)
    form = html.split('class="image-pick"', 1)[1].split("</form>", 1)[0]
    assert "data-autosubmit" in form and "<noscript>" in form and "Save" not in form


def test_a_failed_regenerate_can_be_asked_again(db, written):
    x = written
    x.llm.responses["engine_linkedin"] = texts(note="too short")                 # the model's answer is refused
    queue_texts(db, x.did, actor="operator", again=True, only="note")
    run_texts(db, x)
    assert draft_of(db, x.oid)["linkedin_note"] == NOTE
    x.llm.responses["engine_linkedin"] = texts(note=NEW_NOTE)
    assert queue_texts(db, x.did, actor="operator", again=True, only="note")["queued"] is True
    run_texts(db, x)
    assert draft_of(db, x.oid)["linkedin_note"] == NEW_NOTE


def test_the_page_locks_the_linkedin_texts_once_the_request_has_gone(db, policy, written, monkeypatch):
    w = build(db, policy, written)
    client, html, csrf = page(w)
    client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    assert "Waiting for ReachHunt" in html and "not sent it to LinkedIn yet" in html      # D-085: not Sent yet
    assert "?edit=linkedin" not in html and 'aria-label="Regenerate the connection note only"' not in html
    now = dt.datetime.now(dt.timezone.utc)
    w.rh.client.target.update(nextActionAt=iso(now + dt.timedelta(hours=1)))
    go(w, now)
    assert li(db, w.x.oid)["waiting_for"] == f"ReachHunt to send the connection request, planned for {now + dt.timedelta(hours=1):%d %b %H:%M} UTC"
    w.rh.client.target.update(invitedAt=iso(now), inviteState="pending")
    go(w, now + dt.timedelta(minutes=2))
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    assert "ReachHunt holds the first message" in html and "Waiting for ReachHunt" not in html


def test_the_email_points_are_short_and_find_email_runs_at_once(db, policy, written):
    from tests.test_engine_email_lookup import FakeReachHunt
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    points = html.split('id="email-head"', 1)[1].split("</dl>", 1)[0]
    assert 'aria-label="Find email"' in points and "Words</span>" in points and "Version" not in points
    assert "next mailbox in rotation" not in points and "LinkedIn first; email if no answer" in points
    client.app.state.outreach_deps = lambda: (FakeReachHunt(), w.s)
    r = client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "find_email"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT status FROM engine_email_lookups WHERE opportunity_id=%s", (w.x.oid,))["status"] == "adding"
    points = client.get(f"/engine/opportunities/{w.x.oid}").text.split('id="email-head"', 1)[1].split("</dl>", 1)[0]
    assert '<progress max="6" value="3"' in points and "Adding them on ReachHunt" in points
    assert "Searching ReachHunt, step" not in points and 'aria-label="Check again"' in points
    assert "lookup-orange" in points                          # D-119: red to start, orange while working
    colour = {}
    for status, email in (("queued", None), ("not_found", None), ("failed", None), ("found", f"sara@{DOMAIN}")):
        db.run("UPDATE engine_email_lookups SET status=%s, email=%s, email_status='VALID' WHERE opportunity_id=%s",
               (status, email, w.x.oid))
        html = client.get(f"/engine/opportunities/{w.x.oid}").text.split('id="email-head"', 1)[1].split("</dl>", 1)[0]
        colour[status] = next(c for c in ("lookup-red", "lookup-orange", "lookup-green") if c in html)
    assert colour == {"queued": "lookup-red", "not_found": "lookup-red", "failed": "lookup-red", "found": "lookup-green"}
    assert "Email found" in html and f"sara@{DOMAIN}" in html and "being added" not in points
    # D-120: FullEnrich's search has two steps and names itself
    db.run("UPDATE engine_email_lookups SET provider='fullenrich', status='finding', email=NULL WHERE opportunity_id=%s",
           (w.x.oid,))
    html = client.get(f"/engine/opportunities/{w.x.oid}").text.split('id="email-head"', 1)[1].split("</dl>", 1)[0]
    assert '<progress max="4" value="3"' in html and "FullEnrich is searching" in html and "lookup-orange" in html
    assert "Email search on FullEnrich" in html


# ================================================================ D-117: emails not sent yet, sent from the dashboard
def test_the_dashboard_lists_emails_not_sent_and_sends_the_ticked_ones(db, policy, written):
    from dentrebair.engine import dashboard as dash
    w = build(db, policy, written, live=False, approve=False)
    client, html, csrf = page(w)
    [u] = dash.unsent(db)
    assert (str(u["draft_id"]), u["sendable"], u["why"]) == (str(w.x.did), False, "No address yet")
    board = client.get("/dashboard").text
    assert "Not emailed yet" in board and "No address yet" in board and 'name="drafts"' not in board   # nothing to tick

    dr.set_recipient(db, w.x.rt.cfg, w.x.did, email=f"sara.haddad@{DOMAIN}", actor="test")
    client.post("/controls", data={"csrf": csrf, "action": "email_wait", "hours": "0"})          # Send now
    board = client.get("/dashboard").text
    assert f'name="drafts" value="{w.x.did}"' in board and "Send selected" in board
    seen = board.split(f'name="seen_{w.x.did}" value="', 1)[1].split('"', 1)[0]
    r = client.post("/dashboard/send-emails", data={"csrf": csrf, "drafts": [str(w.x.did)], f"seen_{w.x.did}": seen},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard#not-emailed"
    assert "1 recorded as a dry run" in client.get("/dashboard").text
    assert [o["status"] for o in db.all("SELECT status FROM outbox WHERE engine_draft_id=%s", (w.x.did,))] == ["DRY_RUN_RECORDED"]


def test_a_changed_email_is_not_sent_from_the_dashboard_and_says_why(db, policy, written):
    w = build(db, policy, written, live=False, approve=False)
    client, html, csrf = page(w)
    dr.set_recipient(db, w.x.rt.cfg, w.x.did, email=f"sara.haddad@{DOMAIN}", actor="test")
    client.post("/controls", data={"csrf": csrf, "action": "email_wait", "hours": "0"})
    r = client.post("/dashboard/send-emails", data={"csrf": csrf, "drafts": [str(w.x.did)], f"seen_{w.x.did}": "stale"},
                    follow_redirects=False)
    assert r.status_code == 303
    page_after = client.get("/dashboard").text
    assert "1 not sent:" in page_after and "changed since you opened it" in page_after and not db.all("SELECT 1 FROM outbox WHERE engine_draft_id=%s", (w.x.did,))
    assert client.post("/dashboard/send-emails", data={"csrf": csrf}, follow_redirects=False).status_code in (303, 422)


# ---------------------------------------------------------------- D-131: Send selected on the list page
def test_send_selected_sends_linkedin_and_email_for_the_ticked_companies(db, policy, written, monkeypatch):
    from urllib.parse import unquote
    monkeypatch.setattr("dentrebair.cli.wake_worker", lambda: None)
    w = build(db, policy, written, approve=False)
    client, _, csrf = page(w)
    d = db.one("SELECT campaign_id, company_id FROM engine_drafts WHERE id=%s", (w.x.did,))
    cid, co = d["campaign_id"], d["company_id"]
    html = client.get(f"/engine?campaign={cid}").text
    assert "Send selected" in html and 'name="channels" value="linkedin"' in html and 'name="channels" value="email"' in html
    seen = html.split(f'name="seen_{co}" value="', 1)[1].split('"', 1)[0]
    form = {"csrf": csrf, "companies": str(co), "channels": ["linkedin", "email"]}
    r = client.post(f"/engine/campaigns/{cid}/send", data={**form, f"seen_{co}": "0" * 64}, follow_redirects=False)
    note = unquote(r.headers["location"])
    assert "2 not sent" in note and not w.rh.client.campaigns                       # a changed draft is never sent unseen
    from dentrebair.engine import send_batches as sb
    assert all("changed since you opened it" in i["detail"] for i in sb.progress(db, cid)["items"])
    r = client.post(f"/engine/campaigns/{cid}/send", data={**form, f"seen_{co}": seen}, follow_redirects=False)
    note = unquote(r.headers["location"])
    assert r.status_code == 303 and "2 sending" in note and "refused=0" in note
    assert li(db, w.x.oid)["state"] != "planned" and dr.active_approval(db, w.x.did) is not None   # the email is approved too
    r = client.post(f"/engine/campaigns/{cid}/send", data={**form, "channels": ["linkedin"], f"seen_{co}": seen},
                    follow_redirects=False)
    assert "1 already done earlier, nothing redone" in unquote(r.headers["location"])  # never twice (D-140: says so)


def test_send_selected_needs_a_channel_and_a_company(db, policy, written):
    w = build(db, policy, written, approve=False)
    client, _, csrf = page(w)
    cid = db.one("SELECT campaign_id FROM engine_drafts WHERE id=%s", (w.x.did,))["campaign_id"]
    r = client.post(f"/engine/campaigns/{cid}/send", data={"csrf": csrf, "channels": "email"}, follow_redirects=False)
    assert r.status_code == 400 and "tick the companies" in r.text.lower()
    r = client.post(f"/engine/campaigns/{cid}/send", data={"csrf": csrf, "companies": str(w.x.co)}, follow_redirects=False)
    assert r.status_code == 400 and "linkedin dm, email or both" in r.text.lower() and not w.rh.client.campaigns


# ---------------------------------------------------------------- D-132: the Sent page
def test_the_sent_page_switches_views_and_emails_the_linkedin_ones(db, policy, written, monkeypatch):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    assert li(db, w.x.oid)["state"] != "planned"
    page_li = client.get("/sent").text
    assert 'aria-label="Show sent"' in page_li and "LinkedIn DMs <b>1</b>" in page_li and "Emails <b>0</b>" in page_li
    assert "Send emails to selected" in page_li and "No address yet" in page_li and 'name="drafts"' not in page_li
    dr.set_recipient(db, w.x.rt.cfg, w.x.did, email=f"sara.haddad@{DOMAIN}", actor="test")
    page_li = client.get("/sent?view=linkedin").text
    assert "Select all not emailed (1)" in page_li and f'name="drafts" value="{w.x.did}"' in page_li
    seen = page_li.split(f'name="seen_{w.x.did}" value="', 1)[1].split('"', 1)[0]
    r = client.post("/dashboard/send-emails", follow_redirects=False,
                    data={"csrf": csrf, "drafts": str(w.x.did), f"seen_{w.x.did}": seen, "next": "/sent?view=linkedin"})
    assert r.status_code == 303 and r.headers["location"] == "/sent?view=linkedin"
    assert dr.active_approval(db, w.x.did) is not None                       # approved: it goes as the wait setting says
    r = client.post("/dashboard/send-emails", follow_redirects=False,
                    data={"csrf": csrf, "drafts": str(w.x.did), f"seen_{w.x.did}": seen, "next": "//evil.example/x"})
    assert r.headers["location"] == "/dashboard#not-emailed"                  # never sent off-site
    page_em = client.get("/sent?view=email").text
    assert 'href="/sent?view=email" aria-current="page"' in page_em and ("No emails sent yet" in page_em or "Follow-ups" in page_em)


def test_send_waits_its_turn_and_sent_matches_the_sent_page(db, policy, written):
    """D-133: Send inside the 10 to 17 minute gap queues the request (a notice, not an error); once it went, the company is
    under Sent on Ranked opportunities, the same as on the Sent page."""
    from dentrebair.engine import board
    from tests.test_engine_linkedin_send import _same_person_in_another_list
    w = build(db, policy, written, approve=False)
    cid = db.one("SELECT campaign_id FROM engine_opportunities WHERE id=%s", (w.x.oid,))["campaign_id"]
    _same_person_in_another_list(db, w.x, state="withdrawn")               # a request went a minute ago
    db.run("UPDATE engine_linkedin_outreach SET inviting_at=now() - interval '1 minute' WHERE rh_campaign_id='camp-other'")
    mine = lambda: next(s for s in board.statuses(db, cid) if str(s.opportunity["id"]) == str(w.x.oid))  # noqa: E731
    assert mine().bucket != "sent"
    client, html, csrf = page(w)
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "seen": seen_of(html)})
    assert r.status_code == 303 and r.headers["location"].endswith("?done=linkedin_queued")
    assert "Approved and queued" in client.get(r.headers["location"]).text
    assert li(db, w.x.oid)["state"] == "planned" and dr.active_approval(db, w.x.did, part="linkedin") is not None
    db.run("UPDATE engine_linkedin_outreach SET inviting_at=now() - interval '1 hour' WHERE state='withdrawn'")
    go(w, dt.datetime.now(dt.timezone.utc))                                 # the worker's next run: its turn now
    assert li(db, w.x.oid)["state"] == "inviting", li(db, w.x.oid)["waiting_for"]
    assert mine().bucket == "sent"
    assert "LinkedIn DMs <b>1</b>" in client.get("/sent").text
