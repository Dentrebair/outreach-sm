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
from dentrebair.persistence.db import J
from tests.conftest import make_settings
from tests.helpers import make_rt
from tests.test_engine_email_lookup import FakeReachHunt
from tests.test_engine_linkedin import ActivityClient
from tests.test_engine_outreach import DOMAIN, SARA, FakeVerifier, buyers, draft_of, outreach, person  # noqa: F401
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401
from tests.test_engine_screening import FakeFetcher, answer, make_engine

pytestmark = pytest.mark.critical

HEAD = "Company,Website,Country,City,Challenge,Challenge link,Challenge date,Contact name,Title,LinkedIn,Email,Phone\n"
YES = lambda domain: True                                    # noqa: E731


def csv_bytes(*rows: str) -> bytes:
    return (HEAD + "\n".join(rows) + "\n").encode()


@pytest.fixture
def cfg_engine():
    return EngineConfig.load()


def upload(db, cfg, data: bytes, *, name="Upload test (FIXTURE)", usd=None, resolve=YES):
    return uploads.import_upload(db, cfg, filename="list.csv", data=data, campaign_name=name, company_usd=usd, actor="test",
                                 resolve=resolve, is_mock=True)


# ================================================================ reading the file
def test_rows_with_the_same_website_are_one_company_with_up_to_four_contacts():
    rows = [f"Alpha Fixture,https://alpha-fixture.example,AE,Dubai,Quotes take days,,,Person {n} Fixture,Manager {n},,,"
            for n in "ABCDE"]
    p = uploads.parse("list.csv", csv_bytes(*rows, "Beta Fixture,beta-fixture.example,ae,,,,,,,,,"))
    assert [c.domain for c in p.companies] == ["alpha-fixture.example", "beta-fixture.example"]
    alpha, beta = p.companies
    assert [c.name for c in alpha.contacts] == ["Person A Fixture", "Person B Fixture", "Person C Fixture", "Person D Fixture"]
    assert alpha.challenge == "Quotes take days" and beta.contacts == [] and beta.country == "AE"
    assert p.rejected == [(6, "Alpha Fixture: more than 4 contacts; Person E Fixture was left out")]


def test_missing_required_columns_import_nothing():
    with pytest.raises(uploads.UploadError, match="needs a Company column"):            # D-070: only Company is required
        uploads.parse("list.csv", b"Name of firm,City\nAlpha Fixture,Dubai\n")
    no_site = uploads.parse("list.csv", b"Company,City\nAlpha Fixture,Dubai\n")
    assert no_site.companies == [] and "no website" in no_site.rejected[0][1]
    with pytest.raises(uploads.UploadError, match=".xlsx or .csv"):
        uploads.parse("list.pdf", b"x")


def test_bad_values_are_reported_row_by_row_and_good_parts_kept():
    p = uploads.parse("list.csv", csv_bytes(
        "Alpha Fixture,alpha-fixture.example,United Arab Emirates,,,,,,Manager,,,",           # contact with no name
        "Alpha Fixture,alpha-fixture.example,AE,,,,,Lina Fixture,CFO,https://example.com/lina,not-an-address,+971 4 000",
        "Alpha Fixture,alpha-fixture.example,AE,,,,,Lina Fixture,CFO,,,",                     # listed twice
        "Gamma Fixture,,AE,,,,,,,,,",                                                         # no website
        "Delta Fixture,delta-fixture.example,Atlantis,,,,,,,,,",                              # unknown country: kept, left blank
        "Omega Fixture,omega-fixture.example,IN,,Slow invoicing,ftp://x,someday,Ravi Fixture,Partner,linkedin.com/in/ravi-fixture,ravi@omega-fixture.example,"))
    alpha, delta, omega = p.companies                                       # D-070: only the name is required
    assert alpha.country == "AE" and [c.name for c in alpha.contacts] == ["Lina Fixture"] and delta.country is None
    lina = alpha.contacts[0]
    assert (lina.linkedin, lina.email, lina.phone) == (None, None, "+971 4 000")
    ravi = omega.contacts[0]
    assert ravi.linkedin == "https://linkedin.com/in/ravi-fixture" and ravi.email == "ravi@omega-fixture.example"
    assert omega.challenge_url is None and omega.challenge_date is None
    reasons: dict[int, str] = {}
    for line, why in p.rejected:
        reasons[line] = reasons.get(line, "") + why + " | "
    assert "is not an address" in reasons[3]
    assert "a contact needs a name" in reasons[2] and "not a profile link" in reasons[3] and "listed twice" in reasons[4]
    assert "no website, so it cannot be researched" in reasons[5] and 6 not in reasons
    assert any("'Atlantis'" in w and "left blank" in w for w in p.warnings)
    assert any("not a web address" in w for w in p.warnings) and any("not understood" in w for w in p.warnings)


