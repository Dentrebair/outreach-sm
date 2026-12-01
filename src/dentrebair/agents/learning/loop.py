"""Controlled learning loop: OBSERVE -> IDENTIFY FAILURE -> PROPOSE -> EVALUATE -> APPROVE -> DEPLOY.

* Proposals touching protected configuration are blocked deterministically.
* Prompt proposals are blocked if the new text tries to weaken controls.
* Evaluation compares the candidate against the active baseline on the dev dataset; the held-out
  set is only used for the final regression check and is never shown to the proposer.
* Deployment requires a passing evaluation and an operator approval.
"""
from __future__ import annotations

import hashlib
from collections import Counter

from pydantic import BaseModel, Field

from dentrebair.agents.base import run_worker
from dentrebair.agents.learning.attribution import attribute
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.persistence.db import J
from dentrebair.policies.protected import prompt_weakens_controls, touches_protected


class ProposalDraft(BaseModel):
    target_type: str = Field(description="PROMPT | RESEARCH_STRATEGY | SOURCE_PRIORITY | MODEL_ROUTING | CONFIG")
    target_key: str = Field(description="worker name for PROMPT; dotted config key otherwise")
    change_summary: str
    new_prompt_text: str | None = Field(default=None, description="Full replacement prompt when target_type is PROMPT")
    config_value: dict | None = None
    rationale: str
    expected_effect: str


class ProtectedChangeError(Exception):
    pass


def record_feedback(rt, *, target_type: str, target_id: str, category: str, comment: str | None, actor: str,
                    marked_points: list[str] | None = None) -> str:
    att = attribute(category, marked_points)
    return rt.repo.add_feedback(target_type=target_type, target_id=target_id, category=category, label=None, comment=comment,
                                actor=actor, human_validated=True, attributed_stage=att.stage if att else None,
                                attribution=att.as_dict() if att else None)


def failure_summary(rt, limit: int = 300) -> list[dict]:
    """Prioritise improvement targets by frequency x downstream impact."""
    rows = rt.db.all("SELECT attribution FROM feedback WHERE human_validated AND attribution IS NOT NULL ORDER BY created_at DESC LIMIT %s",
                     (limit,))
    counts: Counter = Counter()
    impact: dict[str, int] = {}
    for r in rows:
        a = r["attribution"]
        counts[a["improvement_target"]] += 1
        impact[a["improvement_target"]] = max(impact.get(a["improvement_target"], 0), len(a["chain"]))
    return sorted(({"target": t, "failures": n, "downstream_impact": impact[t], "score": n * impact[t]} for t, n in counts.items()),
                  key=lambda x: -x["score"])


def create_proposal(rt, *, target_type: str, target_key: str, proposed_change: dict, rationale: str, actor: str,
                    feedback_ids: list[str] | None = None) -> str:
    blocked = touches_protected(target_type, target_key, rt.policy)
    weak = prompt_weakens_controls(proposed_change.get("new_prompt_text") or "") if target_type == "PROMPT" else None
    status = "BLOCKED_PROTECTED" if (blocked or weak) else "PROPOSED"
    if blocked:
        rationale = f"[blocked: touches protected key {blocked}] {rationale}"
    if weak:
        rationale = f"[blocked: prompt text weakens controls ('{weak}')] {rationale}"
    row = rt.db.one("INSERT INTO improvement_proposals(target_type, target_key, proposed_change, rationale, failure_feedback_ids, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id", (target_type, target_key, J(proposed_change), rationale, J(feedback_ids or []), status))
    rt.repo.audit(actor, "proposal:create", "proposal", str(row["id"]), {"status": status})
    return str(row["id"])


def propose_from_feedback(rt, actor: str = "learning") -> str | None:
    """Ask the failure analyst for one improvement targeting the highest-priority failure cluster."""
    summary = failure_summary(rt)
    if not summary:
        return None
    top = summary[0]
    target = top["target"]
    fb = rt.db.all("SELECT id, category, comment, attribution FROM feedback WHERE human_validated AND attribution->>'improvement_target'=%s "
                   "ORDER BY created_at DESC LIMIT 15", (target,))
    current = ""
    if target.startswith("PROMPT:"):
        current = rt.prompts.get(target.split(":", 1)[1]).text
    payload = (f"Improvement target: {target}\nFailure count: {top['failures']}\nCorrections:\n"
               + "\n".join(f"- [{f['category']}] {(f['comment'] or '')[:400]}" for f in fb)
               + (f"\n\nCurrent prompt:\n{current}" if current else ""))
    draft = run_worker(rt, "failure_analyst", payload, ProposalDraft, None).output
    change = {"summary": draft.change_summary, "new_prompt_text": draft.new_prompt_text, "config_value": draft.config_value,
              "expected_effect": draft.expected_effect}
    return create_proposal(rt, target_type=draft.target_type, target_key=draft.target_key, proposed_change=change,
                           rationale=draft.rationale, actor=actor, feedback_ids=[str(f["id"]) for f in fb])


