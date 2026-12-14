"""Phase 5 acceptance tests: sales assessment, readiness, ranking, buyer discovery, drafts, review and export
(AT-38 to AT-44, AT-62; D-052).

Companies, pages, people and addresses are synthetic fixtures labelled "(FIXTURE)". Models are scripted, the email
verifier is a fake and nothing external is called. Nothing here sends.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dentrebair.config import ROOT
from dentrebair.engine import drafts as dr
from dentrebair.engine import sales
from dentrebair.engine.buyers import BuyerDeps, Person, PersonOut, check_person, choose_buyer
from dentrebair.engine.buyers import make_handlers as buyer_handlers
from dentrebair.engine.config import CostRange
from dentrebair.engine.drafts import CheckContext, check_text, queue_draft
from dentrebair.engine.enums import DraftStatus, Readiness
from dentrebair.execution.suppression import suppress
from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentResult
from tests.test_engine_playbooks import ELIGIBLE, QUOTE, opportunity, research_with, work  # noqa: F401
from tests.test_engine_research import TODAY, FakeFetcher, make  # noqa: F401
from tests.test_engine_research import run as run_research
from tests.test_engine_verification import e_label, solution, verifier

pytestmark = pytest.mark.critical

SITE = "https://synthetic-freight-1.example"
DOMAIN = "synthetic-freight-1.example"
TEAM_URL = f"{SITE}/team"
TEAM = ("Our team (FIXTURE). Omar Khalil, Founder and CEO, started Synthetic Freight. Sara Haddad, Operations Manager, "
        f"runs quoting and customer service; write to sara.haddad@{DOMAIN} for quotes. Ali Noor, Accountant, handles invoices.")
SARA_QUOTE = "Sara Haddad, Operations Manager, runs quoting and customer service"
OMAR_QUOTE = "Omar Khalil, Founder and CEO, started Synthetic Freight"
BODY_L1 = ("Hello, your site says your team prepares each quote manually. Would capturing quote requests in one form and "
           "pricing them from a rate table help you reply the same day? Glad to sketch how it could work for you.")
SUBJECT = "Quote requests at Synthetic Freight"
REAL_PROOF = [{"kind": "case_study", "key": "stenstrom-consulting-knowledge-base", "description": "x", "relevance": "manual work"}]
PROPOSED = [{"kind": "sample_workflow", "key": None, "description": "a sample quote workflow", "relevance": "quotes"}]


# ---------------------------------------------------------------- scripted model answers
def person(name, role, needle, quote, *, email=None, fit="owner_of_outcome"):
    return dict(name=name, role=role, needle=needle, quote=quote, email=email, fit=fit)


SARA = person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE, email=f"sara.haddad@{DOMAIN}")
OMAR = person("Omar Khalil", "Founder and CEO", "Omar Khalil", OMAR_QUOTE)


def buyers(*people, echo=None, nothing=None):
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        return {"opportunity_id": echo or oid, "nothing_found": nothing,
                "people": [{"name": p["name"], "role": p["role"], "source": e_label(user, p["needle"]), "quote": p["quote"],
                            "email": p["email"], "fit": p["fit"], "relevance": "synthetic"} for p in people]}
    return fn


def drafter(*, body=BODY_L1, subject=SUBJECT, claims=("K1",), proof=False, echo=None):
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        return {"opportunity_id": echo or oid, "subject": subject, "body": body, "claims": list(claims), "proof": proof,
                "arguments": {"desire": "same-day quotes", "urgency": "none evidenced", "trust": "none"}}
    return fn


class FakeVerifier:
    """Stands in for Reacher. `verify` answers for a published address; `find` for a pattern lookup."""
    name = "fake_reacher"

    def __init__(self, verify="VALID", found=None, find_status="ACCEPT_ALL"):
        self.verify_status, self.found, self.find_status = verify, found, find_status
        self.calls: list[tuple] = []

    def _r(self, email, status):
        return EnrichmentResult(email=email, status=EmailStatus(status), provider=self.name, is_mock=True,
                                failure_reason=None if status == "VALID" else f"{status.lower()} (FIXTURE)",
                                checked_at=dt.datetime.now(dt.timezone.utc))

    def verify(self, email):
        self.calls.append(("verify", email))
        return self._r(email, self.verify_status)

    def find(self, req):
        self.calls.append(("find", req.full_name, req.company_domain))
        return self._r(self.found, "VALID") if self.found else self._r(None, self.find_status)


# ---------------------------------------------------------------- pipeline fixture
@pytest.fixture
def outreach(db, make):
    """Research -> verify -> solution -> buyer -> draft, every model scripted. Returns the runtime and ids."""
    def _go(*, sol=None, verify=None, people=None, draft=None, pages=None, email=None, scores=ELIGIBLE, until=None,
            implementation_cost=None, reachhunt=False, linkedin=False):
        fetcher = FakeFetcher({TEAM_URL: TEAM} if pages is None else pages)
        rt, cid, co, llm = make(research=research_with((scores, [])), fetcher=fetcher)
        llm.responses.update({"engine_verification": verify or verifier(), "engine_solution": sol or solution(),
                              "engine_buyers": people or buyers(OMAR, SARA), "engine_draft": draft or drafter()})
        if implementation_cost:
            rt.cfg.solutions.implementation_cost_usd = implementation_cost
        if email is not None or reachhunt or linkedin:
            rt.handlers.update(buyer_handlers(BuyerDeps(
                llm=llm, budget=rt.budget, cfg=rt.cfg, search=[], fetcher=fetcher, email=email, today=lambda: TODAY,
                reachhunt=reachhunt, linkedin=linkedin, on_found=lambda c, k, o: queue_draft(db, c, k, o))))
        run_research(db, rt, cid, co)
        tasks = {}
        while (t := work(db, rt)) is not None:
            tasks[t["kind"]] = t
            if t["kind"] == until:
                break
        oid = str(opportunity(db, co, "Opportunity 1")["id"])
        return SimpleNamespace(rt=rt, cid=cid, co=co, llm=llm, oid=oid, tasks=tasks, fetcher=fetcher)
    return _go


def opp_row(db, oid):
    return db.one("SELECT * FROM engine_opportunities WHERE id=%s", (oid,))


def draft_of(db, oid):
    return db.one("SELECT * FROM engine_drafts WHERE opportunity_id=%s", (oid,))


def people_of(db, oid):
    return db.all("SELECT ct.*, oc.fit, oc.is_buyer FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                  "WHERE oc.opportunity_id=%s ORDER BY ct.full_name", (oid,))


def emails_of(db, oid):
    return db.all("SELECT em.* FROM engine_contact_emails em JOIN engine_opportunity_contacts oc ON oc.contact_id=em.contact_id "
                  "WHERE oc.opportunity_id=%s AND oc.is_buyer ORDER BY em.created_at", (oid,))


def done(x, *kinds):
    for k in kinds:
        assert x.tasks[k]["status"] == "completed", (k, x.tasks[k]["status"], x.tasks[k]["last_error"])


# ================================================================ schema
def test_sql_check_lists_match_enums(db):
    from tests.test_engine_screening import check_values
    for name in ("engine_opportunities_readiness_check", "engine_drafts_readiness_check"):
        d = db.one("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname=%s", (name,))["d"]
        assert set(re.findall(r"'(L\d)'", d)) == {r.value for r in Readiness}
    assert check_values(db, "engine_drafts_status_check") == {s.value for s in DraftStatus}
    assert check_values(db, "engine_contacts_anchor_check") == {"company_site", "company_email", "employer_on_profile",
                                                              "operator_upload"}       # D-068
    sql = (ROOT / "migrations" / "017_engine_outreach.sql").read_text()
    assert "LIVE" not in sql.upper().replace("DELIVER", "")             # the migration adds no sending switch


# ================================================================ the whole stage
def test_buyer_and_draft_follow_the_solution_and_wait_for_review(db, outreach):
    x = outreach()
    done(x, "verify", "solution", "buyer", "draft")
    assert x.fetcher.calls[:2] == [f"{SITE}/team", f"{SITE}/our-team"]
    page = db.one("SELECT * FROM engine_evidence WHERE company_id=%s AND source_type='company_page'", (x.co,))
    assert page["url"] == TEAM_URL and page["is_mock"] is True
    ppl = people_of(db, x.oid)
    assert [(p["full_name"], p["anchor"], p["is_buyer"]) for p in ppl] == [("Omar Khalil", "company_site", False),
                                                                           ("Sara Haddad", "company_site", True)]
    o = opp_row(db, x.oid)
    assert o["state"] == "ready_for_review" and o["readiness"] == "L1"     # no trust item: L2 not reached
    assert o["contact_pending"] is True                                    # published address, no verifier: not verified
    d = draft_of(db, x.oid)
    assert (d["status"], d["version"], d["recipient"], d["readiness"]) == ("ready", 1, None, "L1")
    assert [c["label"] for c in d["claims"]] == ["K1"] and d["claims"][0]["sources"][0]["url"] == SITE
    assert d["content_hash"] == dr.content_hash(None, d["subject"], d["body"])
    assert any("L2: a trust-building mechanism" in n for n in o["readiness_notes"])
    assert [c["worker"] for c in x.llm.calls][-2:] == ["engine_buyers", "engine_draft"]


def test_tasks_are_idempotent(db, outreach):
    x = outreach()
    for kind in ("buyer", "draft"):
        db.run("UPDATE engine_research_tasks SET status='queued', lease_owner=NULL, lease_expires_at=NULL WHERE id=%s",
               (x.tasks[kind]["id"],))
        t = work(db, x.rt)
        assert t["status"] == "completed" and "skipped" in t["result"], t["result"]
    assert db.one("SELECT count(*) AS n FROM engine_drafts")["n"] == 1
    assert db.one("SELECT count(*) AS n FROM engine_contacts")["n"] == 2


def test_founder_is_not_chosen_when_someone_else_owns_the_outcome():
    def p(role, fit="owner_of_outcome"):
        return Person(role, role, "company_site", [], None, None, fit, "")
    assert choose_buyer([p("Founder and CEO"), p("Operations Manager")]).role == "Operations Manager"
    assert choose_buyer([p("Co-founder"), p("Sales Lead", "adjacent")]).role == "Co-founder"      # owner beats adjacent
    assert choose_buyer([p("Chief Executive")]).role == "Chief Executive"                         # only when nobody else
    assert choose_buyer([p("Driver", "unlikely")]) is None


# ================================================================ readiness (AT-38, AT-39)
def ready_inputs(*, verdict="supported", trust=(), roi="blocked: unknown implementation_cost", urgency=None, evidence=8,
                 identity="confirmed", buyer_fit="owner_of_outcome", recommended="conventional_automation", sufficient=True):
    usable = {"K1": sales.UsableClaim("c1", "K1", "synthetic", [])}
    dims = {"evidence_quality": {"score": evidence, "claims": ["c1"]}, "commercial_value": {"score": 7, "claims": ["c1"]}}
    if urgency:
        dims["urgency"] = {"score": urgency, "claims": ["c1"], "rationale": "a dated customs change (FIXTURE)"}
    opp = {"state": "candidate", "category": "capacity_expansion", "dimensions": dims, "value_hypothesis": "faster quotes"}
    ver = {"id": "v1", "verdict": verdict, "feasibility": {"status": "feasible"}, "urgency": {"status": "unknown"}}
    sol = {"recommended": recommended, "options": [{"kind": recommended, "sufficient": sufficient}], "outcome": "same-day quotes",
           "economics": {"roi": roi, "basis": "assumption-based"},
           "trust": [dict(t, status="exists" if t["key"] else "proposed") for t in trust]}
    assessment = sales.assess(opp, ver, sol, usable)
    from dentrebair.engine.config import EngineConfig
    return dict(company={"identity_status": identity}, opp=opp, verification=ver, solution=sol, usable=usable, sales=assessment,
                buyer={"fit": buyer_fit} if buyer_fit else None, cfg=EngineConfig.load())


def test_at38_no_urgency_still_allows_l1_and_l2():
    r = sales.readiness(**ready_inputs(trust=PROPOSED))
    assert r.level == Readiness.L2
    assert ready_inputs()["sales"]["urgency"]["status"] == "unknown"
    assert sales.readiness(**ready_inputs(verdict="validation_first", trust=PROPOSED)).level == Readiness.L1


def test_at39_l3_needs_timing_proof_economics_and_a_decision_maker():
    full = dict(trust=REAL_PROOF, roi="computed", urgency=8)
    assert sales.readiness(**ready_inputs(**full)).level == Readiness.L3
    for change, gate in [({"urgency": None}, "genuine timing"), ({"trust": PROPOSED}, "real proof artifact"),
                         ({"roi": "blocked: unknown"}, "defensible economics"), ({"buyer_fit": "adjacent"}, "decision-maker"),
                         ({"buyer_fit": None}, "decision-maker"), ({"evidence": 7}, "strong evidence")]:
        r = sales.readiness(**ready_inputs(**{**full, **change}))
        assert r.level == Readiness.L2, change
        assert any(gate in m for m in r.missing), (change, r.missing)


def test_l1_gates_leave_no_level_and_say_why():
    assert sales.readiness(**ready_inputs(identity="unconfirmed")).level is None
    assert sales.readiness(**ready_inputs(verdict="insufficient_evidence")).level is None
    assert sales.readiness(**ready_inputs(recommended="no_change")).level is None
    r = sales.readiness(**ready_inputs(identity="unconfirmed"))
    assert r.missing == ["L1: verified company identity"]


def test_weak_urgency_from_the_verifier_is_absent_not_evidenced():
    i = ready_inputs(urgency=8)
    i["verification"]["urgency"] = {"status": "weak", "note": "one old review"}
    assert sales.assess(i["opp"], i["verification"], i["solution"], i["usable"])["urgency"]["status"] == "absent"
    i = ready_inputs(urgency=8)
    i["usable"] = {}                                                   # the urgency claim is not usable in outreach
    assert sales.assess(i["opp"], i["verification"], i["solution"], i["usable"])["urgency"]["status"] == "unknown"


def test_l2_draft_with_proposed_trust_in_the_pipeline(db, outreach):
    body = ("Hello Sara, your site says your team prepares each quote manually. A form that prices requests from your rate "
            "table could cut that work. We could build a sample quote workflow from three of your own requests.")
    x = outreach(sol=solution(trust=PROPOSED), draft=drafter(body=body))
    done(x, "draft")
    o = opp_row(db, x.oid)
    assert (o["readiness"], o["urgency"]["status"], o["trust"]["status"]) == ("L2", "unknown", "proposed_only")
    assert any("L3: genuine timing" in n for n in o["readiness_notes"])
    assert draft_of(db, x.oid)["readiness"] == "L2"


def test_no_draft_without_a_usable_claim(db, outreach):
    x = outreach(verify=verifier(checks={"K1": "unsupported"}))
    assert "buyer" not in x.tasks and draft_of(db, x.oid) is None                   # insufficient: monitor, no solution


# ================================================================ buyer discovery (AT-40, AT-41, AT-42, AT-62)
def out(name, role, quote, *, email=None, src="E1"):
    return PersonOut(name=name, role=role, source=src, quote=quote, email=email, fit="owner_of_outcome", relevance="x")


CO = {"canonical_domain": DOMAIN, "name": "Synthetic Freight 1 LLC"}


def row(url, text):
    return {"id": "e1", "url": url, "excerpt": text}


def test_at42_fabricated_people_and_addresses_are_rejected():
    notes: list[str] = []
    page = row(TEAM_URL, TEAM)
    assert check_person(out("Layla Hassan", "Operations Manager", "Layla Hassan, Operations Manager, runs quoting"), page, CO, notes) is None
    assert check_person(out("Sara Haddad", "Head of Sales", SARA_QUOTE), page, CO, notes) is None          # role not in source
    assert check_person(out("Sara Haddad", "Operations Manager", "Operations Manager, runs quoting"), page, CO, notes) is None
    p = check_person(out("Sara Haddad", "Operations Manager", SARA_QUOTE, email=f"sara@{DOMAIN}"), page, CO, notes)
    assert p is not None and p.email is None                                                               # not written there
    p = check_person(out("Sara Haddad", "Operations Manager", SARA_QUOTE, email=f"sara.haddad@{DOMAIN}"), page, CO, notes)
    assert p.email == f"sara.haddad@{DOMAIN}" and p.anchor == "company_site"
    assert check_person(out("Sara Haddad", "Operations Manager", SARA_QUOTE), None, CO, notes) is None    # unknown source
    assert len(notes) == 5


def test_at62_a_name_match_alone_is_not_a_buyer():
    notes: list[str] = []
    other = "Sara Haddad, Operations Manager at Another Shipping Co, Dubai. (FIXTURE)"
    assert check_person(out("Sara Haddad", "Operations Manager", "Sara Haddad, Operations Manager at Another Shipping Co"),
                        row("https://news.example/people", other), CO, notes) is None
    assert "only the name links them" in notes[-1]
    prof = "Sara Haddad - Operations Manager - Synthetic Freight 1 LLC | LinkedIn (FIXTURE)"
    p = check_person(out("Sara Haddad", "Operations Manager", "Sara Haddad - Operations Manager"),
                     row("https://ae.linkedin.com/in/sara-haddad-fixture", prof), CO, notes)
    assert p.anchor == "employer_on_profile" and p.profile_url == "https://ae.linkedin.com/in/sara-haddad-fixture"
    mail = f"Contact Sara Haddad, Operations Manager: sara.haddad@{DOMAIN} (FIXTURE)"
    p = check_person(out("Sara Haddad", "Operations Manager", "Contact Sara Haddad, Operations Manager", email=f"sara.haddad@{DOMAIN}"),
                     row("https://directory.example/x", mail), CO, notes)
    assert p.anchor == "company_email"


def test_at42_fabricated_person_in_the_pipeline_is_not_stored(db, outreach):
    fake = person("Layla Hassan", "Operations Manager", "Sara Haddad", "Layla Hassan, Operations Manager, runs quoting")
    x = outreach(people=buyers(fake))
    done(x, "buyer", "draft")
    assert people_of(db, x.oid) == []
    assert opp_row(db, x.oid)["contact_pending"] is True
    d = draft_of(db, x.oid)
    assert d["contact_id"] is None and d["recipient"] is None                        # AT-40: the draft is kept
    with pytest.raises(dr.DraftError, match="no buyer"):
        dr.set_recipient(db, x.rt.cfg, str(d["id"]), email=f"ops@{DOMAIN}", actor="operator")


def test_at41_catch_all_address_is_never_verified_and_the_draft_waits(db, outreach):
    v = FakeVerifier(verify="ACCEPT_ALL")
    x = outreach(email=v)
    done(x, "buyer", "draft")
    assert sorted(v.calls) == [("find", "Omar Khalil", DOMAIN), ("verify", f"sara.haddad@{DOMAIN}")]   # D-080: every contact
    assert [(e["email"], e["status"], e["source"]) for e in emails_of(db, x.oid)] == [(f"sara.haddad@{DOMAIN}", "ACCEPT_ALL", "published")]
    assert x.tasks["buyer"]["result"]["contact_pending"] is True and x.tasks["buyer"]["result"]["email"] == "ACCEPT_ALL"
    assert opp_row(db, x.oid)["contact_pending"] is True and draft_of(db, x.oid)["recipient"] is None


def test_at41_pattern_lookup_counts_only_when_the_server_accepts_it(db, outreach):
    v = FakeVerifier(find_status="ACCEPT_ALL")
    x = outreach(email=v, people=buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE)))
    assert v.calls == [("find", "Sara Haddad", DOMAIN)] and emails_of(db, x.oid) == []
    assert opp_row(db, x.oid)["contact_pending"] is True


def test_verified_address_becomes_the_recipient(db, outreach):
    v = FakeVerifier(found=f"s.haddad@{DOMAIN}")
    x = outreach(email=v, people=buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE)))
    done(x, "draft")
    assert [(e["status"], e["source"]) for e in emails_of(db, x.oid)] == [("VALID", "pattern")]
    d = draft_of(db, x.oid)
    assert d["recipient"] == f"s.haddad@{DOMAIN}" and opp_row(db, x.oid)["contact_pending"] is False
    assert dr.recipient_problem(db, d) is None


def test_suppressed_domain_is_not_looked_up(db, outreach):
    suppress(db, reason="opted out (FIXTURE)", source="test", domain=DOMAIN)
    v = FakeVerifier(found=f"s.haddad@{DOMAIN}")
    x = outreach(email=v, people=buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE)))
    assert v.calls == [] and emails_of(db, x.oid) == []


def test_buyer_output_for_another_opportunity_fails(db, outreach):
    x = outreach(people=buyers(SARA, echo="00000000-0000-0000-0000-000000000000"))
    assert x.tasks["buyer"]["status"] != "completed" and people_of(db, x.oid) == []


# ================================================================ draft checks (AT-43)
def ctx(**kw):
    base = dict(readiness=Readiness.L2, claims={"K1": "Customers wait 3 days for a quote"}, max_words=80,
                urgency_terms=["urgent", "deadline"], roi_terms=["roi", "payback", "guarantee"])
    return CheckContext(**{**base, **kw})


def test_at43_text_checks():
    assert check_text("Quotes", "Your customers wait 3 days for a quote. Could that be faster?", ["K1"], ctx()) == []
    assert any("81 words" in p for p in check_text("s", "word " * 81, ["K1"], ctx()))
    assert any("K2" in p for p in check_text("s", "Quotes take time.", ["K1", "K2"], ctx()))
    assert any("no approved" in p for p in check_text("s", "Quotes take time.", ["K9"], ctx()))
    assert any("numbers not found" in p and "40" in p for p in check_text("s", "We cut quote time by 40%.", ["K1"], ctx()))
    assert any("numbers not found" in p for p in check_text("Save 5 hours", "Quotes take 3 days.", ["K1"], ctx()))
    assert any("not the cited proof" in p for p in check_text("s", "See https://evil.example/x now.", ["K1"], ctx()))
    proof = ctx(proof_urls={"https://dentrebair.com/case-studies/x"}, proof_text="10 days → 16 hrs to deliver")
    assert check_text("s", "Case: https://dentrebair.com/case-studies/x went from 10 days to 16 hrs.", ["K1"], proof) == []
    assert any("urgency" in p for p in check_text("Urgent", "Quotes take 3 days.", ["K1"], ctx()))
    assert check_text("Deadline", "Quotes take 3 days.", ["K1"], ctx(urgency_evidenced=True)) == []
    assert any("guarantee" in p for p in check_text("s", "Payback is guaranteed. Quotes take 3 days.", ["K1"], ctx()))
    assert check_text("s", "Payback in months. Quotes take 3 days.", ["K1"], ctx(economics_computed=True)) == []
    assert any("question" in p for p in check_text("s", "Quotes take 3 days.", ["K1"], ctx(readiness=Readiness.L1)))
    assert not any("urgency" in p for p in check_text("s", "Our urgentology team. Quotes take 3 days.", ["K1"], ctx()))


def test_draft_never_names_a_review_source_or_rating():
    """Operator rule 2026-12-09: the observation is what customers mention, never the site, score or review count."""
    rules = ctx(claims={"K1": "Google shows a 4.6 rating from 1,170 reviews; customers mention broken items"},
                source_terms=["google", "rating", "reviews", "stars"], company_name="AlFares Cargo")
    for body in ("Google shows a 4.6 rating. Is that right?", "Customers mention broken items in 1,170 reviews.",
                 "You are rated 4.6 stars."):
        assert any("review source" in p for p in check_text("s", body, ["K1"], rules)), body
    assert check_text("s", "Customers mention broken items. Does that match?", ["K1"], rules) == []
    named = ctx(source_terms=["stars"], company_name="Five Stars Removals")         # part of the company's own name
    assert check_text("Five Stars Removals", "Your customers wait 3 days for a quote.", ["K1"], named) == []


def test_draft_paragraphs_are_short():
    rules = ctx(max_paragraph_words=12)
    one_block = "Your customers wait 3 days for a quote and I wonder whether a shared log would help. Could that be faster?"
    assert any("paragraph has 21 words" in p for p in check_text("s", one_block, ["K1"], rules))
    split = "Hello team,\n\nYour customers wait 3 days for a quote.\n\nCould a shared log make that faster?"
    assert check_text("s", split, ["K1"], rules) == []


def test_at43_model_draft_that_breaks_a_rule_is_not_stored(db, outreach):
    x = outreach(draft=drafter(body=BODY_L1 + " Most forwarders save 12 hours a week."))
    assert x.tasks["draft"]["status"] != "completed"
    assert "numbers not found" in x.tasks["draft"]["last_error"]
    assert draft_of(db, x.oid) is None and opp_row(db, x.oid)["state"] == "candidate"


def test_at43_model_may_not_claim_proof_it_does_not_have(db, outreach):
    x = outreach(draft=drafter(proof=True))
    assert x.tasks["draft"]["status"] != "completed" and "proof is true" in x.tasks["draft"]["last_error"]


# ================================================================ review (AT-41, AT-44) and export
@pytest.fixture
def drafted(db, outreach):
    x = outreach(email=FakeVerifier(found=f"s.haddad@{DOMAIN}"),
                 people=buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE)))
    done(x, "draft")
    x.did = str(draft_of(db, x.oid)["id"])
    return x


def test_at44_edit_after_approval_makes_a_new_version_and_voids_the_approval(db, drafted):
    x = drafted
    first = dr.approve(db, x.rt.cfg, x.did, actor="operator")
    assert opp_row(db, x.oid)["state"] == "approved" and str(dr.active_approval(db, x.did)["id"]) == first
    r = dr.edit(db, x.rt.cfg, x.did, subject=SUBJECT, body=BODY_L1.replace("Glad", "Happy"), actor="operator")
    assert (r["version"], r["status"], r["problems"]) == (2, "ready", [])
    assert dr.active_approval(db, x.did) is None
    assert db.one("SELECT status FROM engine_draft_approvals WHERE id=%s", (first,))["status"] == "invalidated"
    assert opp_row(db, x.oid)["state"] == "ready_for_review"
    assert [v["version"] for v in db.all("SELECT version FROM engine_draft_versions WHERE draft_id=%s ORDER BY version", (x.did,))] == [1, 2]
    second = dr.approve(db, x.rt.cfg, x.did, actor="operator")
    assert db.one("SELECT content_hash FROM engine_draft_approvals WHERE id=%s", (second,))["content_hash"] == \
        draft_of(db, x.oid)["content_hash"]


REDRAFT = ("Hello,\n\nyour site says your team prepares each quote manually.\n\n"
           "Would capturing quote requests in one form help you reply the same day?")


def test_redraft_is_the_next_version_of_the_same_draft(db, drafted):
    """D-057: the model writes a new version; the recipient stays, the approval is void, the checks run again."""
    x = drafted
    before = draft_of(db, x.oid)
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    x.llm.responses["engine_draft"] = drafter(body=REDRAFT)
    assert dr.queue_redraft(db, x.did, actor="operator")["queued"] is True
    assert dr.queue_redraft(db, x.did, actor="operator")["queued"] is False             # once per version
    t = work(db, x.rt)
    assert t["status"] == "completed", t.get("last_error")
    row = draft_of(db, x.oid)
    assert (row["id"], row["version"], row["body"], row["status"]) == (before["id"], 2, REDRAFT, "ready")
    assert row["recipient"] == before["recipient"] and row["prompt_version"] == "v4"
    assert db.one("SELECT count(*) AS n FROM engine_drafts WHERE opportunity_id=%s", (x.oid,))["n"] == 1
    assert dr.active_approval(db, x.did) is None and opp_row(db, x.oid)["state"] == "ready_for_review"
    assert [v["version"] for v in db.all("SELECT version FROM engine_draft_versions WHERE draft_id=%s ORDER BY version",
                                         (x.did,))] == [1, 2]
    assert dr.queue_redraft(db, x.did, actor="operator")["queued"] is True              # a later version may be redrafted


def test_regenerate_asks_for_a_different_automation_not_new_wording(db, drafted):
    """D-099: the model is told what earlier versions offered and must pick another automation, asked as a question; a
    version that cites no evidence is accepted, since the new automation has none."""
    x = drafted
    before = draft_of(db, x.oid)
    seen: list[str] = []
    other = ("Hello,\n\nMany forwarders lose hours re-typing shipment updates for customers.\n\n"
             "Would an automatic status reply to customer questions help your team?")
    write = drafter(body=other, subject="Customer status questions", claims=())
    x.llm.responses["engine_draft"] = lambda user: (seen.append(user), write(user))[1]
    dr.queue_redraft(db, x.did, actor="operator")
    t = work(db, x.rt)
    assert t["status"] == "completed", t.get("last_error")
    assert "NEW ANGLE" in seen[0] and "do not offer the same automation" in seen[0] and before["subject"] in seen[0]
    row = draft_of(db, x.oid)
    assert (row["version"], row["subject"], row["body"]) == (2, "Customer status questions", other)


def test_redraft_that_breaks_a_rule_leaves_the_draft_unchanged(db, drafted):
    x = drafted
    before = draft_of(db, x.oid)
    x.llm.responses["engine_draft"] = drafter(body="Hello,\n\nGoogle shows customers mention slow quotes.\n\nCould we talk?")
    dr.queue_redraft(db, x.did, actor="operator")
    t = work(db, x.rt)
    assert t["status"] != "completed" and "review source" in (t["last_error"] or "")
    after = draft_of(db, x.oid)
    assert (after["version"], after["body"]) == (before["version"], before["body"])


def test_rejected_or_sent_drafts_cannot_be_redrafted(db, drafted):
    x = drafted
    dr.reject(db, x.did, actor="operator", reason="no")
    with pytest.raises(dr.DraftError, match="rejected"):
        dr.queue_redraft(db, x.did, actor="operator")

def test_saving_the_same_text_is_not_a_new_version(db, drafted):
    d = draft_of(db, drafted.oid)
    assert dr.edit(db, drafted.rt.cfg, drafted.did, subject=d["subject"], body=d["body"], actor="operator")["version"] == 1


def test_at43_operator_edit_is_checked_and_a_blocked_draft_cannot_be_approved(db, drafted):
    x = drafted
    r = dr.edit(db, x.rt.cfg, x.did, subject="Act now", body="Guaranteed payback. " + "word " * 90, actor="operator")
    assert r["status"] == "blocked" and len(r["problems"]) >= 3
    with pytest.raises(dr.DraftError, match="blocked"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    r = dr.edit(db, x.rt.cfg, x.did, subject=SUBJECT, body=BODY_L1, actor="operator")
    assert r["status"] == "ready"


def test_at41_operator_supplied_recipient_is_labelled_and_voids_approval(db, outreach):
    x = outreach()                                                      # published address, unverified: contact-pending
    did = str(draft_of(db, x.oid)["id"])
    with pytest.raises(dr.DraftError, match="no recipient"):
        dr.approve(db, x.rt.cfg, did, actor="operator")
    with pytest.raises(dr.DraftError, match="not an email"):
        dr.set_recipient(db, x.rt.cfg, did, email="sara at example", actor="operator")
    r = dr.set_recipient(db, x.rt.cfg, did, email=f"Sara@{DOMAIN}", actor="operator")
    assert r["version"] == 2 and opp_row(db, x.oid)["contact_pending"] is False
    em = db.one("SELECT * FROM engine_contact_emails WHERE email=%s", (f"sara@{DOMAIN}",))
    assert (em["status"], em["source"]) == ("NOT_VERIFIED", "operator")                    # never marked verified
    dr.approve(db, x.rt.cfg, did, actor="operator")
    r = dr.set_recipient(db, x.rt.cfg, did, email=f"ops@{DOMAIN}", actor="operator")
    assert dr.active_approval(db, did) is None and opp_row(db, x.oid)["state"] == "ready_for_review"
    text, excluded = dr.export(db, x.rt.cfg, x.cid, actor="operator")
    assert excluded == [] and len(list(csv.DictReader(io.StringIO(text)))) == 0          # not approved any more
    dr.approve(db, x.rt.cfg, did, actor="operator")
    rows = list(csv.DictReader(io.StringIO(dr.export(db, x.rt.cfg, x.cid, actor="operator")[0])))
    assert rows[0]["recipient_status"] == "operator-supplied (not verified)" and rows[0]["recipient"] == f"ops@{DOMAIN}"


def test_suppression_is_rechecked_at_approval_and_export(db, drafted):
    x = drafted
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    text, excluded = dr.export(db, x.rt.cfg, x.cid, actor="operator")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert excluded == [] and rows[0]["recipient"] == f"s.haddad@{DOMAIN}" and rows[0]["recipient_status"] == "verified"
    assert rows[0]["claims"].startswith("Synthetic claim about the company (") and SITE in rows[0]["claims"]
    suppress(db, reason="unsubscribed (FIXTURE)", source="test", email=f"s.haddad@{DOMAIN}")
    text, excluded = dr.export(db, x.rt.cfg, x.cid, actor="operator")
    assert list(csv.DictReader(io.StringIO(text))) == [] and "suppression" in excluded[0]["reason"]
    dr.edit(db, x.rt.cfg, x.did, subject=SUBJECT, body=BODY_L1.replace("Glad", "Happy"), actor="operator")
    with pytest.raises(dr.DraftError, match="suppression"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")


def test_claim_withdrawn_after_approval_blocks_export(db, drafted):
    x = drafted
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    db.run("UPDATE engine_claims SET contradicted=true WHERE company_id=%s", (x.co,))
    text, excluded = dr.export(db, x.rt.cfg, x.cid, actor="operator")
    assert "claims no longer approved: K1" in excluded[0]["reason"]


def test_tampered_content_is_not_exported(db, drafted):
    x = drafted
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    db.run("UPDATE engine_drafts SET body=body || ' Extra.' WHERE id=%s", (x.did,))
    assert dr.export(db, x.rt.cfg, x.cid, actor="operator")[1][0]["reason"] == "no approval for the current content"


def test_export_escapes_spreadsheet_formulas(db, drafted):
    x = drafted
    dr.edit(db, x.rt.cfg, x.did, subject='=HYPERLINK("https://evil.example")', body=BODY_L1, actor="operator")
    d = draft_of(db, x.oid)
    assert d["status"] == "blocked"                                    # a link that is not the cited proof
    dr.edit(db, x.rt.cfg, x.did, subject="=SUM(A)+cmd", body="@" + BODY_L1, actor="operator")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    rows = list(csv.DictReader(io.StringIO(dr.export(db, x.rt.cfg, x.cid, actor="operator")[0])))
    assert rows[0]["subject"] == "'=SUM(A)+cmd" and rows[0]["body"].startswith("'@Hello")
    assert [dr.cell(v) for v in ("-1", "+x", "\tx", "plain", None)] == ["'-1", "'+x", "'\tx", "plain", ""]


def test_reject_closes_the_opportunity_and_the_draft(db, drafted):
    x = drafted
    dr.reject(db, x.did, actor="operator", reason="not a fit")
    o = opp_row(db, x.oid)
    assert (o["state"], o["termination_reason"]) == ("rejected", "operator_rejected")
    with pytest.raises(dr.DraftError):
        dr.edit(db, x.rt.cfg, x.did, subject="x y z", body=BODY_L1, actor="operator")
    with pytest.raises(dr.DraftError):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")


# ================================================================ ranking and metrics (FR-08)
def test_normalised_score_uses_only_known_parts():
    s, cov = sales._normalised({"a": (0.7, Decimal(80)), "b": (0.2, Decimal(50)), "c": (0.1, None)})
    assert (s, cov) == (Decimal("73.3"), Decimal("0.900"))
    assert sales._normalised({"a": (0.7, None), "b": (0.3, None)}) == (None, Decimal(0))


def test_only_verified_opportunities_are_ranked(db, outreach):
    x = outreach(until="solution")
    assert sales.rank(db, x.cid, x.rt.cfg, TODAY)[0]["buyer_access"] is None
    db.run("UPDATE engine_opportunities SET verdict=NULL WHERE id=%s", (x.oid,))
    assert sales.rank(db, x.cid, x.rt.cfg, TODAY) == []


def test_ranking_tier_and_score(db, drafted):
    x = drafted
    o, screen = opp_row(db, x.oid), Decimal("65.0")
    r = sales.rank(db, x.cid, x.rt.cfg, TODAY)
    assert len(r) == 1 and r[0]["tier"] == 1                           # a job posting dated inside 30 days
    expected = ((Decimal("0.7") * o["score"] + Decimal("0.2") * screen + Decimal("0.1") * 100)).quantize(Decimal("0.1"))
    assert (r[0]["score"], r[0]["coverage"], r[0]["buyer_access"]) == (expected, Decimal("1.000"), Decimal(100))
    assert sales.rank(db, x.cid, x.rt.cfg, TODAY + dt.timedelta(days=60))[0]["tier"] == 2


def test_metrics_null_on_zero_denominators(db, drafted):
    m = sales.metrics(db, drafted.cid)
    assert m["qualified_opportunities"] == 1 and m["cost_per_qualified_usd"] is not None
    from dentrebair.engine.repo import create_campaign
    empty = create_campaign(db, "Empty (FIXTURE)", drafted.rt.cfg, actor="test")
    m = sales.metrics(db, empty)
    assert (m["qualified_opportunities"], m["qualified_per_hour"], m["cost_per_qualified_usd"]) == (0, None, None)


# ================================================================ web review page
@pytest.fixture
def web(db, policy, drafted):
    from dentrebair.api.app import create_app
    from tests.conftest import make_settings
    from tests.helpers import make_rt
    return TestClient(create_app(make_rt(db, make_settings(), policy))), drafted


def csrf_of(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]
    return re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def test_web_pages_render_and_bad_ids_are_404(web):
    client, x = web
    r = client.get(f"/engine?campaign={x.cid}")
    assert r.status_code == 200 and "Opportunity 1" in r.text and "Sara Haddad" in r.text
    r = client.get(f"/engine/opportunities/{x.oid}")
    assert r.status_code == 200 and 'class="icon-btn send"' in r.text and f"s.haddad@{DOMAIN}" in r.text
    assert "Verified by the mail server" in r.text
    assert client.get("/engine/opportunities/not-a-uuid").status_code == 404
    assert client.get("/engine/opportunities/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/engine?campaign=nope").status_code == 404


def test_every_button_on_the_draft_page_names_an_action_the_server_knows(db, web):
    """D-097: D-093's display filter capitalised the hidden action names ("Send_linkedin"), so every button on the
    draft page answered "unknown action". The page's own action values must be the ones the server handles."""
    import re
    client, x = web
    page = client.get(f"/engine/opportunities/{x.oid}").text
    assert "No active mailbox, so no email can go" in page or "emails left today" in page     # D-100
    actions = set(re.findall(r'name="action" value="([^"]*)"', page))
    assert actions and all(re.fullmatch(r"[a-z_]+", a) for a in actions), actions
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    seen = page.split('name="seen" value="', 1)[1].split('"', 1)[0]
    for action in actions:
        r = client.post(f"/engine/drafts/{x.did}/action", data={"csrf": token, "seen": seen, "action": action},
                        follow_redirects=False)
        assert "unknown action" not in r.text, action


