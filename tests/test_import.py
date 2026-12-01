"""Uploading companies and contacts (.xlsx / .csv) and researching them one by one."""
from __future__ import annotations

import io
import re

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from dentrebair.api.app import create_app
from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.orchestrator.state import S
from dentrebair.persistence.importer import TEMPLATE_COLUMNS, import_file, read_table, template_bytes
from tests.helpers import make_rt
from tests.test_pipeline import SITE, SOURCES, gateway, identity_ok, setup

CSV = ("﻿Company;Domain;Country;Full Name;Job Title;Work Email;LinkedIn URL\n"
       "Acme Foods;acmefoods.in;IN;Asha Rao;Head of Operations;Asha@AcmeFoods.in;https://www.linkedin.com/in/asha-rao-ops\n"
       "Acme Foods;acmefoods.in;IN;Vikram Shetty;Founder & CEO;not-an-email;\n"
       "Beta Snacks;betasnacks.in;IN;;;;https://www.linkedin.com/company/beta-snacks\n").encode()


def xlsx(rows: list[list]) -> bytes:
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_read_table_maps_csv_and_xlsx_columns():
    rows = read_table(CSV, "list.csv")
    assert rows[0] == {"company": "Acme Foods", "website": "acmefoods.in", "country": "IN", "contact_name": "Asha Rao",
                       "role": "Head of Operations", "email": "Asha@AcmeFoods.in", "linkedin": "https://www.linkedin.com/in/asha-rao-ops",
                       "sources": [], "_secondary": False}
    x = read_table(xlsx([["Company Name", "Website", "Contact", "Designation", "Email"], ["Gamma Ltd", "gamma.example", "Ravi K", "GM", "r@gamma.example"]]),
                   "list.xlsx")
    assert x == [{"company": "Gamma Ltd", "website": "gamma.example", "contact_name": "Ravi K", "role": "GM", "email": "r@gamma.example",
                  "sources": [], "_secondary": False}]
    with pytest.raises(ValueError):
        read_table(b"Website,Email\nx.com,a@x.com\n", "bad.csv")


def test_import_groups_contacts_and_keeps_emails_unverified(db, settings, policy):
    rt = make_rt(db, settings, policy)
    cid = rt.repo.create_campaign("imp", {"industry": "food"}, "DRY_RUN", 0)
    stats = import_file(rt, cid, CSV, "list.csv")
    assert (stats["companies_added"], stats["contacts_added"], stats["emails_unverified"], stats["invalid_emails"]) == (2, 2, 1, 1)
    acme = rt.db.one("SELECT * FROM companies WHERE domain='acmefoods.in'")
    beta = rt.db.one("SELECT * FROM companies WHERE domain='betasnacks.in'")
    assert beta["linkedin_url"] == "https://www.linkedin.com/company/beta-snacks"        # company page detected in the person column
    people = {r["full_name"]: r for r in rt.db.all("SELECT * FROM contacts WHERE company_id=%s", (acme["id"],))}
    assert people["Asha Rao"]["origin"] == "operator_import" and people["Asha Rao"]["linkedin_handle"] == "asha-rao-ops"
    assert people["Vikram Shetty"]["seniority"] == "FOUNDER_CEO" and people["Asha Rao"]["seniority"] == "FUNCTIONAL_DECISION_MAKER"
    email = rt.db.one("SELECT * FROM contact_emails")
    assert (email["email"], email["verification_status"], email["provider"]) == ("asha@acmefoods.in", "NOT_VERIFIED", "operator")
    again = import_file(rt, cid, CSV, "list.csv")
    assert again["companies_added"] == 0 and again["contacts_added"] == 0 and again["already_in_campaign"] == 2


def test_template_round_trips():
    wb = load_workbook(io.BytesIO(template_bytes()))
    assert [c.value for c in wb.active[1]] == TEMPLATE_COLUMNS
    rows = read_table(template_bytes(), "t.xlsx")
    assert rows[0]["contact_name"] == "Asha Rao" and rows[0]["linkedin"].startswith("https://www.linkedin.com/in/")


