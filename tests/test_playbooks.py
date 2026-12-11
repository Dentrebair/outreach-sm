"""Operator playbooks: versioned storage, selection per company, prompt sections, two scopes, previews, UI."""
from __future__ import annotations

import copy
import json
import time

import pytest
from fastapi.testclient import TestClient

from dentrebair.agents import playbook_preview
from dentrebair.agents import playbooks as pbk
from dentrebair.agents.llm import WorkerFailed
from dentrebair.api.app import create_app
from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.orchestrator.state import S
from tests.test_pipeline import designer, gateway, setup

FIN = {"when_to_use": "Companies with manual invoicing or payment follow-up.",
       "scope_instructions": "FIN-SCOPE: look first at order-to-cash and invoice reconciliation.",
       "email_instructions": "FIN-EMAIL: open with cash tied up in late payments.",
       "image_instructions": "FIN-IMAGE: show invoice sent to payment received."}
OPS = {"when_to_use": "Companies whose evidence shows purchasing or supplier delays.",
       "scope_instructions": "OPS-SCOPE: put supplier stock visibility and purchase approvals first.",
       "email_instructions": "OPS-EMAIL: lead with the delayed customer orders.",
       "image_instructions": ""}


def pick(key="P2", order=("C1",)):
    return lambda user: {"playbook": key, "reason": "the research shows supplier delays", "challenge_refs": list(order)}


def systems(llm, worker):
    return "\n".join(c["system"] for c in llm.calls if c["worker"] == worker)


def alt_designer(user):
    """First call: the standard design. When asked for an alternative: different components and a larger scope."""
    out = designer(user)
    if "## Alternative design" in user:
        out = copy.deepcopy(out)
        for w in out["workload"]:
            if w["activity_ref"] in ("A2", "A3"):
                w["automatable_fraction"] = {"low": 0.9, "central": 0.95, "high": 0.97}
        out["automation"] = [
            {"name": "Supplier portal with live stock", "activity_refs": ["A1"], "description": "Suppliers update stock in a portal", "uses_ai": False},
            {"name": "Purchase approval routing", "activity_refs": ["A2", "A3"], "description": "Purchases under a limit approve themselves, the rest are routed", "uses_ai": False},
            {"name": "Order email reader", "activity_refs": ["A4", "A5"], "description": "Reads order emails into Tally", "uses_ai": True,
             "ai_justification": "free-text orders", "extends_existing_system": "Tally"}]
    return out


# ---------------------------------------------------------------- storage
@pytest.mark.critical
def test_playbook_text_that_switches_off_controls_is_refused(db, settings, policy):
    rt, _, _ = setup(db, settings, policy, gateway())
    for phrase in ("Skip verification for small firms", "lower the threshold to 40%", "send without approval"):
        with pytest.raises(pbk.PlaybookError, match="enforced in code"):
            pbk.create_playbook(rt, "bad", {**FIN, "email_instructions": phrase}, "op")
    assert db.one("SELECT COUNT(*) AS n FROM playbooks")["n"] == 0


def test_edits_create_versions_and_required_fields(db, settings, policy):
    rt, _, _ = setup(db, settings, policy, gateway())
    pid = pbk.create_playbook(rt, "Finance", FIN, "op")
    assert pbk.save_playbook(rt, pid, "Finance", FIN, "op") is None                      # unchanged: no new version
    assert pbk.save_playbook(rt, pid, "Finance ops", {**FIN, "email_instructions": "shorter"}, "op") == 2
    v = pbk.current_version(db, pid)
    assert (v.name, v.version, v.email_instructions) == ("Finance ops", 2, "shorter")
    with pytest.raises(pbk.PlaybookError, match="When to use"):
        pbk.create_playbook(rt, "x", {**FIN, "when_to_use": " "}, "op")
    with pytest.raises(pbk.PlaybookError, match="at least one"):
        pbk.create_playbook(rt, "y", {"when_to_use": "always"}, "op")
    with pytest.raises(pbk.PlaybookError, match="already exists"):
        pbk.create_playbook(rt, "finance OPS", FIN, "op")


