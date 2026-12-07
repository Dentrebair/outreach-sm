"""Try a playbook on a company that has already been researched, before any real email uses it.

Reuses the stored research (no new searches), then runs the same scope design, qualification, drafting and review
code as a real run, with the chosen playbook forced. Nothing is stored as an opportunity or a message and nothing can be
sent: the result lives only in playbook_previews. Spend is capped per preview and recorded on the usage page under the
services, not against the company.
"""
from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field

from dentrebair.agents.outreach.stage import OutreachContext, write_draft
from dentrebair.agents.contacts.stage import best_contact
from dentrebair.agents.playbooks import get_version
from dentrebair.agents.qualification.stage import best_design, design_scopes
from dentrebair.orchestrator.budget import Budget
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.research import InvestigationReport, ProcessModel
from dentrebair.telemetry.tracing import span

PLACEHOLDER = {"id": None, "full_name": "Alex Sample", "role": "Head of Operations", "country": None,
               "relevance": "sample recipient for a preview (no contact found yet)"}


class PreviewError(Exception):
    pass


@dataclass
class PreviewBudget(Budget):
    """Caps one preview in memory; it does not touch the company's or campaign's research budget."""
    spent: dict = field(default_factory=dict)

    def _used(self, kind: str) -> float:
        return float(self.spent.get(kind, 0.0))

    def charge(self, kind: str, amount: float, detail: str | None = None) -> None:
        self.spent[kind] = self.spent.get(kind, 0.0) + float(amount)


def previewable_companies(rt, limit: int = 200) -> list[dict]:
    """Companies whose research reconstructed at least one process, most recent first."""
    rows = rt.db.all(
        "SELECT * FROM (SELECT DISTINCT ON (p.id) p.id, co.name AS company, p.state, c.name AS campaign, a.created_at AS researched_at, "
        "  jsonb_array_length(a.payload->'process_ids') AS processes "
        "  FROM prospects p JOIN companies co ON co.id=p.company_id JOIN campaigns c ON c.id=p.campaign_id "
        "  JOIN artifacts a ON a.prospect_id=p.id AND a.kind='research_round' WHERE c.name NOT LIKE 'bench:%%' "
        "  ORDER BY p.id, a.version DESC) x WHERE processes > 0 ORDER BY researched_at DESC LIMIT %s", (limit,))
    return rows


def start(rt, playbook_version_id: str, prospect_id: str, actor: str) -> str:
    if get_version(rt.db, playbook_version_id) is None:
        raise PreviewError("playbook version not found")
    rnd = rt.repo.latest_artifact(str(prospect_id), "research_round")
    if not rnd or not rnd["payload"].get("process_ids"):
        raise PreviewError("that company has no completed research to preview against")
    row = rt.db.one("INSERT INTO playbook_previews(playbook_version_id, prospect_id, status, created_by) VALUES (%s,%s,'RUNNING',%s) "
                    "RETURNING id", (playbook_version_id, prospect_id, actor))
    rt.repo.audit(actor, "playbook:preview", "playbook_version", str(playbook_version_id), {"prospect_id": str(prospect_id)})
    return str(row["id"])


def run(rt, preview_id: str) -> None:
    """Runs one preview to completion and stores the result or the error. Never raises."""
    row = rt.db.one("SELECT * FROM playbook_previews WHERE id=%s", (preview_id,))
    budget = PreviewBudget(db=rt.db, campaign_id=None, prospect_id=None, scope="preview",
                           limits={"cost_usd": float(rt.policy.get("playbooks.preview_max_cost_usd", 0.6))},
                           duration_limit_s=float(rt.policy.get("playbooks.preview_max_seconds", 600)))
    try:
        with span("playbook.preview", "CHAIN", preview_id=preview_id):
            result = _run(rt, str(row["playbook_version_id"]), str(row["prospect_id"]), budget)
        rt.db.run("UPDATE playbook_previews SET status='DONE', result=%s::jsonb, cost_usd=%s, finished_at=now() WHERE id=%s",
                  (_json(result), budget.used("cost_usd"), preview_id))
    except Exception as exc:     # shown on the playbook page
        rt.db.run("UPDATE playbook_previews SET status='FAILED', error=%s, cost_usd=%s, finished_at=now() WHERE id=%s",
                  (f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"[:4000], budget.used("cost_usd"), preview_id))


def _json(obj) -> str:
    return json.dumps(obj, default=str)


def _run(rt, version_id: str, prospect_id: str, budget: Budget) -> dict:
    pb = get_version(rt.db, version_id)
    p = rt.repo.get_prospect(prospect_id)
    params = CampaignParams(**rt.repo.get_campaign(str(p["campaign_id"]))["params"])
    rnd = rt.repo.latest_artifact(prospect_id, "research_round")
    if not rnd or not rnd["payload"].get("process_ids"):
        raise PreviewError("no reconstructed process for this company")
    inv = rt.repo.get_artifact(rnd["payload"]["investigation_id"])["payload"]
    report = InvestigationReport.model_validate(inv)
    processes = [ProcessModel.model_validate(rt.repo.get_artifact(i)["payload"]) for i in rnd["payload"]["process_ids"]]

    designs, notes = design_scopes(rt, p, params, report, processes, budget, playbook=pb)
    best = best_design(designs)
    out = {"playbook": pb.label, "company": p["company_name"], "notes": notes, "designs": [
        {"challenge_ref": d.pm.challenge_ref, "challenge": next((c.statement for c in report.challenges if c.ref == d.pm.challenge_ref), ""),
         "variant": d.variant, "decision": d.result.decision.value, "scope_conservative": d.result.scope.conservative_pct,
         "scope_central": d.result.scope.central_pct, "priority": d.result.priority, "chosen": d is best,
         "components": [{"name": c.name, "description": c.description, "activities": c.activity_refs} for c in d.solution.automation],
         "reasons": d.result.reasons[:6]}
        for d in designs]}
    if best is None:
        out["email"] = None
        return out

    opp = {"id": None, "challenge_ref": best.pm.challenge_ref, "decision": best.result.decision.value,
           "scope_conservative": best.result.scope.conservative_pct, "playbook_version_id": pb.id}
    ctx = OutreachContext(rt, p, opp, parts={"process": best.pm.model_dump(mode="json"), "solution": best.solution.model_dump(mode="json"),
                                             "qualification": best.result.model_dump(mode="json"), "investigation": inv, "playbook": pb})
    contact = best_contact(rt, str(p["company_id"]))
    if contact is None:
        known = rt.repo.contacts_for_company(str(p["company_id"]))
        contact = known[0] if known else dict(PLACEHOLDER)
    mailbox = rt.db.one("SELECT display_name FROM mailboxes WHERE status='ACTIVE' ORDER BY address LIMIT 1") or {}
    sender = mailbox.get("display_name") or rt.settings.sender_company_name
    draft, verdict, attempt = write_draft(rt, ctx, contact, None, sender, budget, recipient_checks=False)
    ev = verdict.llm_evaluation or {}
    out["recipient"] = {"name": contact["full_name"], "role": contact.get("role"), "sample": contact.get("id") is None}
    out["email"] = {"subject": draft.subject, "body": draft.body, "passed": verdict.passed, "attempts": attempt + 1,
                    "word_count": verdict.word_count, "failed": verdict.failed_dimensions,
                    "violations": [f"{v.rule}: {v.detail}" for v in verdict.deterministic_violations],
                    "scores": {k: v.get("score") for k, v in ev.items() if isinstance(v, dict) and "score" in v},
                    "review_notes": (ev.get("revision_instructions") or [])[:5]}
    return out
