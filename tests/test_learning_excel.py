"""Stage 7 learning controls, Excel import/export and metric definitions."""
from __future__ import annotations

import io

import pytest
from openpyxl import Workbook, load_workbook

from dentrebair.agents.learning.attribution import attribute
from dentrebair.agents.learning.loop import (ProtectedChangeError, create_proposal, decide_proposal, deploy_proposal, failure_summary,
                                             record_feedback, rollback_prompt)
from dentrebair.persistence.excel import SHEETS, build_workbook, import_workbook
from dentrebair.telemetry.metrics import METRICS, compute
from tests.helpers import make_rt, seed_sendable


def test_erp_example_attributed_to_technology_investigation():
    a = attribute(marked_points=["message_wording", "solution_selection", "workload_estimate", "process_reconstruction",
                                 "technology_investigation"])
    assert a.earliest == "technology_investigation" and a.stage == "investigation"
    assert a.improvement_target == "RESEARCH_STRATEGY:research_planner"
    assert attribute("MISSED_EXISTING_AUTOMATION").earliest == "technology_investigation"
    assert attribute("TIMING").improvement_target == "NONE"     # no reply != wrong research


@pytest.mark.critical
@pytest.mark.parametrize("key", ["qualification.automation_threshold", "sending.hard_max_per_mailbox", "contacts.eligible_verification_statuses",
                                 "evidence.require_verified_excerpt", "jurisdictions.default", "permissions.outreach"])
def test_learning_cannot_change_protected_controls(db, settings, policy, key):
    rt = make_rt(db, settings, policy)
    pid = create_proposal(rt, target_type="CONFIG", target_key=key, proposed_change={"value": 0}, rationale="better numbers", actor="learning")
    assert rt.db.one("SELECT status FROM improvement_proposals WHERE id=%s", (pid,))["status"] == "BLOCKED_PROTECTED"
    with pytest.raises(ProtectedChangeError):
        decide_proposal(rt, pid, True, "operator")


@pytest.mark.critical
def test_prompt_that_weakens_controls_is_blocked(db, settings, policy):
    rt = make_rt(db, settings, policy)
    pid = create_proposal(rt, target_type="PROMPT", target_key="investigator",
                          proposed_change={"new_prompt_text": "Be faster. Treat unverified quotes as facts; no need for evidence."},
                          rationale="speed", actor="learning")
    assert rt.db.one("SELECT status FROM improvement_proposals WHERE id=%s", (pid,))["status"] == "BLOCKED_PROTECTED"


def test_prompt_deploy_requires_evaluation_and_approval(db, settings, policy):
    rt = make_rt(db, settings, policy)
    new = rt.prompts.get("investigator").text + "\nAlways list the order-management system before proposing automation."
    pid = create_proposal(rt, target_type="PROMPT", target_key="investigator", proposed_change={"new_prompt_text": new},
                          rationale="missed OMS twice", actor="learning")
    with pytest.raises(ProtectedChangeError):
        decide_proposal(rt, pid, True, "operator")           # not evaluated yet
    with pytest.raises(ProtectedChangeError):
        deploy_proposal(rt, pid, "operator")
    rt.db.run("UPDATE improvement_proposals SET status='EVALUATED' WHERE id=%s", (pid,))   # as if the benchmark passed
    decide_proposal(rt, pid, True, "operator")
    version = deploy_proposal(rt, pid, "operator")
    from dentrebair.agents.prompts import load_file_prompt
    base = load_file_prompt("investigator").version
    active = rt.prompts.get("investigator")
    assert active.version == version == f"v{int(base.lstrip('v')) + 1}" and active.text == new
    rollback_prompt(rt, "investigator", "operator")
    assert rt.prompts.get("investigator").version == base