def test_a_contact_not_found_on_linkedin_is_warned_about_on_both_pages(db, web):
    """D-095: the reason is a warning on the company and draft pages, with a crossed-out LinkedIn icon beside the name,
    not only a row in No contact found."""
    client, x = web
    d = draft_of(db, x.oid)
    why = ("not found on LinkedIn: the company has no website, so LinkedIn was searched by its name, and nobody with "
           "this first name lists \"Fixture Cargo\" in AE as their company")
    db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, provider, status, reason, detail) "
           "VALUES (%s,%s,'reachhunt','not_found','Find email pressed',%s)", (d["contact_id"], x.oid, why))
    co = db.one("SELECT company_id FROM engine_opportunities WHERE id=%s", (x.oid,))["company_id"]
    for page in (client.get(f"/engine/opportunities/{x.oid}"), client.get(f"/engine/companies/{co}?campaign={x.cid}")):
        assert page.status_code == 200
        assert "Sara Haddad was not found on LinkedIn." in page.text and "The company has no website" in page.text
        assert 'class="in-link in-miss"' in page.text and 'aria-label="Sara Haddad not found on LinkedIn"' in page.text
    with db.tx() as c:                                    # a profile link ends the warning
        c.execute("UPDATE engine_contacts SET profile_url='https://www.linkedin.com/in/sara-fixture' WHERE id=%s",
                  (d["contact_id"],))
    assert "was not found on LinkedIn" not in client.get(f"/engine/opportunities/{x.oid}").text


