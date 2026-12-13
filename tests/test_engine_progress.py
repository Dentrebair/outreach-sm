"""D-070: where each task stands in the queue, whether a worker is taking work, what the operator has to do, the
list's progress bar, and settling a 'may be the same business' flag. Companies are synthetic fixtures; DNS is a fake.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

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
    """D-086: for an uploaded company, screening's work shows under Researched (the second step)."""
    return next(s for s in board.statuses(db, cid) if s.company["name"] == name).steps[1]


def test_queued_steps_say_where_they_stand_and_why_they_may_not_start(db):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    assert "no worker is running" in research_step(db, cid, "Alpha Fixture").detail      # nothing has ever run
    beat(db, 1)
    assert research_step(db, cid, "Alpha Fixture").detail == "next in line"
    assert research_step(db, cid, "Gamma Fixture").detail.startswith("in line, 2 tasks ahead")
    db.run("UPDATE engine_research_tasks SET status='running', attempts=1, lease_owner='w', started_at=now() - interval '3 minutes', "
           "lease_expires_at=now() + interval '5 minutes' WHERE company_id=(SELECT id FROM engine_companies WHERE name='Alpha Fixture')")
    assert "running now, for 3 min" in research_step(db, cid, "Alpha Fixture").detail
    assert research_step(db, cid, "Beta Fixture").detail == "next in line"
    s = next(x for x in board.statuses(db, cid) if x.company["name"] == "Beta Fixture")
    assert s.next_for_you.startswith("Nothing") and not s.finished and s.steps[2].detail == "starts by itself after researched"
    db.run("UPDATE engine_research_campaigns SET status='paused' WHERE id=%s", (cid,))
    assert "this list is paused" in research_step(db, cid, "Gamma Fixture").detail


def test_worker_status_from_the_heartbeat_or_a_running_task(db):
    assert board.worker_status(db)["alive"] is False and board.worker_status(db)["last"] is None
    beat(db, 30)
    assert board.worker_status(db)["alive"] is False and board.worker_status(db)["minutes"] == 30
    beat(db, 2)
    assert board.worker_status(db)["alive"] is True


def test_each_worker_pass_records_a_heartbeat(db):
    w = object.__new__(cli.Worker)                    # the parts a pass calls, faked; the heartbeat write is real
    rt = SimpleNamespace(db=db, usage=None, enrichment=SimpleNamespace(asynchronous=False),
                         repo=SimpleNamespace(emergency_stopped=lambda: False))
    w.rt, w.discover, w.where, w.last_health = rt, False, "web", 1e18
    w.orch = SimpleNamespace(run_campaign=lambda *a, **k: None)
    w.ex = SimpleNamespace(send_due=lambda: [], reconcile_pending=lambda: 0)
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
    assert "Nothing is taking work from the queue." in home.text and "The worker has never run here." in home.text
    assert "0 of 3 companies finished" in home.text and '<progress max="3" value="0"' in home.text
    assert "For you" in home.text and "Nothing moves until the worker runs" in home.text and 'data-refresh="30"' in home.text
    beat(db, 0)
    db.run("UPDATE engine_research_tasks SET status='completed', termination_reason='completed', finished_at=now(), "
           "started_at=now() WHERE campaign_id=%s", (cid,))
    db.run("UPDATE engine_research_tasks SET status='stopped_budget', termination_reason='company_budget_exhausted' WHERE campaign_id=%s",
           (cid,))
    home = client.get(f"/engine?campaign={cid}")
    assert "companies finished" not in home.text and "last took work just now" in home.text
    assert "a larger budget per company" in home.text
    page = client.get(f"/engine/companies/{db.one('SELECT id FROM engine_companies WHERE name=%s', ('Alpha Fixture',))['id']}"
                      f"?campaign={cid}")
    assert "1 of 7 steps done" in page.text and "a larger budget per company" in page.text


