"""D-074: the operator's pain points become evidence once their quote is checked; research works without web search.

Companies, pages, quotes and posts are synthetic fixtures; the model and fetcher are fakes.
"""
from __future__ import annotations

import pytest

from dentrebair.engine import evidence as ev
from dentrebair.engine import uploads
from dentrebair.engine.enums import Basis
from dentrebair.engine.opportunities import source_basis
from dentrebair.engine.tasks import run_one
from tests.test_engine_research import FakeSearch, answer, claim, dims, make, opp, ref, research_row, run, sources_by_type  # noqa: F401
from tests.test_engine_screening import FakeFetcher, make_engine
from tests.test_engine_screening import answer as screen_answer
from tests.test_engine_uploads import upload

pytestmark = pytest.mark.critical

HEAD = "Company,Website,Country,City,Pain point,Evidence type,Link,Quote,Date,Angle,Contact name,Title,LinkedIn,Email,Phone\n"
NEWS = "https://news.example/alpha-fixture-interview"
POST = "https://www.linkedin.com/posts/alpha-fixture-ceo-activity-1"
NEWS_TEXT = ("Alpha Fixture, the Dubai parts distributor, told reporters this week that its warehouse team still re-keys "
             "every distributor order by hand into two systems. The company plans to hire two more coordinators. (FIXTURE)")


def csv_bytes(*rows: str) -> bytes:
    return (HEAD + "\n".join(rows) + "\n").encode()


def test_a_company_has_several_pain_points_and_a_pain_point_repeated_on_a_contact_row_is_kept_once():
    p = uploads.parse("list.csv", csv_bytes(
        f"Alpha Fixture,alpha-fixture.example,AE,Dubai,Orders re-keyed by hand,news,{NEWS},re-keys every distributor order,"
        "2026-11-20,an order intake agent,Lina Fixture,Head of Operations,,,",
        f"Alpha Fixture,alpha-fixture.example,AE,Dubai,Orders re-keyed by hand,news,{NEWS},re-keys every distributor order,"
        "2026-11-20,an order intake agent,Omar Fixture,Warehouse Manager,,,",
        "Alpha Fixture,alpha-fixture.example,,,Hiring two coordinators,job posting,,,,,,,,,",
        f"Alpha Fixture,alpha-fixture.example,,,,,{NEWS},a quote with no pain point,,,,,,,"))
    co = p.companies[0]
    assert [(x.text, x.evidence_type, x.url, x.angle) for x in co.pain_points] == [
        ("Orders re-keyed by hand", "news", NEWS, "an order intake agent"),
        ("Hiring two coordinators", "job posting", None, None)]
    assert co.challenge == "Orders re-keyed by hand" and co.challenge_url == NEWS          # the first one is the note
    assert [c.name for c in co.contacts] == ["Lina Fixture", "Omar Fixture"]
    assert "line 5: a link or quote needs its pain point in the same row; ignored" in p.warnings


def test_screening_checks_each_quote_on_its_page_and_takes_a_linkedin_quote_as_yours(db):
    fetcher = FakeFetcher({NEWS: NEWS_TEXT})
    rt, _, _ = make_engine(db, answers=screen_answer(7, 6), fetcher=fetcher)
    res = upload(db, rt.cfg, csv_bytes(
        f"Alpha Fixture,alpha-fixture.example,AE,Dubai,Orders re-keyed by hand,news,{NEWS},"
        "“still re-keys every distributor order by hand”,2026-11-20,,,,,,",
        f"Alpha Fixture,alpha-fixture.example,AE,Dubai,Slow approvals,news,{NEWS},approvals take three weeks,,,,,,,",
        f"Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,LinkedIn post,{POST},"
        "We lose deals because quotes take us three days,2026-12-01,,,,,,",
        "Alpha Fixture,alpha-fixture.example,AE,Dubai,Hiring two coordinators,job posting,,,,,,,,,"))
    co = res.report["created"][0]["company_id"]
    tid = db.one("SELECT id FROM engine_research_tasks WHERE company_id=%s AND kind='screen'", (co,))["id"]
    run_one(db, rt.gateway, rt.handlers, owner="test", task_id=str(tid))
    assert fetcher.calls.count(NEWS) == 1 and not any("linkedin" in u for u in fetcher.calls)   # each page opened once
    notes = db.one("SELECT notes FROM engine_company_research WHERE company_id=%s", (co,))["notes"]    # D-088: the sheet step
    assert any(n.startswith("your pain points: ") for n in notes)
    assert not any(n.startswith(("jobs:", "trustpilot", "google lowest", "homepage")) for n in notes)
    points = uploads.pain_points(db, res.campaign_id, co)
    assert [p["status"] for p in points] == ["found", "not_found", "pasted", "no_link"]
    page = db.one("SELECT * FROM engine_evidence WHERE id=%s", (points[0]["evidence_id"],))
    assert (page["source_type"], page["url"], page["retrieval_status"]) == ("linked_page", NEWS, "fetched")
    assert "re-keys every distributor order by hand" in page["excerpt"] and points[1]["evidence_id"] is None
    assert "Dubai parts distributor" in page["excerpt"]                         # the passage around the quote, not the quote alone
    quote = db.one("SELECT * FROM engine_evidence WHERE id=%s", (points[2]["evidence_id"],))
    assert (quote["source_type"], quote["retrieval_status"], quote["url"]) == ("operator_quote", "operator", POST)
    assert quote["excerpt"] == "We lose deals because quotes take us three days"
    line = uploads.note_line(points)
    assert line.count("evidence: its page is in the company sources") == 2 and line.count("a lead to check") == 2