def test_uploaded_contacts_are_used_instead_of_searching(db, settings, policy):
    llm = gateway(discovery_identity_verifier=identity_ok)
    rt, cid, pid = setup(db, settings, policy, llm)
    rt.db.run("UPDATE prospects SET state='NEW' WHERE id=%s", (pid,))
    import_file(rt, cid, b"Company,Website,Contact name,Title,LinkedIn\nAcme Foods,acmefoods.in,Meera Nair,Purchase Manager,"
                         b"https://www.linkedin.com/in/meera-nair\n", "c.csv")
    Orchestrator(rt).run_campaign(cid, discover_companies=False)
    assert rt.repo.get_prospect(pid)["state"] == S.AWAITING_APPROVAL.value
    assert not any(c["worker"] == "contact_identifier" for c in llm.calls)              # no people search
    assert rt.db.one("SELECT recipient FROM messages")["recipient"] == "meera.nair@acmefoods.in"


def test_upload_in_ui_starts_research_one_by_one(db, settings, policy):
    llm = gateway(discovery_identity_verifier=identity_ok)
    rt = make_rt(db, settings, policy, llm=llm, sources=SOURCES)
    from dentrebair.execution.mailboxes import authorise_mailbox, sync_mailboxes
    sync_mailboxes(rt)
    for mb in db.all("SELECT id FROM mailboxes"):
        authorise_mailbox(db, str(mb["id"]), "operator")
    app = create_app(rt)
    client = TestClient(app)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/campaigns/new").text).group(1)
    upload = f"Company,Website,Country,Contact name,Title\nAcme Foods,{SITE},IN,Asha Rao,Head of Operations\n".encode()
    r = client.post("/campaigns", data={"csrf": csrf, "name": "Uploaded list", "industry": "packaged food", "start_now": "true"},
                    files={"file": ("companies.csv", upload, "text/csv")}, follow_redirects=False)
    assert r.status_code == 303
    cid = r.headers["location"].rsplit("/", 1)[1]
    camp = rt.repo.get_campaign(cid)
    assert camp["status"] == "RUNNING" and camp["params"]["discover_new_companies"] is False
    app.state.runner._threads[cid].join(timeout=60)
    status = app.state.runner.status(cid)
    assert not status["running"] and status["error"] is None and status["summary"]["processed"] == 1, status
    p = rt.repo.list_prospects(cid)[0]
    assert p["state"] == S.AWAITING_APPROVAL.value, p["status_reason"]
    assert not any(c["worker"] == "discovery_query_planner" for c in llm.calls)        # only the uploaded companies
    page = client.get(f"/campaigns/{cid}").text
    assert "Last upload: 1 new company" in page
    assert client.get("/import-template.xlsx").headers["content-type"].startswith("application/vnd.openxml")


def test_upload_rejects_other_file_types(db, settings, policy):
    rt = make_rt(db, settings, policy)
    client = TestClient(create_app(rt))
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/campaigns/new").text).group(1)
    r = client.post("/campaigns", data={"csrf": csrf, "name": "x", "industry": "y"}, files={"file": ("list.pdf", b"%PDF", "application/pdf")})
    assert r.status_code == 400


GLOBAL_COLUMNS = ["Rank", "Company", "Country", "Product / Segment", "Size / Traction Signal", "Evidence Class", "What Public Sources Actually Say",
                  "Possible Operational Bottleneck (Hypothesis)", "Recommended Initial Automation", "Outcome KPI", "Primary Decision Maker", "Role",
                  "Person LinkedIn", "Company LinkedIn", "Official Website", "Public Source 1", "Public Source 2", "Opportunity Fit",
                  "Qualification / Caveat", "Outreach Status"]


