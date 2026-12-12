"""D-065: password login for the operator UI served beyond this machine (Railway)."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from dentrebair.api import auth
from dentrebair.api.app import create_app
from tests.conftest import make_settings
from tests.helpers import make_rt

PASSWORD = "correct horse battery"
HOST = "dentrebair.up.railway.app"


@pytest.fixture(scope="module")
def stored():
    return auth.hash_password(PASSWORD)


@pytest.fixture
def site(db, policy, stored):
    rt = make_rt(db, make_settings(operator_password_hash=stored, public_hostname=HOST, session_secret="s" * 32), policy)
    return rt, TestClient(create_app(rt), base_url=f"https://{HOST}")


def csrf_of(r) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def sign_in(client, password=PASSWORD, nxt="/"):
    page = client.get("/login")
    return client.post("/login", data={"csrf": csrf_of(page), "password": password, "next": nxt}, follow_redirects=False)


@pytest.mark.critical
def test_the_password_is_stored_only_as_a_hash(stored):
    assert PASSWORD not in stored and "$" not in stored and stored.startswith("scrypt:")
    assert auth.verify_password(PASSWORD, stored)
    assert not auth.verify_password(PASSWORD + "x", stored)
    assert not auth.verify_password(PASSWORD, "garbage")
    with pytest.raises(ValueError):
        auth.hash_password("short")


@pytest.mark.critical
def test_every_page_needs_a_login_when_a_password_is_set(site):
    rt, client = site
    for path in ("/", "/engine", "/mailboxes", "/usage"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    r = client.post("/emergency-stop", data={"state": "off"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/healthz").text == "ok"                       # Railway's health check needs no login
    assert client.get("/static/app.css").status_code == 200


@pytest.mark.critical
def test_a_wrong_password_is_refused_and_audited(site, db):
    rt, client = site
    r = sign_in(client, "not the password")
    assert r.status_code == 401 and "not right" in r.text
    assert auth.SESSION_COOKIE not in r.cookies
    assert client.get("/", follow_redirects=False).status_code == 303
    assert db.one("SELECT count(*) AS n FROM audit_log WHERE action='login:failed'")["n"] == 1


@pytest.mark.critical
def test_the_right_password_opens_the_app_on_the_public_hostname(site):
    rt, client = site
    r = sign_in(client, nxt="/engine")
    assert r.status_code == 303 and r.headers["location"] == "/engine"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower()
    page = client.get("/")
    assert page.status_code == 200 and "Sign out" in page.text


@pytest.mark.critical
def test_after_login_redirects_stay_on_this_site(site):
    rt, client = site
    for bad in ("//evil.example/", "https://evil.example/", "/\\evil.example"):
        assert sign_in(client, nxt=bad).headers["location"] == "/"


def test_sign_in_returns_to_the_page_with_its_query(site):
    """The company page needs ?campaign=; signing in must not drop it (a 422 on Railway)."""
    from urllib.parse import parse_qs, urlparse
    rt, client = site
    r = client.get("/engine/companies/abc?campaign=def&x=1", follow_redirects=False)
    nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    assert nxt == "/engine/companies/abc?campaign=def&x=1"
    assert sign_in(client, nxt=nxt).headers["location"] == nxt


@pytest.mark.critical
def test_other_hosts_are_still_refused_with_login_on(site):
    rt, client = site
    sign_in(client)
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/login", headers={"host": "evil.example"}).status_code == 403


@pytest.mark.critical
def test_repeated_wrong_passwords_are_slowed_down(site):
    rt, client = site
    for _ in range(auth.MAX_FAILS_PER_CLIENT):
        assert sign_in(client, "wrong").status_code == 401
    r = sign_in(client)                                               # even the right password waits now
    assert r.status_code == 429 and "15 minutes" in r.text


@pytest.mark.critical
def test_a_forged_or_expired_session_is_refused(site):
    rt, client = site
    client.get("/", follow_redirects=False)                           # the login settings load on first use
    secret = client.app.state.login["secret"]
    good = auth.make_session(secret)
    assert auth.session_valid(secret, good)
    assert not auth.session_valid(secret, good[:-2] + "xx")
    assert not auth.session_valid(b"other secret", good)
    assert not auth.session_valid(secret, auth.make_session(secret, now=0))       # expired long ago
    client.cookies.set(auth.SESSION_COOKIE, good[:-2] + "xx")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_sign_out_ends_the_session(site):
    rt, client = site
    sign_in(client)
    page = client.get("/")
    r = client.post("/logout", data={"csrf": csrf_of(page)}, follow_redirects=False)
    assert r.headers["location"] == "/login"
    client.cookies.delete(auth.SESSION_COOKIE)
    assert client.get("/", follow_redirects=False).status_code == 303


@pytest.mark.critical
def test_without_a_password_the_ui_stays_local_only(db, policy):
    rt = make_rt(db, make_settings(public_hostname=HOST), policy)
    client = TestClient(create_app(rt))
    assert client.get("/").status_code == 200                         # unchanged local behaviour
    assert client.get("/", headers={"host": HOST}).status_code == 403  # a public name alone opens nothing
    assert client.get("/login", follow_redirects=False).status_code == 303
