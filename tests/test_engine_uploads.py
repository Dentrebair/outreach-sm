"""D-068: an uploaded list of companies, their challenges and contacts, the company board and the company page.

Companies, people, profiles and addresses are synthetic fixtures; DNS, the model and ReachHunt are fakes.
"""
from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from dentrebair.api.app import create_app
from dentrebair.engine import board, uploads
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.linkedin import run_checks
from dentrebair.engine.tasks import run_one
from tests.conftest import make_settings
from tests.helpers import make_rt
from tests.test_engine_email_lookup import FakeReachHunt
from tests.test_engine_linkedin import ActivityClient
from tests.engine_kit import DOMAIN, SARA, FakeVerifier, buyers, draft_of, drafter, outreach, person  # noqa: F401
from tests.engine_kit import work  # noqa: F401
from tests.engine_kit import FakeFetcher, drain, make_engine  # noqa: F401

pytestmark = pytest.mark.critical

HEAD = "Company,Website,Country,City,Challenge,Challenge link,Challenge date,Contact name,Title,LinkedIn,Email,Phone\n"


def csv_bytes(*rows: str) -> bytes:
    return (HEAD + "\n".join(rows) + "\n").encode()


@pytest.fixture
def cfg_engine():
    return EngineConfig.load()


def upload(db, cfg, data: bytes, *, name="Upload test (FIXTURE)", usd=None):
    return uploads.import_upload(db, cfg, filename="list.csv", data=data, campaign_name=name, company_usd=usd, actor="test",
                                 is_mock=True)


def moved_to_contacts(db, cid):
    """The list is finished and moved to Contacts in full, so the next sheet starts a list of its own (D-115)."""
    db.run("UPDATE engine_campaign_companies SET moved_at=now(), moved_by='test' WHERE campaign_id=%s", (cid,))


def paused(db, cid):
    """The list is paused: a new sheet starts a list of its own instead of joining it (D-115)."""
    db.run("UPDATE engine_research_campaigns SET status='paused' WHERE id=%s", (cid,))


# ================================================================ reading the file
def test_rows_with_the_same_website_are_one_company_with_up_to_four_contacts():
    rows = [f"Alpha Fixture,https://alpha-fixture.example,AE,Dubai,Quotes take days,,,Person {n} Fixture,Manager {n},,,"
            for n in "ABCDE"]
    p = uploads.parse("list.csv", csv_bytes(*rows, "Beta Fixture,beta-fixture.example,ae,,,,,,,,,"))
    assert [c.domain for c in p.companies] == ["alpha-fixture.example", "beta-fixture.example"]
    alpha, beta = p.companies
    assert [c.name for c in alpha.contacts] == ["Person A Fixture", "Person B Fixture", "Person C Fixture", "Person D Fixture"]
    assert alpha.challenge == "Quotes take days" and beta.contacts == [] and beta.country == "AE"
    assert p.rejected == [] and p.warnings == ["line 6: Alpha Fixture: more than 4 contacts; Person E Fixture was left out"]


def test_missing_required_columns_import_nothing():
    with pytest.raises(uploads.UploadError, match="needs a Company column"):            # D-070: only Company is required
        uploads.parse("list.csv", b"Name of firm,City\nAlpha Fixture,Dubai\n")
    no_site = uploads.parse("list.csv", b"Company,City\nAlpha Fixture,Dubai\n")           # D-088: kept without a website
    assert [(c.name, c.domain, c.city) for c in no_site.companies] == [("Alpha Fixture", None, "Dubai")] and not no_site.rejected
    with pytest.raises(uploads.UploadError, match=".xlsx or .csv"):
        uploads.parse("list.pdf", b"x")


def test_bad_values_are_reported_row_by_row_and_good_parts_kept():
    p = uploads.parse("list.csv", csv_bytes(
        "Alpha Fixture,alpha-fixture.example,United Arab Emirates,,,,,,Manager,,mgr@alpha-fixture.example,",  # no name
        "Alpha Fixture,alpha-fixture.example,AE,,,,,Lina Fixture,CFO,https://example.com/lina,not-an-address,+971 4 000",
        "Alpha Fixture,alpha-fixture.example,AE,,,,,Lina Fixture,CFO,,,",                     # listed twice
        "Gamma Fixture,,AE,,,,,,,,,",                                                         # no website
        "Delta Fixture,delta-fixture.example,Atlantis,,,,,,,,,",                              # unknown country: kept, left blank
        "Omega Fixture,omega-fixture.example,IN,,Slow invoicing,ftp://x,someday,Ravi Fixture,Partner,linkedin.com/in/ravi-fixture,ravi@omega-fixture.example,"))
    alpha, gamma, delta, omega = p.companies                                # D-088: only the name is required
    assert alpha.country == "AE" and [c.name for c in alpha.contacts] == ["Lina Fixture"] and delta.country is None
    assert (gamma.domain, gamma.website) == (None, None)
    lina = alpha.contacts[0]
    assert (lina.linkedin, lina.email, lina.phone) == (None, None, "+971 4 000")
    ravi = omega.contacts[0]
    assert ravi.linkedin == "https://linkedin.com/in/ravi-fixture" and ravi.email == "ravi@omega-fixture.example"
    assert omega.challenge_url is None and omega.challenge_date is None
    assert p.rejected == []                                                 # D-088: nothing but a missing name leaves a row out
    said = " | ".join(p.warnings)
    assert "line 2: Alpha Fixture: a contact needs a name" in said and "line 3: Alpha Fixture: Lina Fixture's LinkedIn" in said
    assert alpha.extra.get("Title") == ["Manager"]                       # D-089: a role with no person is context
    assert "line 3: Alpha Fixture: Lina Fixture's email 'not-an-address' is not an address" in said and "line 4" not in said
    assert any("'Atlantis'" in w and "left blank" in w for w in p.warnings)
    assert any("not a web address" in w for w in p.warnings) and any("not understood" in w for w in p.warnings)


def test_an_xlsx_with_dates_and_numeric_phones_is_read():
    wb = Workbook()
    ws = wb.active
    ws.append(uploads.COLUMNS + ["Notes"])
    ws.append(["Alpha Fixture", "https://alpha-fixture.example", "AE", "Dubai", "Hiring three planners", "job posting",
               "https://news.example/a", None, dt.datetime(2026, 11, 2), None, None, None,
               "Lina Fixture", "Head of Planning", None, "lina@alpha-fixture.example", 971500000000, None, None, None, None, "x"])
    buf = io.BytesIO()
    wb.save(buf)
    p = uploads.parse("list.xlsx", buf.getvalue())
    co = p.companies[0]
    assert co.challenge_date == dt.date(2026, 11, 2) and co.contacts[0].phone == "971500000000"
    assert p.warnings == [] and co.extra == {"Notes": ["x"]}                # D-088: other columns are kept as context