def holiday_workbook() -> bytes:
    """Same layout as the operator's Holiday_Gifting_AI_Automation_Prospects_2026.xlsx (fictional rows)."""
    wb = Workbook()
    start = wb.active
    start.title = "START HERE"
    start.append(["Global Holiday Gifting - AI Automation Prospects"])
    start.append(["Read me first"])
    g = wb.create_sheet("Global Prospects")
    g.append(["Holiday gifting prospects 2026"])                       # title row above the header
    g.append(GLOBAL_COLUMNS)
    rows = [
        [2, "Hamper House", "United Kingdom", "Corporate gift hampers", "Seasonal peak", "Reported", "Reviews mention late Christmas delivery",
         "Manual order entry during peak", "Order intake automation", "Orders on time", "Jane Doe", "Operations Director",
         "Profile", "https://www.linkedin.com/company/hamper-house", "hamperhouse.example", "https://reviews.example/hamper-house",
         "https://news.example/hamper-house-peak", "High", "Verify volumes", "Not contacted"],
        [1, "Gift Crate Co", "United States", "Custom gift boxes", "Growing", "Hypothesis", "Hiring seasonal packers",
         "Packing and dispatch coordination", "Dispatch scheduling", "On-time dispatch", "Sam Lee", "Founder & CEO",
         "https://www.linkedin.com/in/sam-lee-giftcrate", "", "https://giftcrate.example", "https://jobs.example/giftcrate-packers", "",
         "Medium", "", ""],
        [3, "TMH Equipment", "Ireland", "Equipment", "", "", "", "", "", "", "Theresa Gorman", "Director", "", "", "tmh.example", "", "",
         "", "", "Email sent 30 Nov"],
    ]
    for r in rows:
        g.append(r)
    g["M3"].hyperlink = "https://www.linkedin.com/in/jane-doe-hamper"     # 'Profile' text with a hyperlink
    plays = wb.create_sheet("Automation Plays")
    plays.append(["Automation Play", "Trigger / Pain", "3-10 Day Pilot Scope", "Human Control", "KPI", "Best-fit Company Type"])
    sec = wb.create_sheet("Second Contacts")
    sec.append(["Company", "Secondary Contact", "Role", "LinkedIn URL", "Why Contact", "Supporting Source"])
    sec.append(["Hamper House", "Raj Patel", "Head of Fulfilment", "https://www.linkedin.com/in/raj-patel-hh", "Owns dispatch",
                "https://news.example/hamper-house-peak"])
    sec.append(["Unknown Ltd", "Nobody", "CEO", "", "", ""])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_operator_holiday_workbook_layout(db, settings, policy):
    rt = make_rt(db, settings, policy)
    cid = rt.repo.create_campaign("holiday", {"industry": "gifting"}, "DRY_RUN", 0)
    stats = import_file(rt, cid, holiday_workbook(), "Holiday_Gifting_AI_Automation_Prospects_2026.xlsx")
    assert (stats["companies_added"], stats["already_contacted"], stats["contacts_added"], stats["unmatched_contacts"]) == (2, 1, 4, 1)
    hh = rt.db.one("SELECT * FROM companies WHERE name='Hamper House'")
    assert (hh["country"], hh["domain"], hh["industry"]) == ("GB", "hamperhouse.example", "Corporate gift hampers")
    people = {r["full_name"]: r for r in rt.db.all("SELECT * FROM contacts WHERE company_id=%s", (hh["id"],))}
    assert people["Jane Doe"]["linkedin_url"] == "https://www.linkedin.com/in/jane-doe-hamper"          # taken from the hyperlink
    assert people["Raj Patel"]["relevance"] == "Owns dispatch"                                          # from Second Contacts
    p = {r["company_name"]: r for r in rt.repo.list_prospects(cid)}
    assert p["TMH Equipment"]["state"] == "DUPLICATE" and "already contacted" in p["TMH Equipment"]["status_reason"]
    assert float(p["Gift Crate Co"]["priority"]) > float(p["Hamper House"]["priority"])                # Rank 1 first
    leads = p["Hamper House"]["growth_signals"]
    assert {x["source_url"] for x in leads} == {"https://reviews.example/hamper-house", "https://news.example/hamper-house-peak"}
    assert "hypothesis: Manual order entry during peak" in leads[0]["summary"]
    assert rt.repo.claim_prospects(cid, ["NEW"], "t", 1) == [str(p["Gift Crate Co"]["id"])]           # researched in rank order
