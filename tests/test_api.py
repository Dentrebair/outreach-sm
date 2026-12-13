"""Operator interface: auth, CSRF, page rendering and approval/edit flows through HTTP."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.execution import messages as msg
from tests.conftest import make_settings
from tests.helpers import make_rt, seed_sendable



@pytest.fixture
def ui(db, policy):
    rt = make_rt(db, make_settings(), policy)
    client = TestClient(create_app(rt))
    return rt, client


def token(client, path="/"):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    m = re.search(r'name="csrf" value="([^"]+)"', r.text)
    return m.group(1) if m else client.cookies.get("csrf")


@pytest.mark.critical
def test_no_login_but_only_local_hosts_are_served(ui):
    rt, client = ui
    assert client.get("/").status_code == 200
    assert client.get("/", headers={"host": "127.0.0.1:8000"}).status_code == 200
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403          # DNS-rebinding style request


@pytest.mark.critical
def test_post_without_csrf_token_is_rejected(ui):
    rt, client = ui
    w = seed_sendable(rt, approve=False)
    client.get("/")
    r = client.post(f"/messages/{w['message_id']}/action", data={"action": "approve"})
    assert r.status_code == 403
    assert msg.active_approval(rt.db, w["message_id"]) is None


def test_all_pages_render(ui):
    rt, client = ui
    w = seed_sendable(rt)
    for path in ["/", "/campaigns/new", f"/campaigns/{w['campaign_id']}", f"/prospects/{w['prospect_id']}", "/contacts", "/outreach",
                 "/outreach?status=APPROVED", f"/messages/{w['message_id']}", "/mailboxes", "/learning"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:800])
    assert client.get(f"/campaigns/{w['campaign_id']}/export").headers["content-type"].startswith("application/vnd.openxml")


def test_message_page_shows_presend_checks(ui):
    rt, client = ui
    w = seed_sendable(rt)
    page = client.get(f"/messages/{w['message_id']}").text
    for name in ("opportunity_qualified", "automation_scope", "contact_verified", "not_suppressed", "evaluation_passed", "approval",
                 "content_matches_approval", "sending_limits", "mailbox_ready", "controls_permit", "not_duplicate", "jurisdiction_requirements"):
        assert name in page


def test_approve_and_edit_through_ui(ui):
    rt, client = ui
    rt.llm = None          # no evaluator available: the edited draft must stay unapprovable
    w = seed_sendable(rt, approve=False)
    csrf = token(client, f"/messages/{w['message_id']}")
    r = client.post(f"/messages/{w['message_id']}/action", data={"action": "approve", "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and msg.active_approval(rt.db, w["message_id"])["approved_by"] == "operator"
    r = client.post(f"/messages/{w['message_id']}/action", data={"action": "edit", "csrf": csrf, "subject": "New subject", "body": "New body " * 20},
                    follow_redirects=False)
    assert r.status_code == 303
    assert msg.active_approval(rt.db, w["message_id"]) is None
    m = rt.db.one("SELECT * FROM messages WHERE id=%s", (w["message_id"],))
    assert m["version"] == 2 and not m["evaluation_passed"]
    assert rt.db.one("SELECT COUNT(*) AS n FROM feedback WHERE category='OPERATOR_EDIT'")["n"] == 1
    r = client.post(f"/messages/{w['message_id']}/action", data={"action": "approve", "csrf": csrf})
    assert r.status_code == 409 and msg.active_approval(rt.db, w["message_id"]) is None


def test_create_campaign_and_controls(ui):
    rt, client = ui
    csrf = token(client, "/campaigns/new")
    r = client.post("/campaigns", data={"csrf": csrf, "name": "Diwali snacks", "industry": "packaged food", "geography": "IN, Bengaluru",
                                        "prospect_count": 5, "daily_send_limit": 30}, follow_redirects=False)
    assert r.status_code == 303
    c = rt.db.one("SELECT * FROM campaigns WHERE name='Diwali snacks'")
    assert c["status"] == "DRAFT" and c["params"]["geography"] == ["IN", "Bengaluru"] and c["daily_send_limit"] == 30
    client.post("/controls", data={"csrf": csrf, "action": "emergency_stop"})
    assert rt.repo.emergency_stopped()
    assert "Emergency stop is active" in client.get("/").text


def test_campaign_limit_above_ceiling_rejected(ui):
    rt, client = ui
    csrf = token(client, "/campaigns/new")
    with pytest.raises(Exception):
        client.post("/campaigns", data={"csrf": csrf, "name": "x", "industry": "y", "daily_send_limit": 100})
    assert rt.db.one("SELECT COUNT(*) AS n FROM campaigns WHERE name='x'")["n"] == 0


@pytest.mark.critical
def test_refusals_render_as_a_page_with_a_way_back_and_never_for_a_foreign_host(ui):
    rt, client = ui
    r = client.post("/campaigns", data={"name": "x"}, headers={"referer": "http://testserver/campaigns/new"},
                    follow_redirects=False)                          # D-081: back to the form, the message at its top
    assert r.status_code == 303 and r.headers["location"] == "/campaigns/new" and "flash" in r.headers["set-cookie"]
    page = client.get("/campaigns/new")
    assert '<div class="banner bad" role="alert">CSRF token missing or invalid; reload the page' in page.text
    assert 'role="alert"' not in client.get("/campaigns/new").text                     # shown once
    r = client.post("/campaigns", data={"name": "x"})                                  # no page to go back to
    assert r.status_code == 403 and "CSRF token missing or invalid. Reload the page" in r.text   # D-093: no semicolons on screen
    r = client.get("/no-such-page")
    assert r.status_code == 404 and "Page not found" in r.text and "<h1>" in r.text
    for path in ("/", "/no-such-page"):                       # the UI is never rendered for another host
        r = client.get(path, headers={"host": "evil.example"})
        assert r.status_code in (403, 404) and r.headers["content-type"].startswith("text/plain") and "<html" not in r.text


def test_shell_has_a_banner_favicon_and_a_theme_switch_hidden_without_scripts(ui):
    rt, client = ui
    page = client.get("/").text
    assert '<header class="sidebar">' in page and "<aside" not in page
    assert '<button type="button" class="secondary theme-toggle" id="theme-toggle" aria-pressed="false" hidden>' in page
    assert '<script src="/static/theme.js"></script>' in page and '<script src="/static/app.js" defer></script>' in page
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon"


def test_system_text_is_shown_as_sentences_without_semicolons():
    """D-093: the operator asked for no semicolons on screen; system messages become sentences."""
    from dentrebair.api.presentable import prose
    assert prose("checking whether they are on LinkedIn; the LinkedIn step runs every 2 minutes") == \
        "Checking whether they are on LinkedIn. The LinkedIn step runs every 2 minutes"
    assert prose("2 quote not on its page; 1 page could not be opened;") == "2 quote not on its page. 1 page could not be opened"
    assert prose(None) == ""