def test_country_is_optional_and_a_missing_website_is_flagged_once():
    from dentrebair.engine import uploads
    p = uploads.parse("list.csv", csv_bytes("Beta Fixture,beta-fixture.example,,,,,,,,,",
                                            "Zeta Fixture,,,,,,,Ann Fixture,CEO,,,", "Zeta Fixture,,,,,,,Bo Fixture,CFO,,,"))
    assert [(c.name, c.country) for c in p.companies] == [("Beta Fixture", None)]
    assert [why for _, why in p.rejected] == ["Zeta Fixture: no website, so it cannot be researched; add its website and add it again"]


def test_serve_can_run_the_worker_in_the_same_process(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "cmd_serve", lambda a: seen.update(vars(a)))
    cli.main(["serve", "--host", "0.0.0.0", "--with-worker"])
    assert seen["with_worker"] is True and seen["interval"] == 120
    assert (cli.ROOT / "Dockerfile").read_text().count('"--with-worker"') == 1


def test_a_failed_step_can_be_tried_again_for_one_company_or_the_whole_list(db, policy):
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    db.run("UPDATE engine_research_tasks SET status='failed', termination_reason='provider_unavailable', "
           "last_error='no model gateway configured', started_at=now(), finished_at=now() WHERE campaign_id=%s", (cid,))
    st = research_step(db, cid, "Alpha Fixture")
    assert st.status == "stopped" and st.retry_task and "Try again" in st.action
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine?campaign={cid}")
    assert "3 companies stopped on an error" in page.text and "Select all (3)" in page.text      # D-078: Run, not Try again for 3
    assert page.text.count('name="only"') == 3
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
    assert "Select all (3)" in page and page.count('name="only"') == 3 and page.count('name="companies"') == 3


def test_a_research_stop_is_one_line_with_the_reason_folded(db, policy):
    """D-078: the research stop is one short line; the model's longer reason sits under Why."""
    cid = upload(db, EngineConfig.load(), csv_bytes(*ROWS)).campaign_id
    alpha = db.one("SELECT id FROM engine_companies WHERE name='Alpha Fixture'")["id"]
    db.run("UPDATE engine_research_tasks SET status='completed', termination_reason='completed', started_at=now(), "
           "finished_at=now() WHERE campaign_id=%s AND company_id=%s", (cid, alpha))
    task = db.one("INSERT INTO engine_research_tasks(campaign_id, company_id, stage, kind, objective, scope, limits, "
                  "idempotency_key, max_attempts, status, termination_reason, started_at, finished_at) "
                  "VALUES (%s,%s,'research','research','test','{}','{}','test:research',1,'completed','completed',now(),now()) "
                  "RETURNING id", (cid, alpha))
    reason = "The homepage and the sheet do not show a problem we can point to."
    db.run("INSERT INTO engine_company_research(company_id, campaign_id, task_id, version, priority_lenses, opportunities, "
           "nothing_solid) VALUES (%s,%s,%s,1,'[]',0,%s)", (alpha, cid, task["id"], J({"reason": reason})))
    step = next(s for s in board.statuses(db, cid) if s.company["name"] == "Alpha Fixture").steps[1]     # D-086: no Screened step
    assert step.status == "stopped" and len(step.detail) < 70 and step.why.endswith(reason)
    assert step.why.startswith("Your pain points: ")                                                       # D-086: what each check found
    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get(f"/engine/companies/{alpha}?campaign={cid}")
    assert "<summary>Why</summary>" in page.text and reason in page.text


def test_detail_pages_have_a_back_button_and_a_linkedin_icon_by_the_name(db, policy):
    """D-079: Back goes to the parent page; a contact with a LinkedIn profile has an icon link beside their name."""
    cid = upload(db, EngineConfig.load(), csv_bytes(
        "Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,,,Lina Fixture,Head of Sales,"
        "https://www.linkedin.com/in/lina-fixture,,")).campaign_id
    alpha = db.one("SELECT id FROM engine_companies WHERE name='Alpha Fixture'")["id"]
    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get(f"/engine/companies/{alpha}?campaign={cid}").text
    assert f'<a class="btn secondary back" href="/engine?campaign={cid}">' in page
    assert 'href="https://www.linkedin.com/in/lina-fixture"' in page and 'aria-label="Lina Fixture on LinkedIn"' in page