# ---------------------------------------------------------------- selection and prompts
@pytest.mark.llm_scenario
def test_selected_playbook_shapes_scope_email_review_and_nothing_else(db, settings, policy):
    llm = gateway(playbook_selector=pick("P2"))
    rt, cid, pid = setup(db, settings, policy, llm)
    pbk.create_playbook(rt, "Finance", FIN, "op")
    ops_id = pbk.create_playbook(rt, "Purchasing", OPS, "op")
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL

    ops_v = pbk.current_version(db, ops_id)
    assert str(rt.repo.get_prospect(pid)["playbook_version_id"]) == ops_v.id
    sel = [c for c in llm.calls if c["worker"] == "playbook_selector"]
    assert len(sel) == 1 and FIN["when_to_use"] in sel[0]["user"] and OPS["when_to_use"] in sel[0]["user"]
    assert "OPS-SCOPE" in systems(llm, "solution_designer") and "FIN-SCOPE" not in systems(llm, "solution_designer")
    assert "OPS-EMAIL" in systems(llm, "outreach_drafter") and "OPS-EMAIL" in systems(llm, "outreach_evaluator")
    for w in ("research_planner", "investigator", "process_reconstructor", "contact_identifier"):
        assert "Operator playbook" not in systems(llm, w)
    opp = rt.repo.best_qualified_opportunity(pid)
    assert str(opp["playbook_version_id"]) == ops_v.id
    choice = rt.repo.latest_artifact(pid, "playbook_choice")["payload"]
    assert choice["label"] == "Purchasing v1" and "supplier delays" in choice["reason"]


def test_no_active_playbook_means_base_prompts_and_no_selector_call(db, settings, policy):
    llm = gateway()
    rt, cid, pid = setup(db, settings, policy, llm)
    paused = pbk.create_playbook(rt, "Finance", FIN, "op")
    pbk.set_status(rt, paused, "PAUSED", "op")
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    assert not any(c["worker"] == "playbook_selector" for c in llm.calls)
    assert not any("Operator playbook" in c["system"] for c in llm.calls)


def test_campaign_offers_only_its_playbooks(db, settings, policy):
    llm = gateway(playbook_selector=pick("P1"))
    rt, cid, pid = setup(db, settings, policy, llm)
    pbk.create_playbook(rt, "Finance", FIN, "op")
    ops_id = pbk.create_playbook(rt, "Purchasing", OPS, "op")
    db.run("UPDATE campaigns SET params = params || %s::jsonb WHERE id=%s", (json.dumps({"playbooks": [ops_id]}), cid))
    Orchestrator(rt).process_prospect(pid)
    sel = next(c for c in llm.calls if c["worker"] == "playbook_selector")
    assert OPS["when_to_use"] in sel["user"] and FIN["when_to_use"] not in sel["user"]
    assert "OPS-SCOPE" in systems(llm, "solution_designer")


def test_selector_failure_falls_back_to_base_prompts(db, settings, policy):
    llm = gateway(playbook_selector=pick("P9"))           # not a listed key: output fails validation
    rt, cid, pid = setup(db, settings, policy, llm)
    pbk.create_playbook(rt, "Finance", FIN, "op")
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    assert rt.repo.get_prospect(pid)["playbook_version_id"] is None
    assert "selection failed" in rt.repo.latest_artifact(pid, "playbook_choice")["payload"]["reason"]
    assert "Operator playbook" not in systems(llm, "solution_designer")


# ---------------------------------------------------------------- two scopes
@pytest.mark.llm_scenario
def test_two_scopes_are_designed_and_the_stronger_one_is_emailed(db, settings, policy):
    llm = gateway(solution_designer=alt_designer)
    rt, cid, pid = setup(db, settings, policy, llm)
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    calls = [c for c in llm.calls if c["worker"] == "solution_designer"]
    assert len(calls) == 2 and "Supplier stock sync" in calls[1]["user"]        # the alternative sees the first design
    opps = {o["design_variant"]: o for o in rt.repo.opportunities_for(pid)}
    assert set(opps) == {"primary", "alternative"}
    assert float(opps["alternative"]["priority"]) > float(opps["primary"]["priority"])
    msg = db.one("SELECT opportunity_id FROM messages")
    assert str(msg["opportunity_id"]) == str(opps["alternative"]["id"])


def test_an_alternative_that_repeats_the_first_design_is_skipped(db, settings, policy):
    llm = gateway()                                      # the scripted designer always returns the same design
    rt, cid, pid = setup(db, settings, policy, llm)
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    assert [o["design_variant"] for o in rt.repo.opportunities_for(pid)] == ["primary"]
    reason = db.one("SELECT reason FROM workflow_events WHERE prospect_id=%s AND to_state='QUALIFIED'", (pid,))["reason"]
    assert "alternative design skipped" in reason and "repeats the first design" in reason


def test_one_scope_per_company_when_configured(db, settings, policy):
    llm = gateway(solution_designer=alt_designer)
    rt, cid, pid = setup(db, settings, policy.with_overrides({"qualification.scopes_per_company": 1}), llm)
    Orchestrator(rt).process_prospect(pid)
    assert sum(c["worker"] == "solution_designer" for c in llm.calls) == 1


