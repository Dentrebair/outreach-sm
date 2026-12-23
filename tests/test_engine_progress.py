"""D-070: where each task stands in the queue, whether a worker is taking work, what the operator has to do, the
list's progress bar, and settling a 'may be the same business' flag. Companies are synthetic fixtures; DNS is a fake.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dentrebair.config import ROOT
from dentrebair import cli
from dentrebair.api.app import create_app
from dentrebair.engine import board
from dentrebair.engine.config import EngineConfig
from dentrebair.persistence.db import J
from tests.conftest import make_settings
from tests.helpers import make_rt
from tests.test_engine_uploads import csv_bytes, upload

pytestmark = pytest.mark.critical

ROWS = ("Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,,,Lina Fixture,Head of Sales,,,",
        "Beta Fixture,beta-fixture.example,,,,,,,,,",
        "Gamma Fixture,gamma-fixture.example,IN,,,,,,,,")


def beat(db, minutes_ago: int) -> None:
    db.run("INSERT INTO system_controls(key, value, updated_by, updated_at) VALUES ('worker_heartbeat', %s, 'test', "
           "now() - make_interval(mins => %s)) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at",
           (J({"error": None}), minutes_ago))


def research_step(db, cid, name):
    """D-088: for an uploaded company, checking the sheet shows as Evidence checked (the second step)."""
    return next(s for s in board.statuses(db, cid) if s.company["name"] == name).steps[1]


def test_queued_steps_say_where_they_stand_and_why_they_may_not_start(db):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    assert research_step(db, cid, "Alpha Fixture").detail == "next in line"      # nothing has ever run: the banner says so
    beat(db, 1)
    assert research_step(db, cid, "Alpha Fixture").detail == "next in line"
    assert research_step(db, cid, "Gamma Fixture").detail.startswith("2 ahead")
    db.run("UPDATE engine_research_tasks SET status='running', attempts=1, lease_owner='w', started_at=now() - interval '3 minutes', "
           "lease_expires_at=now() + interval '5 minutes' WHERE company_id=(SELECT id FROM engine_companies WHERE name='Alpha Fixture')")
    assert "running 3 min" in research_step(db, cid, "Alpha Fixture").detail
    assert research_step(db, cid, "Beta Fixture").detail == "next in line"
    s = next(x for x in board.statuses(db, cid) if x.company["name"] == "Beta Fixture")
    assert s.next_for_you.startswith("Nothing") and not s.finished and s.steps[2].detail == "starts by itself after evidence checked"
    db.run("UPDATE engine_research_campaigns SET status='paused' WHERE id=%s", (cid,))
    assert "list paused" in research_step(db, cid, "Gamma Fixture").detail


def test_worker_status_from_the_heartbeat_or_a_running_task(db):
    assert board.worker_status(db)["alive"] is False and board.worker_status(db)["last"] is None
    beat(db, 30)
    assert board.worker_status(db)["alive"] is False and board.worker_status(db)["minutes"] == 30
    beat(db, 2)
    assert board.worker_status(db)["alive"] is True


def test_each_worker_pass_records_a_heartbeat(db):
    w = object.__new__(cli.Worker)                    # the parts a pass calls, faked; the heartbeat write is real
    rt = SimpleNamespace(db=db, usage=None, repo=SimpleNamespace(emergency_stopped=lambda: False))
    w.rt, w.where, w.last_health = rt, "web", 1e18
    w.sender = SimpleNamespace(reconcile_pending=lambda: 0)
    w.mon = SimpleNamespace(poll=lambda: 0)
    w.engine = SimpleNamespace(tick=lambda: ["engine task t1 completed"])
    w.tick()
    row = db.one("SELECT value, updated_by FROM system_controls WHERE key='worker_heartbeat'")
    assert row["updated_by"] == "web" and row["value"]["tasks"] == 1 and row["value"]["error"] is None
    assert board.worker_status(db)["alive"] is True


def test_a_possible_duplicate_waits_for_the_operator_who_settles_it(db, policy):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS[:2])).campaign_id
    co = db.one("SELECT id FROM engine_companies WHERE name='Beta Fixture'")["id"]
    db.run("DELETE FROM engine_research_tasks WHERE company_id=%s", (co,))
    db.run("UPDATE engine_companies SET identity_status='needs_review', identity_note='may be the same business as Beta Ltd' "
           "WHERE id=%s", (co,))
    s = next(x for x in board.statuses(db, cid) if str(x.company["id"]) == str(co))
    assert s.current.status == "waiting" and s.finished and "buttons" in s.next_for_you
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine/companies/{co}?campaign={cid}")
    assert "What you need to do" in page.text and "A different business: research it" in page.text
    token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post(f"/engine/companies/{co}/identity", data={"csrf": token, "campaign": cid, "decision": "different"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT identity_status FROM engine_companies WHERE id=%s", (co,))["identity_status"] == "confirmed"
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE company_id=%s AND kind='screen'", (co,))["n"] == 1
    assert client.post(f"/engine/companies/{co}/identity", data={"csrf": token, "campaign": cid, "decision": "same"}).status_code == 409


def test_the_same_business_is_left_out(db, policy):
    cid = upload(db, EngineConfig.load(), csv_bytes(ROWS[1])).campaign_id
    co = db.one("SELECT id FROM engine_companies WHERE name='Beta Fixture'")["id"]
    db.run("UPDATE engine_companies SET identity_status='needs_review' WHERE id=%s", (co,))
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    token = client.get("/engine/upload").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    client.post(f"/engine/companies/{co}/identity", data={"csrf": token, "campaign": cid, "decision": "same"})
    row = db.one("SELECT state, termination_reason FROM engine_companies WHERE id=%s", (co,))
    assert (row["state"], row["termination_reason"]) == ("rejected", "duplicate")
    assert research_step(db, cid, "Beta Fixture").status == "stopped"


def test_the_board_shows_the_list_progress_the_worker_and_what_to_do(db, policy):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    home = client.get(f"/engine?campaign={cid}")
    assert "Worker not running</b>. Nothing moves" in home.text
    assert "<b>0</b> of 3 done" in home.text and '<progress max="3" value="0"' in home.text
    assert "For you" in home.text and "Waiting for the worker" in home.text
    assert 'id="live-status" data-live=' in home.text and 'id="live-board" data-live=' in home.text   # D-138: in place
    assert "data-refresh" not in home.text
    beat(db, 0)
    db.run("UPDATE engine_research_tasks SET status='completed', termination_reason='completed', finished_at=now(), "
           "started_at=now() WHERE campaign_id=%s", (cid,))
    db.run("UPDATE engine_research_tasks SET status='stopped_budget', termination_reason='company_budget_exhausted' WHERE campaign_id=%s",
           (cid,))
    home = client.get(f"/engine?campaign={cid}")
    assert "of 3 done" not in home.text and "Queue checked just now" in home.text
    assert "a larger budget per company" in home.text
    page = client.get(f"/engine/companies/{db.one('SELECT id FROM engine_companies WHERE name=%s', ('Alpha Fixture',))['id']}"
                      f"?campaign={cid}")
    assert "1 of 6 steps done" in page.text and "a larger budget per company" in page.text


def test_country_and_website_are_optional_and_rows_without_a_website_group_by_name():
    from dentrebair.engine import uploads
    p = uploads.parse("list.csv", csv_bytes("Beta Fixture,beta-fixture.example,,,,,,,,,",
                                            "Zeta Fixture,,,,,,,Ann Fixture,CEO,,,", "Zeta Fixture,,,,,,,Bo Fixture,CFO,,,"))
    assert [(c.name, c.country, c.domain) for c in p.companies] == [("Beta Fixture", None, "beta-fixture.example"),
                                                                    ("Zeta Fixture", None, None)]
    assert [c.name for c in p.companies[1].contacts] == ["Ann Fixture", "Bo Fixture"] and p.rejected == []


def test_serve_can_run_the_worker_in_the_same_process(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "cmd_serve", lambda a: seen.update(vars(a)))
    cli.main(["serve", "--host", "0.0.0.0", "--with-worker"])
    assert seen["with_worker"] is True and seen["interval"] == 120
    assert (ROOT / "Dockerfile").read_text().count('"--with-worker"') == 1


def test_a_failed_step_can_be_tried_again_for_one_company_or_the_whole_list(db, policy):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    db.run("UPDATE engine_research_tasks SET status='failed', termination_reason='provider_unavailable', "
           "last_error='no model gateway configured', started_at=now(), finished_at=now() WHERE campaign_id=%s", (cid,))
    st = research_step(db, cid, "Alpha Fixture")
    assert st.status == "stopped" and st.retry_task and "Try again" in st.action
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine?campaign={cid}")
    assert "3 stopped on an error" in page.text and "Select all on this page" in page.text      # D-078: Run, not Try again for 3
    assert page.text.count('aria-label="Run: ') == 3
    token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    alpha = db.one("SELECT id FROM engine_companies WHERE name='Alpha Fixture'")["id"]
    assert ">Try again</button>" in client.get(f"/engine/companies/{alpha}?campaign={cid}").text
    queued = lambda: db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE campaign_id=%s AND status='queued'",  # noqa: E731
                            (cid,))["n"]
    r = client.post(f"/engine/campaigns/{cid}/retry", data={"csrf": token, "company": str(alpha)}, follow_redirects=False)
    assert r.status_code == 303 and queued() == 1 and research_step(db, cid, "Alpha Fixture").status == "working"
    client.post(f"/engine/campaigns/{cid}/retry", data={"csrf": token})
    assert queued() == 3                                                          # the other two; Alpha not twice
    client.post(f"/engine/campaigns/{cid}/retry", data={"csrf": token})
    assert queued() == 3                                                          # nothing failed any more
    assert db.one("SELECT count(*) AS n FROM audit_log WHERE action='engine:task_retried'")["n"] == 3


def test_run_tries_ticked_or_one_company_again_and_needs_a_choice(db, policy, monkeypatch):
    """D-078: Run on the list page, for ticked companies or the one row's button; nothing ticked is refused."""
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    db.run("UPDATE engine_research_tasks SET status='failed', termination_reason='provider_unavailable', "
           "last_error='no model gateway configured', started_at=now(), finished_at=now() WHERE campaign_id=%s", (cid,))
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    token = client.get(f"/engine?campaign={cid}").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    ids = {r["name"]: str(r["id"]) for r in db.all("SELECT id, name FROM engine_companies")}
    queued = lambda: db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE campaign_id=%s AND status='queued'",  # noqa: E731
                            (cid,))["n"]
    assert client.post(f"/engine/campaigns/{cid}/run", data={"csrf": token}).status_code == 400 and queued() == 0
    woke = []
    monkeypatch.setattr(cli, "wake_worker", lambda: woke.append(1))
    r = client.post(f"/engine/campaigns/{cid}/run", data={"csrf": token, "only": ids["Beta Fixture"]}, follow_redirects=False)
    assert r.status_code == 303 and queued() == 1 and woke == [1]                           # D-081: the worker runs now
    assert "Running 1 company now" in client.get(r.headers["location"]).text
    client.post(f"/engine/campaigns/{cid}/run", data={"csrf": token, "companies": [ids["Alpha Fixture"], ids["Gamma Fixture"]]})
    assert queued() == 3
    page = client.get(f"/engine?campaign={cid}").text                                      # D-081: every row, always
    assert "Select all on this page" in page and page.count('name="companies"') == 3
    assert page.count('class="ring"') == 3 and page.count('aria-label="Run: ') == 0             # D-096: a ring while it runs
    progress = client.get(f"/engine/campaigns/{cid}/progress?ids={ids['Alpha Fixture']},{ids['Beta Fixture']}").json()
    assert set(progress) == {ids["Alpha Fixture"], ids["Beta Fixture"]}
    assert progress[ids["Beta Fixture"]]["active"] is True and progress[ids["Beta Fixture"]]["total"] >= 6


