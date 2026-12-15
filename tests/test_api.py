"""Operator interface: auth, CSRF, page rendering and approval/edit flows through HTTP."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from tests.conftest import make_settings
from tests.helpers import make_rt



@pytest.fixture
def ui(db, policy):
    rt = make_rt(db, make_settings(), policy)
    client = TestClient(create_app(rt))
    return rt, client


def token(client, path="/engine"):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    m = re.search(r'name="csrf" value="([^"]+)"', r.text)
    return m.group(1) if m else client.cookies.get("csrf")


@pytest.mark.critical
def test_no_login_but_only_local_hosts_are_served(ui):
    rt, client = ui
    assert client.get("/engine").status_code == 200
    assert client.get("/engine", headers={"host": "127.0.0.1:8000"}).status_code == 200
    assert client.get("/engine", headers={"host": "evil.example"}).status_code == 403    # DNS-rebinding style request


def test_home_opens_ranked_opportunities(ui):
    rt, client = ui
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/engine"


@pytest.mark.critical
def test_post_without_csrf_token_is_rejected(ui):
    rt, client = ui
    client.get("/mailboxes")
    r = client.post("/controls", data={"action": "emergency_stop"})
    assert r.status_code == 403 and not rt.repo.emergency_stopped()


def test_all_pages_render(ui):
    rt, client = ui
    for path in ["/engine", "/engine/upload", "/dashboard", "/followups", "/contacts", "/mailboxes", "/usage"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:800])


def test_old_pipeline_pages_are_gone(ui):
    rt, client = ui
    for path in ["/campaigns/new", "/outreach", "/learning", "/playbooks"]:
        assert client.get(path).status_code == 404, path


def test_emergency_stop_from_the_controls(ui):
    rt, client = ui
    csrf = token(client, "/mailboxes")
    r = client.post("/controls", data={"csrf": csrf, "action": "emergency_stop"}, follow_redirects=False)
    assert r.status_code == 303 and rt.repo.emergency_stopped()
    assert "Emergency stop is active" in client.get("/engine").text


@pytest.mark.critical
def test_controls_never_redirect_off_the_site(ui):
    rt, client = ui
    csrf = token(client, "/mailboxes")
    for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example"):
        r = client.post("/controls", data={"csrf": csrf, "action": "emergency_stop", "next": bad}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/") and "evil" not in r.headers["location"], bad


@pytest.mark.critical
def test_refusals_render_as_a_page_with_a_way_back_and_never_for_a_foreign_host(ui):
    rt, client = ui
    r = client.post("/controls", data={"action": "emergency_stop"}, headers={"referer": "http://testserver/mailboxes"},
                    follow_redirects=False)                          # D-081: back to the form, the message at its top
    assert r.status_code == 303 and r.headers["location"] == "/mailboxes" and "flash" in r.headers["set-cookie"]
    page = client.get("/mailboxes")
    assert '<div class="banner bad" role="alert">CSRF token missing or invalid; reload the page' in page.text
    assert 'role="alert"' not in client.get("/mailboxes").text                         # shown once
    r = client.post("/controls", data={"action": "emergency_stop"})                    # no page to go back to
    assert r.status_code == 403 and "CSRF token missing or invalid. Reload the page" in r.text   # D-093: no semicolons on screen
    r = client.get("/no-such-page")
    assert r.status_code == 404 and "Page not found" in r.text and "<h1>" in r.text
    for path in ("/engine", "/no-such-page"):                 # the UI is never rendered for another host
        r = client.get(path, headers={"host": "evil.example"})
        assert r.status_code in (403, 404) and r.headers["content-type"].startswith("text/plain") and "<html" not in r.text


def test_shell_has_a_banner_favicon_and_a_theme_switch_hidden_without_scripts(ui):
    rt, client = ui
    page = client.get("/engine").text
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


def test_security_headers_and_no_redirect_off_site_from_an_error(ui):
    """Cleanup (D-118): framing and sniffing are refused on every page; a refused form never sends the browser to
    another site, even when its Referer says "//other.site"."""
    _, client = ui
    r = client.get("/engine")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    token = client.cookies.get("csrf")
    r = client.post("/controls", data={"action": "bogus", "csrf": token}, follow_redirects=False,
                    headers={"referer": "http://testserver//evil.example/x"})
    assert "evil.example" not in r.headers.get("location", "")