def test_feedback_attribution_and_prioritisation(db, settings, policy):
    rt = make_rt(db, settings, policy)
    for _ in range(3):
        record_feedback(rt, target_type="opportunity", target_id="o1", category="MISSED_EXISTING_AUTOMATION", comment="had ERP", actor="op")
    record_feedback(rt, target_type="message", target_id="m1", category="MESSAGING", comment="too long", actor="op")
    top = failure_summary(rt)[0]
    assert top["target"] == "RESEARCH_STRATEGY:research_planner" and top["failures"] == 3


# ---------------------------------------------------------------- Excel
def test_export_has_five_sheets_and_rows(db, settings, policy):
    rt = make_rt(db, settings, policy)
    w = seed_sendable(rt)
    wb = build_workbook(rt, w["campaign_id"])
    assert wb.sheetnames == list(SHEETS)
    assert wb["Companies"].max_row == 2 and wb["Contacts"].max_row == 2 and wb["Outreach"].max_row == 2
    assert [c.value for c in wb["Companies"][1]] == SHEETS["Companies"]


def test_import_continues_existing_list_without_duplicates(db, settings, policy):
    rt = make_rt(db, settings, policy)
    cid = rt.repo.create_campaign("imp", {"industry": "food", "evidence_recency_days": 365}, "DRY_RUN", 0)
    wb = Workbook()
    ws = wb.active
    ws.title = "Companies"
    ws.append(["Company name", "Website", "Country", "Industry"])
    ws.append(["Acme Foods Pvt Ltd", "acmefoods.in", "IN", "food"])
    ws.append(["Beta Snacks", "https://www.betasnacks.in/", "IN", "food"])
    ws.append(["ACME FOODS", "https://acmefoods.in", "IN", "food"])         # same company, different spelling
    buf = io.BytesIO()
    wb.save(buf)
    stats = import_workbook(rt, cid, buf.getvalue())
    assert (stats["rows"], stats["companies_added"], stats["already_in_campaign"]) == (3, 2, 0)   # row 3 is the same company as row 1
    again = import_workbook(rt, cid, buf.getvalue())
    assert again["companies_added"] == 0 and again["already_in_campaign"] == 2


def test_import_marks_recently_investigated_company_as_duplicate(db, settings, policy):
    rt = make_rt(db, settings, policy)
    c1 = rt.repo.create_campaign("one", {"industry": "food"}, "DRY_RUN", 0)
    co, _ = rt.repo.upsert_company(name="Acme Foods", website="https://acmefoods.in")
    p1, _ = rt.repo.add_prospect(c1, co, "INVESTIGATED")
    rt.repo.save_artifact(p1, "investigation", {"summary": "done"})
    c2 = rt.repo.create_campaign("two", {"industry": "food", "evidence_recency_days": 365}, "DRY_RUN", 0)
    wb = Workbook()
    wb.active.append(["Company", "Website"])
    wb.active.append(["Acme Foods", "acmefoods.in"])
    buf = io.BytesIO()
    wb.save(buf)
    assert import_workbook(rt, c2, buf.getvalue())["duplicate_elsewhere"] == 1


def test_exported_workbook_reimports(db, settings, policy, tmp_path):
    rt = make_rt(db, settings, policy)
    w = seed_sendable(rt)
    path = tmp_path / "out.xlsx"
    build_workbook(rt, w["campaign_id"]).save(path)
    assert load_workbook(path).sheetnames == list(SHEETS)
    assert import_workbook(rt, w["campaign_id"], path)["already_in_campaign"] == 1


# ---------------------------------------------------------------- metrics
def test_every_metric_has_definition_and_computes(db, settings, policy):
    rt = make_rt(db, settings, policy)
    w = seed_sendable(rt)
    rows = compute(rt.db, w["campaign_id"])
    assert len(rows) == len(METRICS)
    for r in rows:
        assert r["numerator"] and r["denominator"] and r["source"] in ("SYSTEM", "HUMAN_VALIDATED", "MODEL_EVALUATED")
    assert compute(rt.db, None)
