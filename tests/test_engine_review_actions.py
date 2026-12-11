"""The review page's regenerate and send buttons (operator, 2026-12-11).

Regenerate runs at once (no worker needed) and asks the model for clearly different wording; the connection note and
the first message can each be regenerated on their own, the other kept exactly. Each finished request can be asked
again. The send icons run the same checks as everything else: the LinkedIn one moves this prospect's next LinkedIn step
now, the email one is the normal send.

Synthetic fixtures; the model is scripted, ReachHunt a fake and the mailbox `FakeTransport`.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.engine import drafts as dr
from dentrebair.engine.linkedin_texts import KIND, queue_texts
from tests.test_engine_linkedin import ActivityClient, chosen  # noqa: F401
from tests.test_engine_linkedin_send import build, li, written  # noqa: F401
from tests.test_engine_linkedin_texts import MESSAGE, NOTE, give_recipient, planned, run_texts, texts  # noqa: F401
from tests.test_engine_outreach import draft_of, outreach  # noqa: F401
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401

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


def test_the_linkedin_send_icon_waits_for_approval(db, policy, written):
    w = build(db, policy, written, approve=False)
    client, html, csrf = page(w)
    assert 'title="Approve the LinkedIn DM first"' in html
    r = client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin"}, follow_redirects=False)
    assert r.status_code == 409 and not w.rh.client.campaigns


def test_the_linkedin_send_icon_sends_the_request_now(db, policy, written, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.in_working_hours", lambda *a: True)
    w = build(db, policy, written)
    client, html, csrf = page(w)
    assert 'aria-label="Send the connection request now"' in html
    r = client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin"}, follow_redirects=False)
    assert r.status_code == 303
    assert [c for c in w.rh.client.calls if c[0] == "start_campaign"] and li(db, w.x.oid)["state"] != "planned"


def test_the_linkedin_send_icon_reports_why_nothing_went(db, policy, written, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.in_working_hours", lambda *a: False)
    w = build(db, policy, written)
    client, _, csrf = page(w)
    r = client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin"}, follow_redirects=False)
    assert r.status_code == 409 and "Not sent yet: waiting for" in r.text and not w.rh.client.campaigns


def test_the_email_send_icon_appears_once_the_email_is_approved(db, policy, written):
    w = build(db, policy, written, approve=False)
    give_recipient(db, w.x)
    client, html, _ = page(w)
    assert 'title="Approve the email first"' in html
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator")
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    assert 'class="icon-btn send"' in html and 'name="send_hash"' in html and 'title="Approve the email first"' not in html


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


def test_each_linkedin_text_has_its_own_send_icon(db, policy, written, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.in_working_hours", lambda *a: True)
    w = build(db, policy, written)
    client, html, csrf = page(w)
    assert 'aria-label="Send the connection request with this note now"' in html
    assert 'title="Goes with the connection request: ReachHunt sends it as soon as they accept"' in html
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "part": "linkedin_message"})
    assert r.status_code == 409 and "as soon as they accept" in r.text and not w.rh.client.campaigns
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "part": "linkedin_note"})
    assert r.status_code == 303 and [c for c in w.rh.client.calls if c[0] == "start_campaign"]
    r = client.post(f"/engine/drafts/{w.x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "send_linkedin", "part": "linkedin_note"})
    assert r.status_code == 409 and "already gone" in r.text


def test_the_page_locks_the_linkedin_texts_once_the_request_has_gone(db, policy, written, monkeypatch):
    monkeypatch.setattr("dentrebair.engine.linkedin_send.in_working_hours", lambda *a: True)
    w = build(db, policy, written)
    client, _, csrf = page(w)
    client.post(f"/engine/drafts/{w.x.did}/action", data={"csrf": csrf, "action": "send_linkedin", "part": "linkedin_note"})
    html = client.get(f"/engine/opportunities/{w.x.oid}").text
    assert "ReachHunt holds the first message" in html and 'name="li_note"' not in html
    assert 'aria-label="Regenerate the connection note only"' not in html