def test_web_actions_need_csrf_and_report_refusals(db, web):
    client, x = web
    assert client.post(f"/engine/drafts/{x.did}/send", data={"seen": draft_of(db, x.oid)["content_hash"]}).status_code in (400, 403)
    assert draft_of(db, x.oid)["status"] == "ready"
    token = csrf_of(client, f"/engine/opportunities/{x.oid}")
    r = client.post(f"/engine/drafts/{x.did}/action", data={"action": "edit", "csrf": token, "subject": "Act now",
                                                            "body": "Urgent: " + BODY_L1}, follow_redirects=False)
    assert r.status_code == 303 and draft_of(db, x.oid)["status"] == "blocked"
    r = client.post(f"/engine/drafts/{x.did}/send", data={"csrf": token, "seen": draft_of(db, x.oid)["content_hash"]},
                    follow_redirects=False)
    assert r.status_code == 409 and "urgency" in r.text and draft_of(db, x.oid)["status"] == "blocked"
    client.post(f"/engine/drafts/{x.did}/action", data={"action": "edit", "csrf": token, "subject": SUBJECT, "body": BODY_L1})
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    r = client.get(f"/engine/export.csv?campaign={x.cid}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv") and r.headers["x-excluded-drafts"] == "0"
    assert f"s.haddad@{DOMAIN}" in r.text