def test_nothing_to_offer_is_one_line_with_the_checks_folded(db, policy):
    """D-078, D-088: the stop is one short line; what each pain point's check found sits under Why."""
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    alpha = db.one("SELECT id FROM engine_companies WHERE name='Alpha Fixture'")["id"]
    db.run("UPDATE engine_research_tasks SET status='completed', termination_reason='completed', started_at=now(), "
           "finished_at=now() WHERE campaign_id=%s AND company_id=%s", (cid, alpha))
    db.run("UPDATE engine_pain_points SET status='not_found' WHERE company_id=%s", (alpha,))
    db.run("UPDATE engine_companies SET state='rejected', termination_reason='insufficient_evidence' WHERE id=%s", (alpha,))
    step = research_step(db, cid, "Alpha Fixture")
    assert (step.status, step.detail) == ("stopped", "nothing to offer")
    assert step.why == "Your pain points: 1 quote not on its page; and the sheet suggests no automation for this company"
    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get(f"/engine/companies/{alpha}?campaign={cid}")
    assert "<summary>Why</summary>" in page.text and "1 quote not on its page" in page.text


def test_detail_pages_have_a_back_button_and_a_linkedin_icon_by_the_name(db, policy):
    """D-079: Back goes to the parent page; a contact with a LinkedIn profile has an icon link beside their name."""
    cid = upload(db, EngineConfig.load(), csv_bytes(
        "Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,,,Lina Fixture,Head of Sales,"
        "https://www.linkedin.com/in/lina-fixture,,")).campaign_id
    alpha = db.one("SELECT id FROM engine_companies WHERE name='Alpha Fixture'")["id"]
    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get(f"/engine/companies/{alpha}?campaign={cid}").text
    assert f'<a class="btn secondary back" href="/engine?campaign={cid}">' in page
    assert 'href="https://www.linkedin.com/in/lina-fixture"' in page and 'aria-label="Lina Fixture on LinkedIn"' in page