def test_the_template_has_every_column_and_says_what_goes_in_each():
    wb = load_workbook(io.BytesIO(uploads.template_xlsx()))
    assert [c.value for c in wb["Companies"][1]] == uploads.COLUMNS
    assert {r[0].value for r in wb["How to fill"].iter_rows(min_row=2) if r[0].value} == set(uploads.COLUMNS)
    with pytest.raises(uploads.UploadError, match="no data"):
        uploads.parse("t.xlsx", uploads.template_xlsx())


# ================================================================ writing it
def test_an_upload_makes_a_running_campaign_with_its_budget_notes_and_contacts(db, cfg_engine):
    res = upload(db, cfg_engine, csv_bytes(
        "Alpha Fixture,https://alpha-fixture.example,AE,Dubai,Quotes take days,https://news.example/a,2026-11-02,"
        "Lina Fixture,Head of Planning,https://www.linkedin.com/in/lina-fixture,LINA@alpha-fixture.example,+971 4 000",
        "Alpha Fixture,https://alpha-fixture.example,AE,Dubai,,,,Omar Fixture,CEO,,,",
        "Beta Fixture,beta-fixture.example,IN,,,,,,,,,"), usd=Decimal("0.45"))
    camp = db.one("SELECT * FROM engine_research_campaigns WHERE id=%s", (res.campaign_id,))
    assert camp["status"] == "running" and camp["config"]["upload"] is True
    assert (camp["company_budget_usd"], camp["budget_usd"]) == (Decimal("0.45"), Decimal("0.90"))
    assert camp["company_reserve_usd"] < camp["company_budget_usd"]
    assert [c["name"] for c in res.report["created"]] == ["Alpha Fixture", "Beta Fixture"] and res.report["contacts"] == 2
    alpha = res.report["created"][0]["company_id"]
    note = uploads.note_for(db, res.campaign_id, alpha)
    assert note["challenge"] == "Quotes take days" and note["challenge_date"] == dt.date(2026, 11, 2)
    people = uploads.uploaded_contacts(db, res.campaign_id, alpha)
    assert [(p["full_name"], p["position"], p["anchor"]) for p in people] == [("Lina Fixture", 1, "operator_upload"),
                                                                              ("Omar Fixture", 2, "operator_upload")]
    assert people[0]["email"] == "lina@alpha-fixture.example" and people[0]["phone"] == "+971 4 000"
    em = db.one("SELECT * FROM engine_contact_emails WHERE contact_id=%s", (people[0]["id"],))
    assert (em["source"], em["status"]) == ("operator", "NOT_VERIFIED")
    queued = db.all("SELECT kind FROM engine_research_tasks WHERE campaign_id=%s AND status='queued'", (res.campaign_id,))
    assert [t["kind"] for t in queued] == ["screen", "screen"]
    assert db.one("SELECT report FROM engine_uploads WHERE id=%s", (res.upload_id,))["report"]["contacts"] == 2


def test_known_companies_are_linked_not_copied_and_one_without_a_website_is_kept(db, cfg_engine):
    first = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,AE,,,,,,,,,"))
    moved_to_contacts(db, first.campaign_id)
    again = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,AE,,,,,,,,,",
                                             "Ghost Fixture,,AE,,,,,,,,,"))
    assert [c["company_id"] for c in again.report["duplicate"]] == [first.report["created"][0]["company_id"]]
    assert [c["name"] for c in again.report["created"]] == ["Ghost Fixture"] and again.report["rejected"] == []
    ghost = db.one("SELECT * FROM engine_companies WHERE id=%s", (again.report["created"][0]["company_id"],))
    assert (ghost["canonical_domain"], ghost["website"]) == (None, None)
    camp = db.one("SELECT budget_usd FROM engine_research_campaigns WHERE id=%s", (again.campaign_id,))
    assert camp["budget_usd"] == 2 * cfg_engine.budgets.upload_company_usd


def test_uploading_again_gives_known_companies_a_fresh_pass_and_never_asks_if_a_name_is_the_same(db, cfg_engine):
    """D-091: a company stopped by an earlier list, or matched by name without a website, is worked through afresh
    for the new list; a similar name is a new company, not a question."""
    first = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,US,Lansing,,,,,,,,",
                                             "Doggy Fixture,,US,Lansing,,,,,,,,"))
    ids = {c["name"]: c["company_id"] for c in first.report["created"]}
    db.run("UPDATE engine_research_tasks SET status='completed', termination_reason='completed' WHERE campaign_id=%s",
           (first.campaign_id,))
    db.run("UPDATE engine_companies SET state='rejected', termination_reason='insufficient_evidence' WHERE id=%s",
           (ids["Alpha Fixture"],))
    db.run("UPDATE engine_companies SET identity_status='needs_review', identity_note='may be the same business' WHERE id=%s",
           (ids["Doggy Fixture"],))
    moved_to_contacts(db, first.campaign_id)
    again = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,US,Lansing,,,,,,,,",
                                             "Doggy Fixture,,US,Lansing,,,,,,,,",
                                             "Doggy Fixtures,,US,Lansing,,,,,,,,"))
    assert sorted(c["company_id"] for c in again.report["duplicate"]) == sorted(ids.values())
    assert [c["name"] for c in again.report["created"]] == ["Doggy Fixtures"] and again.report["needs_review"] == []
    for co in ids.values():
        assert db.one("SELECT state, identity_status, identity_note FROM engine_companies WHERE id=%s", (co,)) == \
            {"state": "new", "identity_status": "confirmed", "identity_note": None}
    assert screened(db, again.campaign_id) == ["Alpha Fixture", "Doggy Fixture", "Doggy Fixtures"]


def test_a_file_with_nothing_importable_makes_no_campaign(db, cfg_engine):
    before = db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"]
    with pytest.raises(uploads.UploadError) as err:
        upload(db, cfg_engine, csv_bytes(",ghost-fixture.example,AE,,,,,,,,,"))
    assert err.value.rejected == [(2, "needs the company's name")]
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"] == before


# ================================================================ screening and research
SHEET = "Company,Website,Country,Pain point,Link,Quote,Automation,Why it fits,Contact name,Title,Team size\n"


def screen_now(db, rt, data: bytes):
    res = upload(db, rt.cfg, data)
    co = res.report["created"][0]["company_id"]
    tid = db.one("SELECT id FROM engine_research_tasks WHERE company_id=%s AND kind='screen'", (co,))["id"]
    run_one(db, rt.gateway, rt.handlers, owner="test", task_id=str(tid))
    return res, co