def test_a_quote_from_your_sheet_is_a_third_partys_word_and_a_linked_page_on_the_company_site_is_its_own():
    assert source_basis({"source_type": "operator_quote", "url": POST}, "alpha-fixture.example") == Basis.THIRD_PARTY
    assert source_basis({"source_type": "linked_page", "url": NEWS}, "alpha-fixture.example") == Basis.THIRD_PARTY
    assert source_basis({"source_type": "linked_page", "url": "https://alpha-fixture.example/news/1"},
                        "alpha-fixture.example") == Basis.COMPANY_STATEMENT


def test_research_does_not_search_or_plan_by_default_and_can_cite_your_quote(db, make):
    def cites_quote(user):
        q = sources_by_type(user)["operator_quote"][0]
        return answer([claim("C1", [ref(q, "quotes take us three days")])],
                      [opp("O1", ["C1"], d=dims(evidence_quality=(7, ["C1"]), commercial_value=(7, ["C1"])))])

    search = FakeSearch()
    rt, cid, co, llm = make(research=cites_quote, search=search)
    with db.tx() as c:
        ev.store(c, co, None, [ev.EvidenceIn(source_type="operator_quote", url=POST, publisher="LinkedIn (quote from your sheet)",
                                             retrieval_status="operator", excerpt="We lose deals because quotes take us three days",
                                             is_mock=True)])
    run(db, rt, cid, co)
    assert search.behaviour.calls == []
    assert [c["worker"] for c in llm.calls] == ["engine_research"]                 # no search plan is paid for
    row = research_row(db, co)
    assert row["opportunities"] == 1 and any("web search is off" in n for n in row["notes"])
    basis = db.one("SELECT basis, classification FROM engine_claims WHERE research_id=%s", (row["id"],))
    assert (basis["basis"], basis["classification"]) == ("third_party", "reported_claim")


# ================================================================ D-075: a below-threshold opportunity waits for the operator
def test_a_below_threshold_opportunity_waits_with_its_score_and_verify_anyway_sends_it_on(db, make):
    from dentrebair.engine import board
    from dentrebair.engine.playbooks import mark_exception
    from dentrebair.engine.runtime import after_routing

    def weak(user):
        home = sources_by_type(user)["homepage"][0]
        return answer([claim("C1", [ref(home, "our team prepares each quote manually")])],
                      [opp("O1", ["C1"], d=dims(evidence_quality=(3, ["C1"]), commercial_value=(3, ["C1"])))])

    rt, cid, co, _ = make(research=weak)
    run(db, rt, cid, co)
    assert db.one("SELECT 1 AS x FROM engine_research_tasks WHERE company_id=%s AND kind IN ('verify', 'playbook')", (co,)) is None
    s = board.statuses(db, cid, co)[0]
    assert (s.current.name, s.current.status) == ("Opportunity verified", "waiting") and s.finished   # the batch can move on
    assert "scored 30, below the 40 that goes on by itself" in s.current.detail and "Verify it anyway" in s.current.action
    oid = s.current.verify_anyway
    after_routing(db, mark_exception(db, rt.budget, rt.cfg, oid, "their post confirms the backlog (FIXTURE)", actor="test"),
                  cid, co)
    nxt = db.one("SELECT kind, status FROM engine_research_tasks WHERE company_id=%s AND kind IN ('verify', 'playbook')", (co,))
    assert nxt is not None and nxt["status"] == "queued"
    assert board.statuses(db, cid, co)[0].steps[3].verify_anyway == ""


