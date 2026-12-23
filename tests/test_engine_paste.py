"""D-069: companies pasted as free text, read into upload rows, checked, then started as an upload (D-068).

Companies, people, profiles and addresses are synthetic fixtures; the model and DNS are fakes.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.api.app import create_app
from dentrebair.engine import paste
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.runtime import build_engine
from tests.conftest import make_settings
from tests.helpers import make_rt

pytestmark = pytest.mark.critical

TEXT = """Alpha Fixture Trading, alpha-fixture.example, Dubai.
Quotes take three days because pricing is checked by hand in spreadsheets (posted 2026-11-20).
Lina Fixture, Head of Sales Operations, linkedin.com/in/lina-fixture, lina@alpha-fixture.example, +971 50 123 4567
Omar Fixture, Finance Manager

Beta Fixture Logistics in India. No website yet."""

GOOD = {"companies": [
    {"name": "Alpha Fixture Trading", "website": "alpha-fixture.example", "country": "AE", "city": "Dubai",
     "challenge": "Quotes take three days because pricing is checked by hand in spreadsheets",
     "challenge_link": None, "challenge_date": "2026-11-20",
     "contacts": [{"name": "Lina Fixture", "title": "Head of Sales Operations", "linkedin": "linkedin.com/in/lina-fixture",
                   "email": "lina@alpha-fixture.example", "phone": "+971 50 123 4567"},
                  {"name": "Omar Fixture", "title": "Finance Manager", "linkedin": None, "email": None, "phone": None}]},
    {"name": "Beta Fixture Logistics", "website": None, "country": "India", "city": None, "challenge": None,
     "challenge_link": None, "challenge_date": None, "contacts": []}],
    "nothing_found": None}


def answer(out=None):
    return ScriptedGateway({paste.WORKER: out or GOOD})


# ================================================================ keeping only what the text holds
def test_values_not_written_in_the_text_are_dropped_and_listed():
    invented = {"companies": [
        {**GOOD["companies"][0], "website": "alpha-trading.example", "challenge_link": "https://news.example/alpha",
         "contacts": [{**GOOD["companies"][0]["contacts"][0], "email": "lina.f@alpha-fixture.example",
                       "linkedin": "linkedin.com/in/someone-else", "phone": "+971 4 999 0000"},
                      {"name": "Sara Invented", "title": "CEO", "linkedin": None, "email": None, "phone": None}]},
        {"name": "Gamma Invented", "website": None, "country": None, "city": None, "challenge": None,
         "challenge_link": None, "challenge_date": None, "contacts": []}], "nothing_found": None}
    rows, dropped = paste.ground(TEXT, paste.PastedList.parse_json(invented))
    assert [r["Company"] for r in rows] == ["Alpha Fixture Trading"]
    lina = rows[0]
    assert lina["Website"] is None and lina["Link"] is None
    assert (lina["Contact name"], lina["Title"], lina["LinkedIn"], lina["Email"], lina["Phone"]) == \
        ("Lina Fixture", "Head of Sales Operations", None, None, None)
    assert lina["Country"] == "AE" and lina["City"] == "Dubai" and lina["Date"] == "2026-11-20"
    text = " | ".join(dropped)
    for bit in ("website 'alpha-trading.example'", "challenge link", "LinkedIn", "email", "phone",
                "contact 'Sara Invented'", "company 'Gamma Invented'"):
        assert bit in text


def test_a_challenge_in_other_words_is_dropped():
    out = {"companies": [{**GOOD["companies"][0], "challenge": "Revenue fell forty percent after a failed ERP migration",
                          "contacts": []}], "nothing_found": None}
    rows, dropped = paste.ground(TEXT, paste.PastedList.parse_json(out))
    assert rows[0]["Pain point"] is None and any("challenge" in d for d in dropped)


# ================================================================ reading into a pending campaign
def test_reading_makes_a_pending_list_that_is_checked_like_a_file(db):
    rt = build_engine(db, llm=answer())
    cid = paste.read(db, rt.cfg, rt.budget, rt.llm, text=TEXT, actor="test")
    camp = db.one("SELECT status, name, config FROM engine_research_campaigns WHERE id=%s", (cid,))
    assert camp["status"] == "draft" and camp["config"]["pending"] and camp["name"].startswith("Pasted list, ")
    assert db.one("SELECT count(*) AS n FROM engine_companies")["n"] == 0          # nothing written before Start
    p = paste.preview(db, cid)
    assert [c.name for c in p.companies] == ["Alpha Fixture Trading", "Beta Fixture Logistics"]     # D-088: no website is fine
    assert [c.name for c in p.companies[0].contacts] == ["Lina Fixture", "Omar Fixture"]
    assert p.companies[0].contacts[0].linkedin == "https://linkedin.com/in/lina-fixture"
    assert not any("no website" in x for x in p.problems)
    again = paste.read(db, rt.cfg, rt.budget, rt.llm, text=TEXT, actor="test", campaign_id=cid)
    assert again == cid and db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"] == 1


def test_short_text_no_model_and_too_long_are_refused(db):
    cfg = EngineConfig.load()
    rt = build_engine(db, llm=answer())
    with pytest.raises(paste.PasteError, match="paste a few lines"):
        paste.read(db, cfg, rt.budget, rt.llm, text="Alpha", actor="test")
    with pytest.raises(paste.PasteError, match="no model is set up"):
        paste.read(db, cfg, rt.budget, None, text=TEXT, actor="test")
    with pytest.raises(paste.PasteError, match="the limit is"):
        paste.read(db, cfg, rt.budget, rt.llm, text="x" * (cfg.paste.max_chars + 1), actor="test")
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"] == 0


def test_a_failed_read_keeps_the_list_to_try_again(db):
    rt = build_engine(db, llm=ScriptedGateway({}))                                  # no scripted answer: the call fails
    with pytest.raises(paste.PasteError) as exc:
        paste.read(db, rt.cfg, rt.budget, rt.llm, text=TEXT, actor="test")
    assert exc.value.campaign_id
    assert db.one("SELECT status FROM engine_research_campaigns WHERE id=%s", (exc.value.campaign_id,))["status"] == "draft"


# ================================================================ the pages
def test_paste_check_and_start_through_the_pages(db, policy):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.app.state.engine = build_engine(db, llm=answer())
    page = client.get("/engine/upload")
    assert page.status_code == 200 and 'name="text"' in page.text and "What helps" in page.text
    assert 'name="file"' in client.get("/engine/upload?mode=file").text
    token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post("/engine/paste", data={"csrf": token, "text": TEXT}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/engine/paste/")
    cid = r.headers["location"].rsplit("/", 1)[1]
    check = client.get(r.headers["location"])
    assert check.status_code == 200 and "Alpha Fixture Trading" in check.text and "Lina Fixture" in check.text
    assert "Beta Fixture Logistics" in check.text and "Nothing has started yet." in check.text
    assert cid not in client.get("/engine").text                                      # a pending list is not a campaign yet
    r = client.post(f"/engine/paste/{cid}/start", data={"csrf": token, "name": "Gulf traders (FIXTURE)", "company_usd": "0.45"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/engine?campaign={cid}&uploaded=1"
    camp = db.one("SELECT status, name, config, company_budget_usd FROM engine_research_campaigns WHERE id=%s", (cid,))
    assert "Added from your pasted text." in client.get(r.headers["location"]).text
    assert camp["status"] == "running" and "pending" not in camp["config"] and camp["name"] == "Gulf traders (FIXTURE)"
    assert float(camp["company_budget_usd"]) == 0.45
    co = db.one("SELECT id FROM engine_companies WHERE canonical_domain='alpha-fixture.example'")
    people = db.all("SELECT full_name, anchor, profile_url, phone FROM engine_contacts WHERE company_id=%s ORDER BY full_name",
                    (co["id"],))
    assert [(p["full_name"], p["anchor"]) for p in people] == [("Lina Fixture", "operator_upload"), ("Omar Fixture", "operator_upload")]
    note = db.one("SELECT challenge, challenge_date FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s",
                  (cid, co["id"]))                                                   # Alpha's, not Beta's (no challenge)
    assert note["challenge"].startswith("Quotes take three days") and str(note["challenge_date"]) == "2026-11-20"
    assert client.get(f"/engine/paste/{cid}", follow_redirects=False).status_code == 303    # started: back to the board


def test_a_failed_read_shows_the_text_again_and_discard_hides_the_list(db, policy):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.app.state.engine = build_engine(db, llm=ScriptedGateway({}))
    token = client.get("/engine/upload").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post("/engine/paste", data={"csrf": token, "text": TEXT})
    assert r.status_code == 400 and "Nothing was read." in r.text and "Alpha Fixture Trading" in r.text
    cid = r.text.split('name="campaign" value="', 1)[1].split('"', 1)[0]
    client.app.state.engine = build_engine(db, llm=answer())
    assert client.post("/engine/paste", data={"csrf": token, "text": TEXT, "campaign": cid},
                       follow_redirects=False).headers["location"] == f"/engine/paste/{cid}"
    assert client.post(f"/engine/paste/{cid}/discard", data={"csrf": token}, follow_redirects=False).status_code == 303
    assert db.one("SELECT status FROM engine_research_campaigns WHERE id=%s", (cid,))["status"] == "stopped"
    assert cid not in client.get("/engine").text
    assert 'href="/engine/upload">Add companies' in client.get("/").text