def test_an_xlsx_with_dates_and_numeric_phones_is_read():
    wb = Workbook()
    ws = wb.active
    ws.append(uploads.COLUMNS + ["Notes"])
    ws.append(["Alpha Fixture", "https://alpha-fixture.example", "AE", "Dubai", "Hiring three planners", "job posting",
               "https://news.example/a", None, dt.datetime(2026, 11, 2), None,
               "Lina Fixture", "Head of Planning", None, "lina@alpha-fixture.example", 971500000000, "x"])
    buf = io.BytesIO()
    wb.save(buf)
    p = uploads.parse("list.xlsx", buf.getvalue())
    co = p.companies[0]
    assert co.challenge_date == dt.date(2026, 11, 2) and co.contacts[0].phone == "971500000000"
    assert p.warnings == ["column 'Notes' is not one the app reads; ignored"]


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


def test_unresolvable_websites_are_rejected_and_known_companies_linked_not_copied(db, cfg_engine):
    first = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,AE,,,,,,,,,"))
    again = upload(db, cfg_engine, csv_bytes("Alpha Fixture,alpha-fixture.example,AE,,,,,,,,,",
                                             "Ghost Fixture,ghost-fixture.example,AE,,,,,,,,,"),
                   resolve=lambda d: d != "ghost-fixture.example")
    assert [c["company_id"] for c in again.report["duplicate"]] == [first.report["created"][0]["company_id"]]
    assert again.report["rejected"] == [(3, "Ghost Fixture: ghost-fixture.example does not exist (no DNS record)")]
    camp = db.one("SELECT budget_usd FROM engine_research_campaigns WHERE id=%s", (again.campaign_id,))
    assert camp["budget_usd"] == cfg_engine.budgets.upload_company_usd             # one company, the default budget


def test_a_file_with_nothing_importable_makes_no_campaign(db, cfg_engine):
    before = db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"]
    with pytest.raises(uploads.UploadError) as err:
        upload(db, cfg_engine, csv_bytes("Ghost Fixture,ghost-fixture.example,AE,,,,,,,,,"), resolve=lambda d: False)
    assert err.value.rejected == [(2, "Ghost Fixture: ghost-fixture.example does not exist (no DNS record)")]
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns")["n"] == before