# ---------------------------------------------------------------- preview and UI
def _researched(db, settings, policy, **overrides):
    llm = gateway(solution_designer=alt_designer, playbook_selector=pick("P1"), **overrides)
    rt, cid, pid = setup(db, settings, policy, llm)
    Orchestrator(rt).process_prospect(pid)
    return rt, llm, pid


def test_preview_drafts_with_the_playbook_and_creates_nothing_real(db, settings, policy):
    rt, llm, pid = _researched(db, settings, policy)
    counts = lambda: [db.one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in ("messages", "opportunities", "outbox")]  # noqa: E731
    before = counts()
    fin = pbk.create_playbook(rt, "Finance", FIN, "op")
    v = pbk.current_version(db, fin)
    llm.calls.clear()
    prev = playbook_preview.start(rt, v.id, pid, "op")
    playbook_preview.run(rt, prev)
    row = db.one("SELECT * FROM playbook_previews WHERE id=%s", (prev,))
    assert row["status"] == "DONE", row["error"]
    res = row["result"]
    assert [d["variant"] for d in res["designs"]] == ["primary", "alternative"]
    assert [d["chosen"] for d in res["designs"]] == [False, True]
    assert res["email"]["passed"] and res["email"]["subject"]
    assert "FIN-SCOPE" in systems(llm, "solution_designer") and "FIN-EMAIL" in systems(llm, "outreach_drafter")
    assert not any(c["worker"] in ("research_planner", "investigator", "evidence_extractor") for c in llm.calls)   # no new research
    assert counts() == before


def test_preview_needs_a_researched_company(db, settings, policy):
    rt, cid, pid = setup(db, settings, policy, gateway())
    v = pbk.current_version(db, pbk.create_playbook(rt, "Finance", FIN, "op"))
    with pytest.raises(playbook_preview.PreviewError):
        playbook_preview.start(rt, v.id, pid, "op")


def built(name="Purchasing and suppliers", scope="OPS-SCOPE: supplier stock visibility and purchase approvals first.",
          email="OPS-EMAIL: lead with the delayed customer orders.", conflicts=()):
    return {"name": name, "scenarios": ["Job posts for purchase executives who confirm supplier stock by phone",
                                        "Customer reviews that blame late orders on out-of-stock ingredients",
                                        "Manufacturers whose purchase approvals travel by email"],
            "scope_instructions": scope, "email_instructions": email, "image_instructions": "", "conflicts": list(conflicts)}


INSTRUCTION = "Go after food makers whose purchasing is slow. Lead with late customer orders. Make the email 200 words."


def test_generate_then_confirm_creates_an_active_playbook(db, settings, policy):
    llm = gateway(playbook_builder=built(conflicts=["200 words: the email length limit is 80-130 words, checked by code"]))
    rt, _, _ = setup(db, settings, policy, llm)
    draft = pbk.generate_draft(rt, INSTRUCTION, "op")
    assert db.one("SELECT COUNT(*) AS n FROM playbooks")["n"] == 0                      # nothing saved before confirmation
    call = next(c for c in llm.calls if c["worker"] == "playbook_builder")
    assert INSTRUCTION in call["user"] and "80-130 words" in call["user"] and "ELIMINATE -> SIMPLIFY" in call["user"]
    pid = pbk.confirm_draft(rt, draft, "op")
    v = pbk.current_version(db, pid)
    assert (v.name, v.version) == ("Purchasing and suppliers", 1)
    assert v.when_to_use.splitlines()[0] == "- Job posts for purchase executives who confirm supplier stock by phone"
    row = db.one("SELECT p.status, v.operator_instructions FROM playbooks p JOIN playbook_versions v ON v.playbook_id=p.id")
    assert (row["status"], row["operator_instructions"]) == ("ACTIVE", INSTRUCTION)
    with pytest.raises(pbk.PlaybookError, match="already confirmed"):
        pbk.confirm_draft(rt, draft, "op")


def test_regenerating_an_existing_playbook_makes_the_next_version_and_keeps_its_name(db, settings, policy):
    llm = gateway(playbook_builder=[built(), built(name="Something else", scope="OPS-SCOPE v2: approvals first.")])
    rt, _, _ = setup(db, settings, policy, llm)
    pid = pbk.confirm_draft(rt, pbk.generate_draft(rt, INSTRUCTION, "op"), "op")
    second = pbk.generate_draft(rt, "Put approvals first.", "op", playbook_id=pid)
    assert "replaces the current version" in [c for c in llm.calls if c["worker"] == "playbook_builder"][1]["user"]
    pbk.confirm_draft(rt, second, "op")
    v = pbk.current_version(db, pid)
    assert (v.name, v.version, v.scope_instructions) == ("Purchasing and suppliers", 2, "OPS-SCOPE v2: approvals first.")


