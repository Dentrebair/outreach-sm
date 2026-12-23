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
from tests.engine_kit import buyers, draft_of, drafter, person  # noqa: F401
from tests.engine_kit import FakeFetcher, drain, make_engine  # noqa: F401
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
    assert any("(Gamma Fixture): an email body with no subject" in w for w in p.warnings)     # D-134: one grouped warning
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


def test_the_draft_page_says_it_is_the_sheets_text_and_the_list_links_to_it(db, policy):
    _, _, res, co, opp = run_sheet(db)
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine/opportunities/{opp['id']}").text
    assert "page-split" not in page and "<h1>" in page                                  # a page of its own (D-104)
    assert "From your sheet, word for word." in page and "none of these stop Send" in page
    assert "Hi Lina," in page and "Text, claims and verdict checks pass." not in page
    home = client.get(f"/engine?campaign={res.campaign_id}").text
    assert f'href="/engine/opportunities/{opp["id"]}"' in home and "Open drafts" in home and "page-split" not in home


# ================================================================ D-116: the sheet uploaded again updates the drafts
NEW_BODY = "Hi [First name],\n\nA different angle: client onboarding at [Company], done once.\n\nWorth a look?"
NEW_NOTE = "Hi [First name], I help forwarders onboard clients faster and would like to connect."
NEW_MESSAGE = "Thanks, [First name]. How long does onboarding a new client take at [Company]?"


def upload_again(db, rt, **texts):
    t = {"subject": "Onboarding at [Company]", "body": NEW_BODY, "note": NEW_NOTE, "message": NEW_MESSAGE, **texts}
    return uploads.import_upload(db, rt.cfg, filename="list-v2.csv", data=sheet(
        ["Alpha Fixture", "alpha-fixture.example", "Client onboarding", "Lina Fixture", "Head of Operations",
         "lina@alpha-fixture.example", t["subject"], t["body"], t["note"], t["message"]], head=HEAD),
        campaign_name=None, company_usd=None, actor="test", is_mock=True)


def test_uploading_the_sheet_again_replaces_the_drafts_texts_and_their_approvals(db, policy):
    rt, _, res, co, opp = run_sheet(db)
    d = draft_of(db, opp["id"])
    db.run("INSERT INTO engine_draft_approvals(draft_id, content_hash, part, approved_by, status) "
           "VALUES (%s,%s,'linkedin','test','active')", (d["id"], dr.linkedin_hash(d)))
    again = upload_again(db, rt)
    assert again.campaign_id == res.campaign_id and again.report["created"] == []
    (u,) = again.report["updated"]
    assert (u["name"], sorted(u["changed"]), u["kept"]) == ("Alpha Fixture", ["email", "linkedin"], None)
    d2 = draft_of(db, opp["id"])
    assert (d2["subject"], d2["version"]) == ("Onboarding at Alpha Fixture", d["version"] + 1)
    assert d2["body"] == NEW_BODY.replace("[First name]", "Lina").replace("[Company]", "Alpha Fixture")
    assert d2["linkedin_note"] == NEW_NOTE.replace("[First name]", "Lina")
    assert d2["linkedin_message"] == "Thanks, Lina. How long does onboarding a new client take at Alpha Fixture?"
    assert db.one("SELECT count(*) AS n FROM engine_draft_approvals WHERE draft_id=%s AND status='active'", (d["id"],))["n"] == 0
    assert [p["text"] for p in uploads.pain_points(db, res.campaign_id, co)] == ["Client onboarding"]

    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get(
        f"/engine?campaign={res.campaign_id}&uploaded=1").text
    assert "Uploaded list-v2.csv, added to this list." in page
    assert "Updated 1 already in this list with the new sheet: Alpha Fixture" in page


def test_what_has_already_gone_is_kept_when_the_sheet_is_uploaded_again(db):
    rt, _, _, co, opp = run_sheet(db)
    d = draft_of(db, opp["id"])
    db.run("UPDATE engine_drafts SET status='sent' WHERE id=%s", (d["id"],))
    again = upload_again(db, rt)
    (u,) = again.report["updated"]
    assert u["changed"] == [] and u["kept"] == "email already started, so kept"
    assert draft_of(db, opp["id"])["subject"] == d["subject"]


def test_the_linkedin_texts_are_kept_once_linkedin_started_and_the_email_still_changes(db):
    rt, _, _, co, opp = run_sheet(db)
    d = draft_of(db, opp["id"])
    db.run("INSERT INTO engine_linkedin_outreach(opportunity_id, contact_id, route, state, inviting_at) "
           "VALUES (%s,%s,'linkedin','invited',now())", (opp["id"], d["contact_id"]))
    (u,) = upload_again(db, rt).report["updated"]
    assert (u["changed"], u["kept"]) == (["email"], "LinkedIn already started, so kept")
    d2 = draft_of(db, opp["id"])
    assert d2["subject"] == "Onboarding at Alpha Fixture" and d2["linkedin_note"] == d["linkedin_note"]