# ================================================================ screening and research
def test_an_uploaded_company_is_researched_whatever_its_score_and_its_link_read(db):
    rt, _, llm = make_engine(db, answers=answer(6, 5), fetcher=FakeFetcher({
        "https://news.example/alpha": "Alpha Fixture in Dubai is hiring three planners to cope with quote volume (FIXTURE).",
        "https://alpha-fixture.example": "Alpha Fixture is a freight forwarder in Dubai. Request a quote online. (FIXTURE)"}))
    res = upload(db, rt.cfg, csv_bytes("Alpha Fixture,https://alpha-fixture.example,AE,Dubai,Quotes take days,"
                                       "https://news.example/alpha,,,,,,"))
    co = res.report["created"][0]["company_id"]
    tid = db.one("SELECT id FROM engine_research_tasks WHERE company_id=%s AND kind='screen'", (co,))["id"]
    run_one(db, rt.gateway, rt.handlers, owner="test", task_id=str(tid))
    a = db.one("SELECT * FROM engine_company_assessments WHERE company_id=%s", (co,))
    assert a["route"] == "research" and any("you uploaded this company" in n for n in a["notes"])
    assert a["score"] is None and not [c for c in llm.calls if c["worker"] == "engine_screening"]   # D-086: no screening call
    assert db.one("SELECT state FROM engine_companies WHERE id=%s", (co,))["state"] == "screened"
    assert db.one("SELECT 1 AS x FROM engine_research_tasks WHERE company_id=%s AND kind='research'", (co,))
    linked = db.one("SELECT * FROM engine_evidence WHERE company_id=%s AND source_type='linked_page'", (co,))
    assert linked["url"] == "https://news.example/alpha"


def test_a_linkedin_challenge_link_without_a_quote_is_not_fetched_and_stays_a_lead(db):
    fetcher = FakeFetcher()
    rt, _, _ = make_engine(db, answers=answer(7, 6), fetcher=fetcher)
    res = upload(db, rt.cfg, csv_bytes("Alpha Fixture,alpha-fixture.example,AE,Dubai,Quotes take days,"
                                       "https://www.linkedin.com/posts/someone-fixture,2026-11-02,,,,,"))
    co = res.report["created"][0]["company_id"]
    tid = db.one("SELECT id FROM engine_research_tasks WHERE company_id=%s AND kind='screen'", (co,))["id"]
    run_one(db, rt.gateway, rt.handlers, owner="test", task_id=str(tid))
    assert fetcher.calls and not any("linkedin" in u for u in fetcher.calls)
    a = db.one("SELECT notes FROM engine_company_assessments WHERE company_id=%s", (co,))
    assert any("your pain points: 1 without a quote" in n for n in a["notes"])
    points = uploads.pain_points(db, res.campaign_id, co)
    assert [(p["status"], p["evidence_id"]) for p in points] == [("no_quote", None)]
    line = uploads.note_line(points)
    assert line.startswith("Operator's pain points") and "a lead to check, not evidence" in line and "2026-11-02" in line


