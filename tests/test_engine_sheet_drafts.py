"""D-102: drafts written in the operator's sheet are used word for word; their checks warn instead of blocking.
D-103: an uploaded list's draft opens beside its list of companies."""
from __future__ import annotations

import csv
import io

from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.engine import drafts as dr
from dentrebair.engine import uploads
from tests.conftest import make_settings
from tests.helpers import make_rt
from tests.test_engine_outreach import buyers, draft_of, drafter, person
from tests.test_engine_screening import FakeFetcher, drain, make_engine
from tests.test_engine_uploads import screen_now


def sheet(*rows: list[str], head: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(head)
    w.writerows(rows)
    return buf.getvalue().encode()


LONG = " ".join(["We help teams like yours answer the same client questions once, not every day."] * 8)
BODY = f"Hi [First name],\n\n{LONG}\n\nWould that help at [Company]?"
NOTE = "Hi [First name], I work on quote automation for forwarders and would like to connect."
MESSAGE = "Thanks for connecting, [First name]. Is quoting still done by hand at Alpha Fixture?"
HEAD = ["Company", "Website", "Automation", "Contact name", "Title", "Email", "Email subject", "Email body", "LinkedIn note",
        "LinkedIn DM draft"]


def test_the_sheets_drafts_are_read_under_any_reasonable_column_name():
    p = uploads.parse("list.csv", sheet(
        ["Alpha Fixture", "alpha-fixture.example", "", "Lina Fixture", "Head of Operations", "lina@alpha-fixture.example",
         "Quotes at Alpha", "Hi [First name],\n\n\n\nFirst part.\n\nA question?", NOTE, MESSAGE],
        ["Beta Fixture", "beta-fixture.example", "", "", "", "", "", "Subject: Orders at Beta\n\nHello,\n\nA question?", "", ""],
        ["Gamma Fixture", "gamma-fixture.example", "", "", "", "", "", "A body with no subject anywhere in the sheet.", "", ""],
        ["Delta Fixture", "delta-fixture.example", "", "Omar Fixture", "CEO",
         "Hello Omar, we help teams like yours answer client questions faster. Worth a chat?", "Questions at Delta", "", "", ""],
        head=HEAD))
    alpha, beta, gamma, delta = p.companies
    (a,) = alpha.drafts
    assert a.contact_key == "lina fixture" and a.texts == {
        "email_subject": "Quotes at Alpha", "email_body": "Hi [First name],\n\nFirst part.\n\nA question?",
        "li_note": NOTE, "li_message": MESSAGE}                         # paragraphs kept; "LinkedIn DM draft" is the message
    assert beta.drafts[0].contact_key is None
    assert (beta.drafts[0].texts["email_subject"], beta.drafts[0].texts["email_body"]) == ("Orders at Beta", "Hello,\n\nA question?")
    assert any("Gamma Fixture: the email in your sheet has no subject" in w for w in p.warnings)
    assert delta.drafts[0].texts["email_body"].startswith("Hello Omar") and delta.contacts[0].email is None
    assert not any("is not an address" in w for w in p.warnings)      # a drafted email in the Email column is not an address
    assert {"Email subject", "Email body", "LinkedIn note", "LinkedIn message"} <= set(uploads.COLUMNS)


def run_sheet(db):
    rt, _, llm = make_engine(db, fetcher=FakeFetcher())
    res, co = screen_now(db, rt, sheet(
        ["Alpha Fixture", "alpha-fixture.example", "Quote drafting", "Karim Fixture", "Head of Sales", "karim@alpha-fixture.example",
         "", "", "", ""],
        ["Alpha Fixture", "alpha-fixture.example", "", "Lina Fixture", "Head of Operations", "lina@alpha-fixture.example",
         "Quotes at [Company]", BODY, NOTE, MESSAGE], head=HEAD))
    llm.responses["engine_buyers"] = buyers(
        person("Karim Fixture", "Head of Sales", "Karim Fixture", "Karim Fixture, Head of Sales"),
        person("Lina Fixture", "Head of Operations", "Lina Fixture", "Lina Fixture, Head of Operations", fit="adjacent"))
    drain(db, rt)
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    return rt, llm, res, co, opp


def test_the_sheets_texts_become_the_draft_for_the_contact_they_name_with_no_model_call(db):
    rt, llm, _, _, opp = run_sheet(db)
    buyer = db.one("SELECT ct.full_name, oc.selection_reason FROM engine_opportunity_contacts oc JOIN engine_contacts ct "
                   "ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s AND oc.is_buyer", (opp["id"],))
    assert buyer == {"full_name": "Lina Fixture", "selection_reason": "the drafts in your sheet are written to Lina Fixture"}
    d = draft_of(db, opp["id"])
    assert d is not None and not [c for c in llm.calls if c["worker"] in ("engine_draft", "engine_linkedin")]
    assert (d["subject"], d["recipient"], d["sheet_email"], d["sheet_linkedin"]) == (
        "Quotes at Alpha Fixture", "lina@alpha-fixture.example", True, True)
    assert d["body"] == BODY.replace("[First name]", "Lina").replace("[Company]", "Alpha Fixture")
    assert d["linkedin_note"] == NOTE.replace("[First name]", "Lina") and d["linkedin_message"].startswith("Thanks for connecting, Lina.")
    assert (d["status"], d["problems"]) == ("ready", [])                # over the word limit, yet Send is not blocked
    warns = dr.warnings(db, rt.cfg, d)
    assert any("body has" in w and "the limit is 80" in w for w in warns["email"])
    assert dr.problems(db, rt.cfg, d, part="linkedin") == []
    db.run("UPDATE engine_drafts SET linkedin_note=%s WHERE id=%s", ("x" * 301, d["id"]))
    assert dr.problems(db, rt.cfg, draft_of(db, opp["id"]), part="linkedin") == ["LinkedIn note: 301 characters; the limit is 300"]


def test_regenerating_the_sheets_email_hands_it_to_the_model_and_its_checks_block_again(db):
    rt, llm, _, _, opp = run_sheet(db)
    d = draft_of(db, opp["id"])
    llm.responses["engine_draft"] = drafter(body="Hello Lina,\n\nWould quote drafting help at Alpha Fixture?",
                                            subject="Quote drafting at Alpha Fixture", claims=())
    dr.queue_redraft(db, str(d["id"]), actor="test")
    drain(db, rt)
    d = draft_of(db, opp["id"])
    assert (d["sheet_email"], d["sheet_linkedin"], d["subject"]) == (False, True, "Quote drafting at Alpha Fixture")
    assert dr.warnings(db, rt.cfg, d)["email"] == []


def test_a_draft_opens_beside_its_list_and_says_it_is_the_sheets_text(db, policy):
    _, _, res, co, opp = run_sheet(db)
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine/opportunities/{opp['id']}").text
    assert 'class="page page-split"' in page and 'id="list-scroll"' in page and "data-pane-open" in page
    assert f'href="/engine/opportunities/{opp["id"]}" aria-current="page"' in page      # marked in the list
    assert '<h2 class="pane-title">' in page and 'class="btn secondary back"' not in page
    assert "From your sheet, word for word." in page and "None of these stop Send." in page
    assert "Hi Lina," in page and "Text, claims and verdict checks pass." not in page
    home = client.get(f"/engine?campaign={res.campaign_id}").text
    assert "Pick a company" in home and "Open the first ready drafts" in home and 'data-group="ready"' in home