def test_a_quote_found_on_its_page_becomes_the_offer_and_the_contact_step_starts(db):
    """D-088: the sheet is the research: no model call, no research or verification; the buyer step is queued."""
    rt, _, llm = make_engine(db, fetcher=FakeFetcher({
        "https://news.example/alpha": "Alpha Fixture in Dubai is hiring three planners to cope with quote volume (FIXTURE)."}))
    res, co = screen_now(db, rt, (SHEET + "Alpha Fixture,alpha-fixture.example,AE,Quotes take days,https://news.example/alpha,"
                                  "hiring three planners to cope with quote volume,,,Lina Fixture,Head of Planning,40\n"
                                  "Alpha Fixture,alpha-fixture.example,AE,,,,Quote drafting,Forwarders quote daily,,,\n").encode())
    assert llm.calls == []                                                   # nothing asked of a model
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    assert (opp["title"], opp["sheet_offer"], opp["verdict"], opp["state"]) == ("Quotes take days", "pain_point", "supported",
                                                                               "candidate")
    claim = db.one("SELECT cl.*, ce.quote FROM engine_opportunity_claims oc JOIN engine_claims cl ON cl.id=oc.claim_id "
                   "JOIN engine_claim_evidence ce ON ce.claim_id=cl.id WHERE oc.opportunity_id=%s", (opp["id"],))
    assert (claim["verification"], claim["basis"], claim["quote"]) == ("confirmed", "third_party",
                                                                       "hiring three planners to cope with quote volume")
    assert db.one("SELECT state FROM engine_companies WHERE id=%s", (co,))["state"] == "researched"
    kinds = {t["kind"] for t in db.all("SELECT kind FROM engine_research_tasks WHERE company_id=%s", (co,))}
    assert kinds == {"screen", "buyer"}                                      # no research, verification or solution task
    assert uploads.note_for(db, res.campaign_id, co)["extra"] == {"Team size": "40"}
    st = board.statuses(db, res.campaign_id, co)[0]
    assert [s.name for s in st.steps] == ["Added", "Evidence checked", "Contact chosen", "Channel decided", "Drafts written", "Send"]
    assert st.steps[1].detail == "1 pain point with evidence; offering: Quotes take days"


def test_without_evidence_the_sheets_automation_is_offered_stating_no_company_fact(db):
    fetcher = FakeFetcher({"https://news.example/alpha": "A page about something else entirely, long enough to read (FIXTURE)."})
    rt, _, _ = make_engine(db, fetcher=fetcher)
    _, co = screen_now(db, rt, (SHEET + "Alpha Fixture,alpha-fixture.example,AE,Quotes take days,https://news.example/alpha,"
                                "not on that page,,,,,\n"
                                "Alpha Fixture,alpha-fixture.example,AE,Slow onboarding,https://www.linkedin.com/posts/x,,,,,,\n"
                                "Alpha Fixture,alpha-fixture.example,AE,,,,Quote drafting,Forwarders quote daily,,,\n").encode())
    assert not any("linkedin" in u for u in fetcher.calls)                   # a LinkedIn page is never opened
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    assert (opp["title"], opp["sheet_offer"], opp["verdict"]) == ("Quote drafting", "automation", "validation_first")
    assert opp["value_hypothesis"] == "Forwarders quote daily"
    assert not db.one("SELECT 1 AS x FROM engine_opportunity_claims WHERE opportunity_id=%s", (opp["id"],))


OFFER_BODY = ("Hello Lina,\n\nMany freight forwarders draft every quote by hand. We set up quote drafting that fills in "
              "the routine parts for the team to check.\n\nWould something like that help at Alpha Fixture?")


def test_an_automation_offer_is_drafted_as_a_question_that_cites_no_claim(db):
    rt, _, llm = make_engine(db, fetcher=FakeFetcher())
    _, co = screen_now(db, rt, b"Company,Website,Automation,Why it fits,Contact name,Title,Email,Team size\n"
                               b"Alpha Fixture,alpha-fixture.example,Quote drafting,Forwarders quote daily,Lina Fixture,"
                               b"Head of Operations,lina@alpha-fixture.example,40\n")
    llm.responses["engine_buyers"] = buyers(person("Lina Fixture", "Head of Operations", "Lina Fixture",
                                                   "Lina Fixture, Head of Operations"))
    llm.responses["engine_draft"] = drafter(body=OFFER_BODY, subject="Quote drafting at Alpha Fixture", claims=())
    drain(db, rt)
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    d = draft_of(db, opp["id"])
    assert d is not None, [t["last_error"] for t in db.all("SELECT last_error FROM engine_research_tasks WHERE company_id=%s", (co,))]
    assert (d["readiness"], d["claims"], d["status"], d["problems"]) == ("L1", [], "ready", [])
    assert d["recipient"] == "lina@alpha-fixture.example"
    brief = [c["user"] for c in llm.calls if c["worker"] == "engine_draft"][-1]
    assert "Offer mode (D-088): Quote drafting" in brief and "Team size: 40" in brief


def test_an_unchecked_pain_point_is_offered_as_a_question_rather_than_stopping(db):
    """D-089 (was: stops with "nothing to offer"): with no evidence and no automation, the sheet's pain point is still
    offered, stating no fact about the company."""
    rt, _, _ = make_engine(db, fetcher=FakeFetcher())
    res, co = screen_now(db, rt, (SHEET + "Alpha Fixture,alpha-fixture.example,AE,Quotes take days,"
                                  "https://www.linkedin.com/posts/someone-fixture,,,,,,\n").encode())
    points = uploads.pain_points(db, res.campaign_id, co)
    assert [(p["status"], p["evidence_id"]) for p in points] == [("no_quote", None)]
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    assert (opp["title"], opp["sheet_offer"], opp["verdict"]) == ("Quotes take days", "automation", "validation_first")
    assert not db.one("SELECT 1 AS x FROM engine_opportunity_claims WHERE opportunity_id=%s", (opp["id"],))
    assert db.one("SELECT state FROM engine_companies WHERE id=%s", (co,))["state"] == "researched"
    step = board.statuses(db, res.campaign_id, co)[0].steps[1]
    assert (step.status, step.detail) == ("done", "no pain point has evidence; offering from your sheet: Quotes take days")
    line = uploads.note_line(points)
    assert line.startswith("Operator's pain points and automation suggestions") and "a lead to check, not evidence" in line


GENERAL_BODY = ("Hello,\n\nMany small manufacturers answer the same order questions by email every day. We set up an "
                "assistant that drafts those replies for the team to check.\n\nWould something like that help at Beta Fixture?")