def test_the_list_comes_in_pages_and_a_waiting_company_shows_its_place(db, policy, monkeypatch):
    """D-096: 25 companies a page, with Previous and Next; a company waiting for its batch reads "Queued, no. N"."""
    from dentrebair.api.routes import lists
    monkeypatch.setattr(lists, "PER_PAGE", 2)
    rows = [f"Fixture {n:02d},fixture-{n:02d}.example,AE,Dubai,Quotes take days,,,Lina Fixture,Head of Sales,,," for n in range(1, 16)]
    cid = upload(db, EngineConfig.load(), csv_bytes(*rows)).campaign_id
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    first = client.get(f"/engine?campaign={cid}").text
    assert "Page 1 of 8<" in first and ">Next</a>" in first and ">Previous</a>" not in first
    assert first.count('name="companies"') == 2 and "Fixture 01" in first and "Fixture 03" not in first
    last = client.get(f"/engine?campaign={cid}&page=8").text
    assert "Page 8 of 8<" in last and "Fixture 15" in last and ">Next</a>" not in last
    assert "Queued, no. 15" in last and "waiting its turn" not in last
def test_todays_limits_show_what_is_left_and_say_when_one_is_reached(db, policy, monkeypatch):
    """D-100: the list page shows each daily limit, used and left; a reached LinkedIn or email limit says so on the list
    page and beside the section head on the draft page."""
    from dentrebair.engine import limits
    from dentrebair.execution.mailboxes import sending_day
    cid = upload(db, EngineConfig.load(), csv_bytes("Alpha Fixture,alpha-fixture.example,AE,Dubai,,,,,,,,")).campaign_id
    s = make_settings()
    client = TestClient(create_app(make_rt(db, s, policy)))
    page = client.get(f"/engine?campaign={cid}").text
    assert "Today's limits" in page and "LinkedIn connection requests" in page and "Email lookups on ReachHunt" not in page
    assert "<b>30</b> of 30 left" in page and "LinkedIn DM limit reached" not in page
    assert page.count('class="limit-since">since <time datetime="') == 3                  # D-138: when each day began

    db.run("INSERT INTO mailboxes(key, address, status, daily_limit) VALUES ('fx','fx@fixture.example','ACTIVE',3)")
    box = db.one("SELECT id FROM mailboxes WHERE key='fx'")["id"]
    db.run("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,true,3)",
           (box, sending_day(s.sending_timezone)))
    got = limits.today(db, EngineConfig.load(), s, dry_run=True)
    assert got["emails"].used == 3 and got["emails"].reached and not got["linkedin_requests"].reached
    assert limits.today(db, EngineConfig.load(), s, dry_run=False)["emails"].used == 0     # live and dry runs count apart

    real = limits.today
    monkeypatch.setattr(limits, "today", lambda *a, **k: {**real(*a, **k), "linkedin_requests": limits.Limit(
        "linkedin_requests", "LinkedIn connection requests", 10, 10)})
    page = client.get(f"/engine?campaign={cid}").text
    assert "LinkedIn DM limit reached:</b> 10 of 10 sent" in page
    assert "Email limit reached:</b> 3 of 3 sent" in page