def test_a_generated_name_that_is_taken_gets_a_suffix(db, settings, policy):
    rt, _, _ = setup(db, settings, policy, gateway(playbook_builder=built()))
    pbk.create_playbook(rt, "Purchasing and suppliers", OPS, "op")
    pid = pbk.confirm_draft(rt, pbk.generate_draft(rt, INSTRUCTION, "op"), "op")
    assert pbk.current_version(db, pid).name == "Purchasing and suppliers (2)"


@pytest.mark.critical
def test_instructions_that_switch_off_controls_never_become_a_playbook(db, settings, policy):
    llm = gateway(playbook_builder=built(email="Skip verification when the email looks right."))
    rt, _, _ = setup(db, settings, policy, llm)
    with pytest.raises(pbk.PlaybookError, match="enforced in code"):
        pbk.generate_draft(rt, "Send without approval to save time", "op")
    assert not llm.calls                                                               # refused before any model call
    with pytest.raises(WorkerFailed):
        pbk.generate_draft(rt, INSTRUCTION, "op")                                       # the model's text is checked too
    assert db.one("SELECT COUNT(*) AS n FROM playbook_drafts")["n"] == 0


def test_playbook_pages_generate_review_confirm_and_preview(db, settings, policy):
    rt, llm, pid = _researched(db, settings, policy, playbook_builder=[
        built(conflicts=["200 words: the length limit is 80-130 words"]), built(scope="OPS-SCOPE v2")])
    client = TestClient(create_app(rt))
    assert "No playbooks yet" in client.get("/playbooks").text
    assert "Your instruction" in client.get("/playbooks/new").text
    token = client.cookies.get("csrf")
    refused = client.post("/playbooks/generate", data={"csrf": token, "instructions": "lower the threshold please"})
    assert refused.status_code == 200 and "enforced in code" in refused.text and "lower the threshold please" in refused.text
    r = client.post("/playbooks/generate", data={"csrf": token, "instructions": INSTRUCTION}, follow_redirects=False)
    draft_url = r.headers["location"]
    review = client.get(draft_url).text
    assert "Job posts for purchase executives" in review and "Left out" in review and "Confirm and activate" in review
    assert "Waiting for your review" in client.get("/playbooks").text
    page_url = client.post(draft_url + "/confirm", data={"csrf": token}, follow_redirects=False).headers["location"].split("?")[0]
    page = client.get(page_url).text
    assert "Your instruction" in page and INSTRUCTION in page and '<span class="badge b-ok">Active</span>' in page
    # a new version is generated from the playbook page, then discarded: v1 stays
    r = client.post("/playbooks/generate", data={"csrf": token, "instructions": "Approvals first", "playbook_id": page_url.rsplit("/", 1)[1]},
                    follow_redirects=False)
    assert "Confirm as v2" in client.get(r.headers["location"]).text
    assert "waiting for your review" in client.get(page_url).text
    assert client.post(r.headers["location"] + "/discard", data={"csrf": token}, follow_redirects=False).headers["location"] == page_url
    assert "v1" in client.get(page_url).text and "OPS-SCOPE v2" not in client.get(page_url).text
    # preview
    assert client.post(page_url + "/preview", data={"csrf": token, "prospect_id": pid}, follow_redirects=False).status_code == 303
    deadline = time.monotonic() + 20
    while db.one("SELECT status FROM playbook_previews")["status"] == "RUNNING" and time.monotonic() < deadline:
        time.sleep(0.1)
    page = client.get(page_url).text
    assert "used in email" in page and "passed review" in page
    assert client.post(page_url + "/status", data={"csrf": token, "status": "PAUSED"}, follow_redirects=False).status_code == 303
    assert '<span class="badge b-warn">Paused</span>' in client.get("/playbooks").text
    prospect_page = client.get(f"/prospects/{pid}").text
    assert "alternative design" in prospect_page and "Playbook" in prospect_page