def evaluate_proposal(rt, proposal_id: str, case_dir: str = "evals/cases", actor: str = "learning") -> dict:
    """Benchmark candidate vs active baseline on dev cases, then the held-out set. Needs a live LLM gateway."""
    from dentrebair.agents.evaluation.benchmark import run_benchmark, load_cases

    prop = rt.db.one("SELECT * FROM improvement_proposals WHERE id=%s", (proposal_id,))
    if prop["status"] not in ("PROPOSED", "EVAL_FAILED"):
        raise ProtectedChangeError(f"proposal is {prop['status']}")
    if prop["target_type"] != "PROMPT":
        raise ProtectedChangeError("only PROMPT proposals have an automated evaluation path; evaluate others manually")
    worker = prop["target_key"]
    from dentrebair.agents.prompts import Prompt
    candidate = Prompt(worker, f"cand-{proposal_id[:8]}", prop["proposed_change"]["new_prompt_text"])
    cases = load_cases(case_dir)
    base = run_benchmark(rt, cases, variants={"baseline": {}}, datasets=("dev", "heldout"))
    cand = run_benchmark(rt, cases, variants={"candidate": {"prompt_overrides": {worker: candidate}}}, datasets=("dev", "heldout"))
    b, c = base["variants"]["baseline"], cand["variants"]["candidate"]
    regressions = [cid for cid, ok in b["per_case"].items() if ok and not c["per_case"].get(cid, False)]
    passed = not regressions and c["pass_rate"] >= b["pass_rate"]
    run = rt.db.one("INSERT INTO eval_runs(kind, config, summary, passed) VALUES ('proposal_eval',%s,%s,%s) RETURNING id",
                    (J({"proposal_id": proposal_id}), J({"baseline": b, "candidate": c, "regressions": regressions}), passed))
    rt.db.run("UPDATE improvement_proposals SET status=%s, eval_run_id=%s, updated_at=now() WHERE id=%s",
              ("EVALUATED" if passed else "EVAL_FAILED", run["id"], proposal_id))
    rt.repo.audit(actor, "proposal:evaluate", "proposal", proposal_id, {"passed": passed, "regressions": regressions})
    return {"passed": passed, "regressions": regressions, "baseline_pass_rate": b["pass_rate"], "candidate_pass_rate": c["pass_rate"]}


def decide_proposal(rt, proposal_id: str, approve: bool, actor: str) -> None:
    prop = rt.db.one("SELECT * FROM improvement_proposals WHERE id=%s", (proposal_id,))
    if approve and prop["status"] != "EVALUATED":
        raise ProtectedChangeError("only proposals that passed evaluation can be approved")
    rt.db.run("UPDATE improvement_proposals SET status=%s, decided_by=%s, updated_at=now() WHERE id=%s",
              ("APPROVED" if approve else "REJECTED", actor, proposal_id))
    rt.repo.audit(actor, "proposal:approve" if approve else "proposal:reject", "proposal", proposal_id)


def deploy_proposal(rt, proposal_id: str, actor: str) -> str:
    prop = rt.db.one("SELECT * FROM improvement_proposals WHERE id=%s", (proposal_id,))
    if prop["status"] != "APPROVED":
        raise ProtectedChangeError("proposal must be evaluated and approved before deployment")
    if touches_protected(prop["target_type"], prop["target_key"], rt.policy):
        raise ProtectedChangeError("protected configuration cannot be changed by the learning loop")
    if prop["target_type"] != "PROMPT":
        raise ProtectedChangeError("non-prompt changes are deployed by editing config/ under version control")
    worker, text = prop["target_key"], prop["proposed_change"]["new_prompt_text"]
    if prompt_weakens_controls(text):
        raise ProtectedChangeError("prompt text weakens controls")
    current = rt.prompts.get(worker)
    existing = [r["version"] for r in rt.db.all("SELECT version FROM prompt_versions WHERE worker=%s", (worker,))]
    nums = [int(v.lstrip("v")) for v in existing + [current.version] if v.lstrip("v").isdigit()] or [1]
    version = f"v{max(nums) + 1}"
    with rt.db.tx() as c:
        if not c.execute("SELECT 1 FROM prompt_versions WHERE worker=%s AND version=%s", (worker, current.version)).fetchone():
            c.execute("INSERT INTO prompt_versions(worker, version, content, sha256, status, created_by) VALUES (%s,%s,%s,%s,'RETIRED','baseline')",
                      (worker, current.version, current.text, current.sha256))
        c.execute("UPDATE prompt_versions SET status='RETIRED' WHERE worker=%s AND status='ACTIVE'", (worker,))
        c.execute("INSERT INTO prompt_versions(worker, version, content, sha256, status, created_by) VALUES (%s,%s,%s,%s,'ACTIVE',%s)",
                  (worker, version, text, hashlib.sha256(text.encode()).hexdigest(), actor))
        c.execute("UPDATE improvement_proposals SET status='DEPLOYED', updated_at=now() WHERE id=%s", (proposal_id,))
    rt.repo.audit(actor, "proposal:deploy", "proposal", proposal_id, {"worker": worker, "version": version})
    return version


def rollback_prompt(rt, worker: str, actor: str) -> None:
    """Return to the file baseline by retiring DB versions."""
    rt.db.run("UPDATE prompt_versions SET status='RETIRED' WHERE worker=%s AND status='ACTIVE'", (worker,))
    rt.repo.audit(actor, "prompt:rollback", "prompt", worker, {"to": load_file_prompt(worker).version})