def test_with_nothing_in_the_sheet_a_general_offer_is_drafted_from_the_companys_description(db):
    """D-089: a company with only its name and a description still gets drafts: a general automation, asked."""
    rt, _, llm = make_engine(db, fetcher=FakeFetcher())
    res, co = screen_now(db, rt, b"Company,Industry,Business model\n"
                                 b"Beta Fixture,Metal fabrication,Builds custom parts for local factories\n")
    opp = db.one("SELECT * FROM engine_opportunities WHERE company_id=%s", (co,))
    assert (opp["sheet_offer"], opp["verdict"], opp["state"]) == ("general", "validation_first", "candidate")
    assert board.statuses(db, res.campaign_id, co)[0].steps[1].detail == \
        "nothing specific in your sheet; the drafts offer an automation that fits their kind of business"
    llm.responses["engine_draft"] = drafter(body=GENERAL_BODY, subject="Order questions at Beta Fixture", claims=())
    drain(db, rt)
    d = draft_of(db, opp["id"])
    assert d is not None, [t["last_error"] for t in db.all("SELECT last_error FROM engine_research_tasks WHERE company_id=%s", (co,))]
    assert (d["readiness"], d["claims"], d["problems"]) == ("L1", [], [])
    brief = [c["user"] for c in llm.calls if c["worker"] == "engine_draft"][-1]
    assert "Offer mode (D-089)" in brief and "Industry: Metal fabrication" in brief


def test_a_company_nobody_can_be_reached_at_moves_to_no_contact_found_by_itself(db, policy):
    """D-092: once the buyer has no LinkedIn route, no usable email and nothing still looking, the row moves to its
    own section; while a lookup runs, or once an address is found, it stays in the main table."""
    rt, _, _ = make_engine(db, fetcher=FakeFetcher())
    res, co = screen_now(db, rt, b"Company,Website,Automation\nAlpha Fixture,alpha-fixture.example,Quote drafting\n")
    opp = db.one("SELECT id FROM engine_opportunities WHERE company_id=%s", (co,))["id"]
    lina = db.one("INSERT INTO engine_contacts(company_id, full_name, name_key, role, anchor, evidence, verified_on) "
                  "VALUES (%s, 'Lina Fixture', 'lina fixture', 'CFO', 'operator_upload', '{}', current_date) RETURNING id", (co,))["id"]
    db.run("INSERT INTO engine_opportunity_contacts(opportunity_id, contact_id, fit, relevance, is_buyer) "
           "VALUES (%s, %s, 'owner_of_outcome', 'fixture', true)", (opp, lina))
    db.run("UPDATE engine_opportunities SET contact_pending=true WHERE id=%s", (opp,))
    assert board.statuses(db, res.campaign_id, co)[0].no_contact == "no LinkedIn profile or email address found for Lina Fixture"
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine?campaign={res.campaign_id}").text
    assert "No contact found (1)" in page and "Every company is in No contact found below." in page
    assert " Delete list</summary>" in page

    db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, reason, status) VALUES (%s,%s,'fixture','finding')",
           (lina, opp))
    assert board.statuses(db, res.campaign_id, co)[0].no_contact is None                   # still looking
    db.run("UPDATE engine_email_lookups SET status='not_found' WHERE contact_id=%s", (lina,))
    db.run("UPDATE engine_opportunities SET contact_pending=false WHERE id=%s", (opp,))      # an address was found
    assert board.statuses(db, res.campaign_id, co)[0].no_contact is None
    assert "No contact found" not in client.get(f"/engine?campaign={res.campaign_id}").text