def test_the_company_page_offers_verify_anyway_and_the_button_queues_the_next_step(db, make, policy):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    from tests.conftest import make_settings
    from tests.helpers import make_rt

    def weak(user):
        home = sources_by_type(user)["homepage"][0]
        return answer([claim("C1", [ref(home, "our team prepares each quote manually")])],
                      [opp("O1", ["C1"], d=dims(evidence_quality=(3, ["C1"]), commercial_value=(3, ["C1"])))])

    rt, cid, co, _ = make(research=weak)
    run(db, rt, cid, co)
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.app.state.engine = rt
    page = client.get(f"/engine/companies/{co}?campaign={cid}")
    assert page.status_code == 200 and "Verify it anyway" in page.text and "below the 40" in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    oid = page.text.split("/verify-anyway", 1)[0].rsplit("/engine/opportunities/", 1)[1]
    r = client.post(f"/engine/opportunities/{oid}/verify-anyway", data={"csrf": csrf, "campaign": cid, "reason": ""},
                    follow_redirects=False)
    assert r.status_code == 400                                                 # a reason is required
    r = client.post(f"/engine/opportunities/{oid}/verify-anyway",
                    data={"csrf": csrf, "campaign": cid, "reason": "their post confirms the backlog (FIXTURE)"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/engine/companies/{co}?campaign={cid}"
    assert db.one("SELECT exception_by FROM engine_opportunities WHERE id=%s", (oid,))["exception_by"] == "operator"
    assert db.one("SELECT 1 AS x FROM engine_research_tasks WHERE company_id=%s AND kind IN ('verify', 'playbook')", (co,))


def test_a_failed_playbook_shows_on_the_verification_step_with_try_again():
    from dentrebair.engine.board import Step, _not_verified
    step = Step("Opportunity verified")
    _not_verified(step, {"id": "t-1", "status": "failed", "last_error": "model timed out (FIXTURE)"}, [], 40, None)
    assert step.status == "stopped" and step.retry_task == "t-1" and step.detail.startswith("first testing a gap")


# ================================================================ D-077: the list page
def test_a_list_tab_shows_a_short_name():
    from dentrebair.api.presentable import list_label
    assert list_label("Upload US_SMB_Leads_Company_Website_Country_Dec2026.xlsx 2026-12-12") == "US SMB Leads Company Websit…"
    assert list_label("Upload leads.csv 2026-12-12") == "leads" and list_label("Pasted list, 12 Dec") == "Pasted list, 12 Dec"


def test_the_error_banner_lists_each_error_once_with_how_many_companies_it_stopped(db, policy):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    from tests.conftest import make_settings
    from tests.helpers import make_rt
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get("/engine/upload?mode=file")
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    data = csv_bytes("Alpha Fixture,alpha-fixture.example,AE,,,,,,,,,,,,", "Beta Fixture,beta-fixture.example,AE,,,,,,,,,,,,")
    r = client.post("/engine/upload", data={"csrf": csrf, "company_usd": "0.45"}, files={"file": ("list.csv", data, "text/csv")},
                    follow_redirects=False)
    cid = r.headers["location"].split("campaign=")[1].split("&")[0]
    db.run("UPDATE engine_research_tasks SET status='failed', termination_reason='provider_unavailable', "
           "last_error='OPENROUTER_API_KEY is not set (FIXTURE)' "
           "WHERE campaign_id=%s AND kind='screen'", (cid,))
    home = client.get(f"/engine?campaign={cid}")
    assert "2 stopped on an error." in home.text
    assert home.text.count("No OpenRouter key is set (OPENROUTER_API_KEY), so the AI steps cannot run.</li>") == 1 and "Evidence checked, 2 companies:" in home.text


def test_list_label_drops_the_senders_own_name():
    from dentrebair.api.presentable import list_label
    assert list_label("Upload Dentrebair_30_Company_Expanded.xlsx 2026-12-13") == "30 Company Expanded"