# ================================================================ the buyer step
def add_upload(db, cid, co, *contacts, challenge=None):
    """An upload for a company already in a campaign (the pipeline fixture's company)."""
    with db.tx() as c:
        uid = str(c.execute("INSERT INTO engine_uploads(campaign_id, filename, rows, report, created_by) "
                            "VALUES (%s,'list.csv',1,%s,'test') RETURNING id", (cid, J({}))).fetchone()["id"])
        c.execute("INSERT INTO engine_company_notes(campaign_id, company_id, upload_id, challenge, position, released_at) "
                  "VALUES (%s,%s,%s,%s,1,now())", (cid, co, uid, challenge))
        if challenge:
            c.execute("INSERT INTO engine_pain_points(campaign_id, company_id, upload_id, seq, text, status) "
                      "VALUES (%s,%s,%s,1,%s,'no_link')", (cid, co, uid, challenge))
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
    x = outreach(email=FakeVerifier(verify="UNKNOWN"), until="solution")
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
    x = outreach(email=FakeVerifier(), until="solution")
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
    x = outreach(email=FakeVerifier(), until="solution")
    add_upload(db, x.cid, x.co, KARIM)
    x.llm.responses["engine_buyers"] = upload_then_web(KARIM_UNLIKELY, buyers(nothing="no one named"))
    finish(db, x)
    oc = db.one("SELECT oc.*, ct.full_name FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                "WHERE oc.opportunity_id=%s AND oc.is_buyer", (x.oid,))
    assert oc["full_name"] == "Karim Fixture" and "the first one you listed" in oc["selection_reason"]


def test_a_name_the_model_invents_is_not_taken_from_an_upload(db, outreach):
    x = outreach(email=FakeVerifier(), until="solution")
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
    x = outreach(email=FakeVerifier(), linkedin=True, until="solution")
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
    x = outreach(email=FakeVerifier(), linkedin=True, until="solution")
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
    x = outreach(email=FakeVerifier(verify="UNKNOWN"), until="solution")
    add_upload(db, x.cid, x.co, LAYLA, challenge="Quotes take days")
    x.llm.responses["engine_buyers"] = buyers(person("Layla Noor", "Head of Operations", "Layla Noor", "Layla Noor, Head of Operations"))
    finish(db, x)
    s = board.statuses(db, x.cid, x.co)[0]
    steps = {st.name: (st.status, st.detail) for st in s.steps}
    assert steps["Added"] == ("done", "from your upload") and steps["Researched"][0] == "done"
    assert steps["Contact chosen"] == ("done", "Layla Noor, Head of Operations (from your upload)")
    assert steps["Channel decided"][1].startswith("Email") and steps["Drafts written"] == ("done", "email written")
    assert s.current.name == "Sent" and s.current.status == "waiting"
    assert s.cost_usd >= 0 and s.note["challenge"] == "Quotes take days" and [c["full_name"] for c in s.contacts] == ["Layla Noor"]


def test_a_company_that_reached_its_budget_is_flagged(db, outreach):
    x = outreach(email=FakeVerifier(), until="solution")
    s = board.statuses(db, x.cid, x.co)[0]
    assert not s.at_budget and not s.flags
    db.run("INSERT INTO budget_ledger(scope, kind, amount, engine_campaign_id, engine_company_id, stage, entry) "
           "VALUES ('engine', 'cost_usd', %s, %s, %s, 'research', 'actual')", (s.budget_usd, x.cid, x.co))
    s = board.statuses(db, x.cid, x.co)[0]
    assert s.at_budget and s.flags == [f"Budget reached (${s.budget_usd:.2f} of ${s.budget_usd:.2f})"]


def test_the_pages_show_the_upload_board_and_company(db, policy):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.app.state.resolve = YES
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
    assert 'class="list-tabs"' in home.text and ">Board (FIXTURE)</a>" in home.text              # D-077: a quiet tab
    assert "Export approved drafts as CSV" in home.text and "Export approved drafts (CSV)" not in home.text
    cid = r.headers["location"].split("campaign=")[1].split("&")[0]
    co = db.one("SELECT id FROM engine_companies WHERE canonical_domain='alpha-fixture.example'")["id"]
    page = client.get(f"/engine/companies/{co}?campaign={cid}")
    assert page.status_code == 200 and "Pipeline" in page.text and "Your pain points" in page.text and "Lina Fixture" in page.text
    assert "Researched" in page.text and "In progress" in page.text and ">Screened<" not in page.text      # D-086
    bad = client.post("/engine/upload", data={"csrf": client.csrf, "company_usd": "0.45"},
                      files={"file": ("list.csv", b"Company,City\nAlpha,Dubai\n", "text/csv")})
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
    assert later.company["name"] == "Co11 Fixture" and later.current.name == "Researched"
    assert "number 11 in your list" in later.current.detail and later.current.status == "todo"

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
    assert "Batch 1 of 2" in page.text and "Start the next 2 once these all have drafts ready" in page.text
    assert client.post(f"/engine/campaigns/{cid}/next-batch", data={"csrf": client.csrf}).status_code == 409
    settle(db, cid, [f"Co{i:02d} Fixture" for i in range(1, 11)])
    assert len(screened(db, cid)) == 10                                            # nothing starts by itself
    page = client.get(f"/engine?campaign={cid}")
    assert 'action="/engine/campaigns/' in page.text and ">Start the next 2</button>" in page.text
    r = client.post(f"/engine/campaigns/{cid}/next-batch", data={"csrf": client.csrf}, follow_redirects=False)
    assert r.status_code == 303 and len(screened(db, cid)) == 12
    assert db.one("SELECT actor FROM audit_log WHERE action='engine:batch_released' ORDER BY id DESC LIMIT 1")["actor"] != "engine:batches"


# ================================================================ deleting a list (D-073)
def test_deleting_a_list_removes_its_companies_keeps_spending_and_lets_them_be_added_again(db, policy, cfg_engine):
    client = TestClient(create_app(make_rt(db, make_settings(), policy)))
    client.csrf = client.get("/engine/upload").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    shared = upload(db, cfg_engine, many(1), name="Other list (FIXTURE)")                 # Co01 is also in another list
    res = upload(db, cfg_engine, many(3))
    cid, co02 = res.campaign_id, db.one("SELECT id FROM engine_companies WHERE name='Co02 Fixture'")["id"]
    db.run("INSERT INTO budget_ledger(scope, kind, amount, engine_campaign_id, engine_company_id, stage, entry) "
           "VALUES ('engine', 'cost_usd', 0.07, %s, %s, 'research', 'actual')", (cid, co02))
    spent = db.one("SELECT sum(amount) AS s FROM budget_ledger")["s"]
    assert 'aria-label="Delete this list"' in client.get(f"/engine?campaign={cid}").text

    r = client.post(f"/engine/campaigns/{cid}/delete", data={"csrf": client.csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/engine"
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns WHERE id=%s", (cid,))["n"] == 0
    left = [x["name"] for x in db.all("SELECT name FROM engine_companies WHERE name LIKE 'Co0%%' ORDER BY name")]
    assert left == ["Co01 Fixture"]                                                         # kept for the other list
    assert screened(db, shared.campaign_id) == ["Co01 Fixture"]
    assert db.one("SELECT sum(amount) AS s FROM budget_ledger")["s"] == spent               # spending is kept
    assert db.one("SELECT details FROM audit_log WHERE action='engine:list_deleted' ORDER BY id DESC LIMIT 1")["details"][
        "companies_removed"] == 2

    again = upload(db, cfg_engine, many(3))                                                 # the same sheet, from scratch
    assert [c["name"] for c in again.report["created"]] == ["Co02 Fixture", "Co03 Fixture"]
    assert screened(db, again.campaign_id) == ["Co02 Fixture", "Co03 Fixture"]   # Co01 is screened once, in its other list


def test_a_list_where_someone_was_contacted_cannot_be_deleted(db, outreach):
    x = outreach(email=FakeVerifier(), until="solution")
    db.run("UPDATE engine_research_campaigns SET config = config || '{\"upload\": true}'::jsonb WHERE id=%s", (x.cid,))
    opp = db.one("SELECT id FROM engine_opportunities WHERE campaign_id=%s LIMIT 1", (x.cid,))["id"]
    contact = db.one("INSERT INTO engine_contacts(company_id, full_name, name_key, role, anchor, evidence, verified_on) "
                     "VALUES (%s, 'Lina Fixture', 'lina fixture', 'CFO', 'operator_upload', '{}', current_date) RETURNING id",
                     (x.co,))["id"]
    db.run("INSERT INTO engine_linkedin_outreach(opportunity_id, contact_id, state) VALUES (%s, %s, 'invited')", (opp, contact))
    with pytest.raises(uploads.UploadError, match="already contacted"):
        uploads.delete_list(db, x.cid, "test")
    assert db.one("SELECT count(*) AS n FROM engine_research_campaigns WHERE id=%s", (x.cid,))["n"] == 1


def test_only_an_uploaded_list_can_be_deleted(db, outreach):
    x = outreach(email=FakeVerifier(), until="solution")
    with pytest.raises(uploads.UploadError, match="only an uploaded"):
        uploads.delete_list(db, x.cid, "test")