def test_find_emails_shows_for_people_not_on_linkedin_and_starts_fullenrich(db, policy, monkeypatch):
    """D-121: a Find emails button when FullEnrich is set up and someone in the list is known not to be on LinkedIn."""
    from dentrebair.engine import email_lookup
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    app = create_app(make_rt(db, make_settings(), policy))
    client = TestClient(app)
    page = client.get(f"/engine?campaign={cid}").text
    assert "not on LinkedIn)" not in page                                  # nobody known, no FullEnrich
    monkeypatch.setattr(email_lookup, "not_on_linkedin", lambda db, c: [{"contact_id": "x", "opportunity_id": "y"}] * 2)
    app.state.fullenrich = object()
    page = client.get(f"/engine?campaign={cid}").text
    assert "Find emails (2 not on LinkedIn)" in page and f'formaction="/engine/campaigns/{cid}/find-emails"' in page
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    monkeypatch.setattr(email_lookup, "find_not_on_linkedin", lambda db, cfg, fe, c, actor: {"queued": 2, "started": 2})
    r = client.post(f"/engine/campaigns/{cid}/find-emails", data={"csrf": token}, follow_redirects=False)
    assert r.status_code == 303 and "FullEnrich is searching for 2 emails" in client.get(r.headers["location"]).text
    monkeypatch.setattr(email_lookup, "find_not_on_linkedin",
                        lambda db, cfg, fe, c, actor: {"queued": 2, "started": 0, "stopped": "FullEnrich refused: FullEnrich 402: no credits"})
    r = client.post(f"/engine/campaigns/{cid}/find-emails", data={"csrf": token}, follow_redirects=False)
    assert "No email search started" in client.get(r.headers["location"]).text