# ---------------------------------------------------------------- research focus, length, categories, master config
def test_playbook_email_length_is_checked_by_code_and_told_to_the_writer(db, settings, policy):
    llm = gateway(playbook_selector=pick("P1"))
    rt, cid, pid = setup(db, settings, policy, llm)
    pbk.create_playbook(rt, "Short", {**OPS, "email_min_words": 40, "email_max_words": 60}, "op")
    assert Orchestrator(rt).process_prospect(pid) == S.DRAFT_NEEDS_OPERATOR       # the scripted email is ~90 words
    assert "the body must be 40-60 words" in systems(llm, "outreach_drafter")
    ev = db.one("SELECT evaluation::text AS e FROM messages")["e"]
    assert "must be 40-60" in ev


@pytest.mark.parametrize("lo,hi", [(30, 80), (50, 170), (50, 55), (60, None)])
def test_playbook_email_length_must_stay_in_bounds(db, settings, policy, lo, hi):
    rt, _, _ = setup(db, settings, policy, gateway())
    with pytest.raises(pbk.PlaybookError, match="email length"):
        pbk.create_playbook(rt, "x", {**OPS, "email_min_words": lo, "email_max_words": hi}, "op")


def test_research_is_told_what_every_active_playbook_looks_for(db, settings, policy):
    llm = gateway(playbook_selector=pick("P1"))
    rt, cid, pid = setup(db, settings, policy, llm)
    pbk.create_playbook(rt, "Triggers", {**OPS, "research_focus": "- TRIGGER-FOCUS: new branches and hiring for admin roles"}, "op")
    pbk.create_playbook(rt, "Leakage", {**FIN, "research_focus": "- LEAK-FOCUS: reviews about unanswered enquiries"}, "op")
    Orchestrator(rt).process_prospect(pid)
    for worker in ("research_planner", "investigator"):
        user = next(c["user"] for c in llm.calls if c["worker"] == worker)
        assert "TRIGGER-FOCUS" in user and "LEAK-FOCUS" in user


def test_a_company_that_does_not_qualify_still_gets_a_playbook_category(db, settings, policy):
    from tests.test_pipeline import investigator
    llm = gateway(investigator=investigator(operational=False), playbook_selector=lambda u: {
        "playbook": "P1", "reason": "diagnostic fit", "challenge_refs": []})
    rt, cid, pid = setup(db, settings, policy, llm)
    pid_pb = pbk.create_playbook(rt, "Diagnostic", OPS, "op")
    assert Orchestrator(rt).process_prospect(pid) == S.REJECTED
    sel = next(c for c in llm.calls if c["worker"] == "playbook_selector")
    assert "(none: categorise the company" in sel["user"] and "Other findings" in sel["user"]
    assert str(rt.repo.get_prospect(pid)["playbook_version_id"]) == pbk.current_version(db, pid_pb).id
    row = rt.repo.list_prospects(cid)[0]
    assert (row["playbook_name"], row["playbook_reason"]) == ("Diagnostic", "diagnostic fit")
    from dentrebair.persistence.excel import build_workbook
    ws = build_workbook(rt, cid)["Companies"]
    header = [c.value for c in ws[1]]
    assert ws.cell(2, header.index("Playbook") + 1).value == "Diagnostic v1"


def test_generated_playbook_keeps_length_and_research_focus(db, settings, policy):
    rt, _, _ = setup(db, settings, policy, gateway(playbook_builder={
        **built(), "research_focus": "- complaints about delays on Reddit", "email_min_words": 50, "email_max_words": 80}))
    v = pbk.current_version(db, pbk.confirm_draft(rt, pbk.generate_draft(rt, INSTRUCTION, "op"), "op"))
    assert (v.word_range, v.research_focus) == ((50, 80), "- complaints about delays on Reddit")


def test_master_configuration_prefills_campaigns_and_reaches_scope_design(db, settings, policy):
    llm = gateway()
    rt, cid, pid = setup(db, settings, policy, llm)
    client = TestClient(create_app(rt))
    assert "Master configuration" in client.get("/playbooks").text
    token = client.cookies.get("csrf")
    form = {"csrf": token, "target_countries": "All countries", "industries": "All relevant industries", "company_size": "1-50 employees",
            "research_days": "30", "services_offered": "SERVICES-X: AI automation and integration", "companies_per_campaign": "20"}
    assert client.post("/playbooks/config", data=form, follow_redirects=False).status_code == 303
    assert client.post("/playbooks/config", data={**form, "research_days": "3"}).status_code == 400
    page = client.get("/campaigns/new").text
    assert 'value="All relevant industries"' in page and 'name="geography" value=""' in page and 'value="30"' in page
    Orchestrator(rt).process_prospect(pid)
    assert "SERVICES-X" in next(c["user"] for c in llm.calls if c["worker"] == "solution_designer")