def workbook(*tabs: tuple[str, list[list]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in tabs:
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_every_tab_of_a_workbook_is_read_and_merged_by_company_id(db):
    """D-089: each tab has its own columns; Company ID, website or name ties the rows to one company."""
    data = workbook(
        ("Companies", [["Company ID", "Company", "Website", "Industry"],
                       ["C-1", "Alpha Fixture", "https://alpha-fixture.example", "Freight forwarding"],
                       ["C-2", "Gamma Fixture", None, "Bakery"]]),
        ("Process", [["Company ID", "Company", "Role", "Task hypothesis"],
                     ["C-1", "Alpha Fixture", "Sales desk", "Draft freight quotes from emailed requests"]]),
        ("Opportunities", [["Opportunity ID", "Company ID", "Company", "Proposed solution", "Primary metric",
                            "Validation question", "Source URL"],
                           ["OP-1", "C-1", "Alpha Fixture", "Draft freight quotes from emailed requests", "Quote turnaround",
                            "How long does a quote take today?", "https://alpha-fixture.example/quote"]]),
        ("Decision-Makers", [["Company ID", "Company", "Contact name", "Title", "LinkedIn URL", "Professional email",
                              "Company email"],
                             ["C-1", "Alpha Fixture", "Lina Fixture", "Head of Sales", None, "lina@alpha-fixture.example",
                              "info@alpha-fixture.example"]]),
        ("Sales Pipeline", [["Company ID", "Company", "Primary opportunity", "Decision-maker"],
                            ["C-1", "Alpha Fixture", "Draft freight quotes from emailed requests", "Lina Fixture"]]),
        ("Notes", [["Topic", "Text"], ["Method", "Searched public pages"]]))
    p = uploads.parse("list.xlsx", data)
    assert [c.name for c in p.companies] == ["Alpha Fixture", "Gamma Fixture"] and p.rejected == []
    assert p.warnings == ["tab 'Notes' has no Company or Company ID column; not read"]
    alpha = p.companies[0]
    [auto] = alpha.pain_points                                               # the same solution on three tabs is one
    assert (auto.kind, auto.text, auto.url) == ("automation", "Draft freight quotes from emailed requests",
                                                "https://alpha-fixture.example/quote")
    assert auto.angle == "measured by Quote turnaround; question to ask: How long does a quote take today?"
    [lina] = alpha.contacts                                                  # named on two tabs, one person
    assert (lina.title, lina.email) == ("Head of Sales", "lina@alpha-fixture.example")
    assert alpha.extra["Role"] == ["Sales desk"] and alpha.extra["Company email"] == ["info@alpha-fixture.example"]
    assert alpha.extra["Industry"] == ["Freight forwarding"] and p.companies[1].domain is None


# ================================================================ the buyer step
def add_upload(db, cid, co, *contacts, challenge=None):
    """Contacts (and a challenge) added to the pipeline fixture's company, as if its sheet had listed them."""
    with db.tx() as c:
        uid = str(c.execute("SELECT upload_id FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s",
                            (cid, co)).fetchone()["upload_id"])
        if challenge:
            c.execute("UPDATE engine_company_notes SET challenge=%s WHERE campaign_id=%s AND company_id=%s", (challenge, cid, co))
            seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM engine_pain_points WHERE campaign_id=%s AND company_id=%s",
                            (cid, co)).fetchone()["n"]
            c.execute("INSERT INTO engine_pain_points(campaign_id, company_id, upload_id, seq, text, status) "
                      "VALUES (%s,%s,%s,%s,%s,'no_link')", (cid, co, uid, seq, challenge))
        for pos, ct in enumerate(contacts, start=1):
            uploads._store_contact(c, co, uid, pos, ct, True)


def finish(db, x):
    while (t := work(db, x.rt)) is not None:
        x.tasks[t["kind"]] = t
    return x


LAYLA = uploads.Contact(2, "Layla Noor", "Head of Operations", "https://www.linkedin.com/in/layla-noor-fixture",
                        f"layla@{DOMAIN}", "+971 4 111")
KARIM = uploads.Contact(3, "Karim Fixture", "Office Assistant", None, None, None)


def test_the_buyer_is_chosen_from_your_contacts_without_searching_the_web(db, outreach):
    x = outreach(email=FakeVerifier(verify="UNKNOWN"), until="screen")
    add_upload(db, x.cid, x.co, KARIM, LAYLA, challenge="Quotes take days")
    x.llm.responses["engine_buyers"] = buyers(
        person("Karim Fixture", "Office Assistant", "Karim Fixture", "Karim Fixture, Office Assistant", fit="unlikely"),
        person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"))
    fetched = list(x.fetcher.calls)
    finish(db, x)
    assert x.tasks["buyer"]["status"] == "completed", x.tasks["buyer"]["last_error"]
    assert x.fetcher.calls == fetched                                          # no team page, no web search for people
    prompt = [c["user"] for c in x.llm.calls if c["worker"] == "engine_buyers"][-1]
    assert "operator_upload" in prompt and "Operator's pain points" in prompt and "a lead to check, not evidence" in prompt
    buyer = db.one("SELECT ct.*, oc.selection_reason FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                   "WHERE oc.opportunity_id=%s AND oc.is_buyer", (x.oid,))
    assert (buyer["full_name"], buyer["anchor"]) == ("Layla Noor", "operator_upload")
    em = db.one("SELECT * FROM engine_contact_emails WHERE contact_id=%s", (buyer["id"],))
    assert (em["email"], em["source"], em["status"]) == (f"layla@{DOMAIN}", "operator", "UNKNOWN")
    assert db.one("SELECT contact_pending FROM engine_opportunities WHERE id=%s", (x.oid,))["contact_pending"] is False
    assert draft_of(db, x.oid)["recipient"] == f"layla@{DOMAIN}"


def upload_then_web(on_upload, on_web):
    """D-086: the buyer step reads your contacts first, then the company's pages and the web when none owns the outcome."""
    return lambda user: on_upload(user) if "operator_upload" in user else on_web(user)


KARIM_UNLIKELY = buyers(person("Karim Fixture", "Office Assistant", "Karim Fixture", "Karim Fixture, Office Assistant", fit="unlikely"))


def test_when_no_contact_owns_the_outcome_the_web_is_searched_and_its_owner_chosen(db, outreach):
    x = outreach(email=FakeVerifier(), until="screen")
    add_upload(db, x.cid, x.co, KARIM)
    x.llm.responses["engine_buyers"] = upload_then_web(KARIM_UNLIKELY, buyers(SARA))
    finish(db, x)
    assert x.tasks["buyer"]["status"] == "completed", x.tasks["buyer"]["last_error"]
    workers = [c["worker"] for c in x.llm.calls if c["worker"] == "engine_buyers"]
    assert len(workers) == 2                                                    # your contacts, then the web
    oc = db.one("SELECT oc.*, ct.full_name, ct.anchor FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                "WHERE oc.opportunity_id=%s AND oc.is_buyer", (x.oid,))
    assert oc["full_name"] == "Sara Haddad" and oc["anchor"] != "operator_upload"


def test_when_no_contact_owns_the_outcome_and_the_web_has_no_one_the_first_listed_is_chosen(db, outreach):
    x = outreach(email=FakeVerifier(), until="screen")
    add_upload(db, x.cid, x.co, KARIM)
    x.llm.responses["engine_buyers"] = upload_then_web(KARIM_UNLIKELY, buyers(nothing="no one named"))
    finish(db, x)
    oc = db.one("SELECT oc.*, ct.full_name FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                "WHERE oc.opportunity_id=%s AND oc.is_buyer", (x.oid,))
    assert oc["full_name"] == "Karim Fixture" and "the first one you listed" in oc["selection_reason"]


def test_a_name_the_model_invents_is_not_taken_from_an_upload(db, outreach):
    x = outreach(email=FakeVerifier(), until="screen")
    add_upload(db, x.cid, x.co, LAYLA)
    x.llm.responses["engine_buyers"] = buyers(
        person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"),
        person("Invented Person", "Director", "Layla Noor", "Layla Noor, Head of Operations"))
    finish(db, x)
    names = [r["full_name"] for r in db.all("SELECT ct.full_name FROM engine_opportunity_contacts oc "
                                            "JOIN engine_contacts ct ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s", (x.oid,))]
    assert names == ["Layla Noor"]


# ================================================================ LinkedIn with an uploaded profile
class UploadClient(ActivityClient):
    """ReachHunt adding a lead from an uploaded profile's username."""

    def __init__(self, *, active=(), lead_name="Layla Noor"):
        super().__init__(active=active, people=[{"id": "ACoA-LAYLA", "firstName": "Layla", "website": f"https://{DOMAIN}"}])
        self.lead_row = {"id": "lead-layla", "platformId": "ACoA-LAYLA", "name": lead_name,
                         "profileUrl": "https://www.linkedin.com/in/layla-noor-fixture/"}

    def import_usernames(self, list_id, usernames, account_id):
        self.calls.append(("import_usernames", tuple(usernames), list_id))
        self.imported = True
        return {"queued": len(usernames)}


@pytest.mark.parametrize("active, label, words", [(("ACoA-LAYLA",), "LinkedIn DM", "active on LinkedIn"),
                                                  ((), "LinkedIn DM, not active", "has not posted on LinkedIn recently")])
def test_an_uploaded_profile_goes_on_linkedin_active_or_not(db, outreach, active, label, words):
    x = outreach(email=FakeVerifier(), linkedin=True, until="screen")
    add_upload(db, x.cid, x.co, LAYLA)
    x.llm.responses["engine_buyers"] = buyers(person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"))
    finish(db, x)
    rh = FakeReachHunt(UploadClient(active=active))
    run_checks(db, x.rt.cfg, rh)
    row = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s", (x.oid,))
    assert row["state"] == "adding" and row["credits"] == x.rt.cfg.buyers.reachhunt.credits_per_lead
    assert ("import_usernames", ("layla-noor-fixture",), rh.lists.get("enrich")) in rh.client.calls
    assert not any(c[0] == "search" for c in rh.client.calls)                 # no people search for an uploaded profile
    run_checks(db, x.rt.cfg, rh)
    row = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s", (x.oid,))
    assert (row["state"], row["route"], row["member_id"], row["recent_activity"]) == ("planned", "linkedin", "ACoA-LAYLA", bool(active))
    assert words in row["reason"]
    s = board.statuses(db, x.cid, x.co)[0]
    assert s.channel == label and (("Not active on LinkedIn" in s.flags) == (not active))


def test_an_uploaded_profile_never_added_falls_back_to_email(db, outreach):
    x = outreach(email=FakeVerifier(), linkedin=True, until="screen")
    add_upload(db, x.cid, x.co, LAYLA)
    x.llm.responses["engine_buyers"] = buyers(person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"))
    finish(db, x)
    rh = FakeReachHunt(UploadClient())
    run_checks(db, x.rt.cfg, rh)
    rh.client.imported = False                                                 # the lead never appears
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=x.rt.cfg.buyers.reachhunt.import_wait_hours + 1)
    run_checks(db, x.rt.cfg, rh, now=later)
    row = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s", (x.oid,))
    assert (row["state"], row["route"]) == ("failed", "email") and "never added your uploaded profile" in row["reason"]


# ================================================================ the board and the company page
def test_the_board_follows_each_company_through_its_steps(db, outreach):
    x = outreach(email=FakeVerifier(verify="UNKNOWN"), until="screen")
    add_upload(db, x.cid, x.co, LAYLA, challenge="Quotes take days")
    x.llm.responses["engine_buyers"] = buyers(person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"))
    finish(db, x)
    s = board.statuses(db, x.cid, x.co)[0]
    steps = {st.name: (st.status, st.detail) for st in s.steps}
    assert steps["Added"] == ("done", "from your upload") and steps["Evidence checked"][0] == "done"
    assert steps["Contact chosen"] == ("done", "Layla Noor, Head of Operations (from your upload)")
    assert steps["Channel decided"][1].startswith("Email") and steps["Drafts written"] == ("done", "email written")
    assert s.current.name == "Send" and s.current.status == "waiting"      # not "Sent" before anything went
    assert s.cost_usd >= 0 and s.note["challenge"] == "Quotes take days" and [c["full_name"] for c in s.contacts] == ["Layla Noor"]


def test_a_company_that_reached_its_budget_is_flagged(db, outreach):
    x = outreach(email=FakeVerifier(), until="screen")
    s = board.statuses(db, x.cid, x.co)[0]
    assert not s.at_budget and not s.flags
    db.run("INSERT INTO budget_ledger(scope, kind, amount, engine_campaign_id, engine_company_id, stage, entry) "
           "VALUES ('engine', 'cost_usd', %s, %s, %s, 'research', 'actual')", (s.budget_usd, x.cid, x.co))
    s = board.statuses(db, x.cid, x.co)[0]
    assert s.at_budget and s.flags == [f"Budget reached (${s.budget_usd:.2f} of ${s.budget_usd:.2f})"]


def test_the_pages_show_the_upload_board_and_company(db, policy):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get("/engine/upload?mode=file")                      # D-069: paste is the default view
    client.csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert page.status_code == 200 and 'name="company_usd"' in page.text and 'value="0.45"' in page.text
    assert client.get("/engine/upload-template.xlsx").content[:2] == b"PK"
    files = {"file": ("list.csv", csv_bytes("Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,,,"
                                            "Lina Fixture,Head of Planning,,,"), "text/csv")}
    r = client.post("/engine/upload", data={"csrf": client.csrf, "name": "Board (FIXTURE)", "company_usd": "0.45"}, files=files,
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("&uploaded=1")
    home = client.get(r.headers["location"])
    assert "Uploaded list.csv." in home.text and "Alpha Fixture" in home.text and "Quotes take days" in home.text
    assert "1 from your upload" in home.text and "of $0.45" in home.text
    assert 'class="list-name"' in home.text and "<span>Board (FIXTURE)</span>" in home.text      # D-110: the list in use, by name
    assert "Export approved drafts as CSV" in home.text and "Export approved drafts (CSV)" not in home.text
    cid = r.headers["location"].split("campaign=")[1].split("&")[0]
    co = db.one("SELECT id FROM engine_companies WHERE canonical_domain='alpha-fixture.example'")["id"]
    page = client.get(f"/engine/companies/{co}?campaign={cid}")
    assert page.status_code == 200 and "Pipeline" in page.text and "Your pain points" in page.text and "Lina Fixture" in page.text
    assert "Evidence checked" in page.text and "In progress" in page.text and ">Researched<" not in page.text   # D-088
    bad = client.post("/engine/upload", data={"csrf": client.csrf, "company_usd": "0.45"},
                      files={"file": ("list.csv", b"Company,City\n,Dubai\n", "text/csv")})
    assert bad.status_code == 400 and "Nothing was imported." in bad.text
    assert client.post("/engine/upload", data={"csrf": client.csrf, "company_usd": "9"}, files=files).status_code == 400


# ================================================================ batches (D-071)
def many(n: int) -> bytes:
    return csv_bytes(*(f"Co{i:02d} Fixture,co{i:02d}-fixture.example,AE,,,,,,,,," for i in range(1, n + 1)))


def screened(db, cid):
    return [r["name"] for r in db.all("SELECT co.name FROM engine_research_tasks t JOIN engine_companies co ON co.id=t.company_id "
                                      "WHERE t.campaign_id=%s AND t.kind='screen' ORDER BY co.name", (cid,))]


def settle(db, cid, names):
    """Stand-in for the pipeline: these companies end (screening rejected them), so they are finished on the board."""
    db.run("UPDATE engine_research_tasks t SET status='completed', termination_reason='completed', finished_at=now(), started_at=now() FROM engine_companies co "
           "WHERE co.id=t.company_id AND t.campaign_id=%s AND co.name = ANY(%s)", (cid, names))
    db.run("UPDATE engine_companies SET state='rejected', termination_reason='deprioritised' WHERE name = ANY(%s)", (names,))


def test_a_list_is_worked_on_ten_companies_at_a_time_in_its_order(db, cfg_engine):
    res = upload(db, cfg_engine, many(23))
    cid = res.campaign_id
    first = [f"Co{i:02d} Fixture" for i in range(1, 11)]
    assert screened(db, cid) == first                                             # only the first 10 start
    b = uploads.batches(db, cfg_engine, cid)
    assert (b.count, b.current, b.waiting) == (3, 1, 13)
    later = board.statuses(db, cid)[10]
    assert later.company["name"] == "Co11 Fixture" and later.current.name == "Evidence checked"
    assert later.current.detail == "queued, no. 11" and later.queued_no == 11 and later.current.status == "todo"

    settle(db, cid, first[:9])
    assert uploads.release_next(db, cfg_engine, cid) == [] and len(screened(db, cid)) == 10   # one still at work
    settle(db, cid, first[9:])
    assert len(uploads.release_next(db, cfg_engine, cid)) == 10
    assert screened(db, cid)[10:] == [f"Co{i:02d} Fixture" for i in range(11, 21)]
    assert uploads.batches(db, cfg_engine, cid).current == 2


def test_a_paused_list_lets_no_batch_in_and_settings_change_the_size(db, cfg_engine):
    cfg = cfg_engine.model_copy(update={"budgets": cfg_engine.budgets.model_copy(update={"upload_batch_size": 2})})
    res = upload(db, cfg, many(5))
    assert len(screened(db, res.campaign_id)) == 2
    settle(db, res.campaign_id, ["Co01 Fixture", "Co02 Fixture"])
    db.run("UPDATE engine_research_campaigns SET status='paused' WHERE id=%s", (res.campaign_id,))
    assert uploads.release_next(db, cfg, res.campaign_id) == []
    db.run("UPDATE engine_research_campaigns SET status='running' WHERE id=%s", (res.campaign_id,))
    assert len(uploads.release_next(db, cfg, res.campaign_id)) == 2


def test_the_next_batch_starts_when_you_press_the_button(db, policy, cfg_engine):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    res = upload(db, cfg_engine, many(12))
    cid = res.campaign_id
    form = client.get("/engine/upload")
    client.csrf = form.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    page = client.get(f"/engine?campaign={cid}")
    assert "batch 1 of 2" in page.text and "Next 2 start once these are drafted" in page.text
    assert client.post(f"/engine/campaigns/{cid}/next-batch", data={"csrf": client.csrf}).status_code == 409
    settle(db, cid, [f"Co{i:02d} Fixture" for i in range(1, 11)])
    assert len(screened(db, cid)) == 10                                            # nothing starts by itself
    page = client.get(f"/engine?campaign={cid}")
    assert 'action="/engine/campaigns/' in page.text and ">Start the next 2</button>" in page.text and 'class="link-btn"' in page.text
    r = client.post(f"/engine/campaigns/{cid}/next-batch", data={"csrf": client.csrf}, follow_redirects=False)
    assert r.status_code == 303 and len(screened(db, cid)) == 12
    assert db.one("SELECT actor FROM audit_log WHERE action='engine:batch_released' ORDER BY id DESC LIMIT 1")["actor"] != "engine:batches"


# ================================================================ deleting a list (D-073)
def test_deleting_a_list_moves_its_companies_to_contacts_and_the_same_sheet_starts_again(db, policy, cfg_engine):
    """D-138 (was D-073's erase): Delete list moves every company to Contacts, labelled Not sent, and stops their
    queued work; spending and the list's record stay. The list leaves Ranked opportunities, so the same sheet uploaded
    again starts a list of its own and its companies are worked again."""
    from dentrebair.engine.contacts_book import moved
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.csrf = client.get("/engine/upload").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    res = upload(db, cfg_engine, many(3))
    cid, co02 = res.campaign_id, db.one("SELECT id FROM engine_companies WHERE name='Co02 Fixture'")["id"]
    db.run("INSERT INTO budget_ledger(scope, kind, amount, engine_campaign_id, engine_company_id, stage, entry) "
           "VALUES ('engine', 'cost_usd', 0.07, %s, %s, 'research', 'actual')", (cid, co02))
    spent = db.one("SELECT sum(amount) AS s FROM budget_ledger")["s"]
    assert 'aria-label="Delete this list"' in client.get(f"/engine?campaign={cid}").text

    r = client.post(f"/engine/campaigns/{cid}/delete", data={"csrf": client.csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/contacts?moved=3"
    assert board.statuses(db, cid) == [] and uploads.open_list(db) is None
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE campaign_id=%s AND status='queued'", (cid,))["n"] == 0
    assert db.one("SELECT sum(amount) AS s FROM budget_ledger")["s"] == spent               # spending is kept
    assert sorted((m["company"], m["outcome"]) for m in moved(db, dry=True)) == \
        [("Co01 Fixture", "Not sent"), ("Co02 Fixture", "Not sent"), ("Co03 Fixture", "Not sent")]
    page = client.get(r.headers["location"]).text
    assert "Moved 3 here." in page and page.count("Not sent") >= 3
    with pytest.raises(uploads.UploadError):                                              # nothing left to move
        uploads.move_to_contacts(db, cid, None, "test")

    again = upload(db, cfg_engine, many(3))                                                 # the same sheet, from scratch
    assert again.campaign_id != cid
    assert screened(db, again.campaign_id) == ["Co01 Fixture", "Co02 Fixture", "Co03 Fixture"]


def test_ticked_companies_move_to_contacts_and_moving_the_last_one_ends_the_list(db, policy, cfg_engine):
    """D-138 (was D-090's erase): delete one row or the ticked rows; they move to Contacts and the rest stay. A company
    also in another list stays in that list. Moving the last one ends the list and opens Contacts."""
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.csrf = client.get("/engine/upload").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    other = upload(db, cfg_engine, many(1), name="Other list (FIXTURE)")                  # Co01 is also in another list
    paused(db, other.campaign_id)
    cid = upload(db, cfg_engine, many(3)).campaign_id
    ids = {r["name"]: str(r["id"]) for r in db.all("SELECT id, name FROM engine_companies WHERE name LIKE 'Co0%%'")}
    page = client.get(f"/engine?campaign={cid}").text
    assert "Delete selected" in page and page.count('aria-label="Delete: ') == 3 and "move to Contacts" in page

    r = client.post(f"/engine/campaigns/{cid}/companies/delete", data={"csrf": client.csrf, "only": ids["Co02 Fixture"]},
                    follow_redirects=False)
    assert r.headers["location"] == f"/engine?campaign={cid}&moved=1"
    assert "Moved 1 to" in client.get(r.headers["location"]).text
    client.post(f"/engine/campaigns/{cid}/companies/delete", data={"csrf": client.csrf, "companies": [ids["Co01 Fixture"]]},
                follow_redirects=False)
    assert [s.company["name"] for s in board.statuses(db, cid)] == ["Co03 Fixture"]
    assert [s.company["name"] for s in board.statuses(db, other.campaign_id)] == ["Co01 Fixture"]   # still in its other list

    r = client.post(f"/engine/campaigns/{cid}/companies/delete", data={"csrf": client.csrf, "companies": [ids["Co03 Fixture"]]},
                    follow_redirects=False)
    assert r.headers["location"] == "/contacts?moved=1" and board.statuses(db, cid) == []      # the last one: the list ends
    assert len(db.all("SELECT 1 FROM engine_companies WHERE name LIKE 'Co0%%'")) == 3       # nothing erased


def test_any_list_can_be_deleted_not_only_an_uploaded_one(db, outreach):
    """D-092, D-138: a research campaign from before the uploads moves to Contacts the same way."""
    x = outreach(email=FakeVerifier(), until="screen")
    assert uploads.move_to_contacts(db, x.cid, None, "test")["list_done"] is True
    assert board.statuses(db, x.cid) == []


def test_a_company_moved_before_its_batch_is_never_let_in(db, cfg_engine):
    """D-138: deleting a company still waiting for its batch takes it out of the batch counts, and Start the next
    never lets it in."""
    res = upload(db, cfg_engine, many(12))
    cid = res.campaign_id
    late = db.one("SELECT id FROM engine_companies WHERE name='Co12 Fixture'")["id"]
    assert uploads.batches(db, cfg_engine, cid).waiting == 2
    uploads.move_to_contacts(db, cid, [str(late)], "test")
    assert uploads.batches(db, cfg_engine, cid).waiting == 1
    settle(db, cid, [f"Co{i:02d} Fixture" for i in range(1, 11)])
    assert uploads.release_next(db, cfg_engine, cid) == [str(db.one("SELECT id FROM engine_companies WHERE name='Co11 Fixture'")["id"])]
    assert "Co12 Fixture" not in screened(db, cid)


def test_only_the_list_in_use_shows_and_the_others_wait_in_a_menu(db, policy, cfg_engine):
    """D-110: one list on the page by its short name; the others are a link away, in the Other lists menu."""
    old = upload(db, cfg_engine, csv_bytes("Old Fixture,old-fixture.example,AE,Dubai,Slow quotes,,,,,,,"), name="Upload Dentrebair_old.csv 2026-12-12")
    paused(db, old.campaign_id)
    new = upload(db, cfg_engine, csv_bytes("New Fixture,new-fixture.example,AE,Dubai,Slow quotes,,,,,,,"), name="Upload Dentrebair_new.csv 2026-12-13")
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine?campaign={new.campaign_id}").text
    name, menu = page.split('class="list-name"', 1)[1].split("</h2>", 1)[0], page.split('class="list-switch"', 1)[1].split("</details>", 1)[0]
    assert "<span>new</span>" in name and "Other lists (1)" in menu
    assert f'href="/engine?campaign={old.campaign_id}"' in menu and ">old</a>" in menu and "new</a>" not in menu
    assert 'class="list-tabs"' not in page


# ================================================================ a new sheet joins the open list (D-115)
def test_a_new_sheet_joins_the_open_list_after_its_unfinished_companies(db, policy, cfg_engine):
    first = upload(db, cfg_engine, many(3), usd=Decimal("0.30"))
    again = upload(db, cfg_engine, csv_bytes("Co02 Fixture,co02-fixture.example,AE,,,,,,,,,",
                                             "Co09 Fixture,co09-fixture.example,AE,,,,,,,,,"), usd=Decimal("0.40"))
    assert again.campaign_id == first.campaign_id and again.report["appended"] is True
    assert [c["name"] for c in again.report["created"]] == ["Co09 Fixture"]
    assert [u["name"] for u in again.report["updated"]] == ["Co02 Fixture"]                 # already in this list: updated
    order = [r["name"] for r in db.all("SELECT co.name FROM engine_company_notes n JOIN engine_companies co ON co.id=n.company_id "
                                       "WHERE n.campaign_id=%s ORDER BY n.position", (first.campaign_id,))]
    assert order == ["Co01 Fixture", "Co02 Fixture", "Co03 Fixture", "Co09 Fixture"]        # appended after the others
    camp = db.one("SELECT budget_usd, company_budget_usd FROM engine_research_campaigns WHERE id=%s", (first.campaign_id,))
    assert (camp["budget_usd"], camp["company_budget_usd"]) == (Decimal("0.30") * 3 + Decimal("0.40"), Decimal("0.40"))
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns WHERE (config->>'upload')='true'")["n"] == 1

    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    page = client.get(f"/engine?campaign={first.campaign_id}&uploaded=1").text
    assert "Uploaded list.csv, added to this list." in page and "Updated 1 already in this list with the new sheet: Co02 Fixture" in page
    assert "Other lists" not in page and "Co09 Fixture" in page and "Co01 Fixture" in page


def test_once_the_list_is_moved_to_contacts_a_new_sheet_starts_a_new_list(db, cfg_engine):
    first = upload(db, cfg_engine, many(2))
    moved_to_contacts(db, first.campaign_id)
    again = upload(db, cfg_engine, many(3))
    assert again.campaign_id != first.campaign_id and again.report["appended"] is False
    assert [c["name"] for c in again.report["duplicate"]] == ["Co01 Fixture", "Co02 Fixture"]


def test_a_pasted_list_joins_the_open_list_and_its_own_is_hidden(db, policy, cfg_engine):
    from dentrebair.engine.repo import create_campaign
    first = upload(db, cfg_engine, many(1))
    pending = create_campaign(db, "Pasted list (FIXTURE)", cfg_engine, actor="test",
                              config={"upload": True, "source": "paste", "pending": True, "filename": "pasted.csv"})
    res = uploads.import_upload(db, cfg_engine, filename="pasted.csv", data=many(2), campaign_name=None, company_usd=None,
                                actor="test", is_mock=True, campaign_id=pending)
    assert res.campaign_id == first.campaign_id and [c["name"] for c in res.report["created"]] == ["Co02 Fixture"]
    assert db.one("SELECT config->>'merged_into' AS m FROM engine_research_campaigns WHERE id=%s", (pending,))["m"] == \
        first.campaign_id
    page = TestClient(create_app(make_rt(db, make_settings(), policy))).get("/engine").text
    assert "Other lists" not in page and "Pasted list (FIXTURE)" not in page


def test_the_list_page_shows_twenty_companies_a_page():
    from dentrebair.api.routes import lists as web
    assert web.PER_PAGE == 20


def test_european_countries_a_body_column_and_one_warning_for_subjects_without_text():
    """D-134: Ireland, Netherlands and Germany are known; a plain Body column is the email's text; companies whose
    email has a subject but no text get one warning naming the columns the app did not read."""
    data = (b"Company,Website,Country,Subject,Body\n"
            b"Alpha Fixture,alpha-fixture.example,Ireland,Quick question,Hi there\n"
            b"Beta Fixture,beta-fixture.example,Netherlands,,\n"
            b"Gamma Fixture,gamma-fixture.example,Germany,,\n")
    p = uploads.parse("list.csv", data)
    assert [c.country for c in p.companies] == ["IE", "NL", "DE"] and p.warnings == []
    assert p.companies[0].drafts[0].texts == {"email_subject": "Quick question", "email_body": "Hi there"}
    rows = b"".join(f"{n} Fixture,{n.lower()}-fixture.example,the UK,Hello,Hi {n}\n".encode() for n in ("A", "B", "C"))
    p = uploads.parse("list.csv", b"Company,Website,Country,Subject,Outreach copy v2\n" + rows)
    assert p.warnings == ["3 companies (A Fixture, B Fixture, C Fixture): an email subject with no email text, so the app "
                          "writes the email itself. Name the column with the email text Email body. Columns the app did not "
                          "use: Outreach copy v2."]
    assert {c.country for c in p.companies} == {"GB"}
