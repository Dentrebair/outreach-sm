"""Orchestrator: drives prospects through stages 1-5 with checkpoints, budgets and bounded retries.

Each stage reads its inputs from persisted artifacts and writes its outputs before the state
transition, so a crash or pause resumes from the last completed stage without repeating it.
Sending (stage 6) is not done here: it belongs to the execution service.
"""
from __future__ import annotations

import os
import socket
import traceback
from typing import Callable

from dentrebair.agents.contacts.stage import research_contacts
from dentrebair.agents.discovery.stage import discover
from dentrebair.agents.investigation.stage import investigate, prospect_budget
from dentrebair.agents.llm import WorkerFailed
from dentrebair.agents.outreach.stage import draft_outreach
from dentrebair.agents.playbooks import get_version
from dentrebair.agents.qualification.stage import best_design, design_scopes, persist_qualification
from dentrebair.orchestrator.budget import BudgetExceeded
from dentrebair.orchestrator.state import S, recover_stale_leases, transition
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.research import InvestigationReport, ProcessModel
from dentrebair.schemas.solution import Decision
from dentrebair.telemetry.tracing import correlation, span

DECISION_STATE = {Decision.QUALIFIED: S.QUALIFIED, Decision.ALGORITHM_ONLY: S.ALGORITHM_ONLY,
                  Decision.REVIEW_REQUIRED: S.REVIEW_REQUIRED, Decision.REJECT: S.REJECTED}
RUNNABLE = [S.VERIFIED.value, S.INVESTIGATED.value, S.QUALIFIED.value, S.CONTACTS_READY.value]


class CampaignHalted(Exception):
    pass


class Orchestrator:
    def __init__(self, rt, owner: str | None = None):
        self.rt = rt
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}"

    # ------------------------------------------------------------------ campaign
    def _guard(self, campaign_id: str) -> dict:
        c = self.rt.repo.get_campaign(campaign_id)
        if c is None:
            raise CampaignHalted("campaign not found")
        if self.rt.repo.emergency_stopped():
            raise CampaignHalted("emergency stop active")
        if c["status"] != "RUNNING":
            raise CampaignHalted(f"campaign is {c['status']}")
        return c

    def run_campaign(self, campaign_id: str, *, discover_companies: bool = True, max_prospects: int | None = None) -> dict:
        summary: dict = {"discovery": None, "processed": 0, "halted": None}
        recover_stale_leases(self.rt.db)
        try:
            campaign = self._guard(campaign_id)
            if self.rt.llm is None:
                raise CampaignHalted("no model gateway configured (set OPENROUTER_API_KEY); nothing was processed")
            params = CampaignParams(**campaign["params"])
            with correlation(campaign_id=campaign_id), span("campaign.run", "AGENT", campaign_name=campaign["name"]):
                try:
                    search = discover_companies and params.discover_new_companies and \
                        bool(self.rt.policy.get("sourcing.company_search", False))       # D-088: off; lists are uploaded
                    summary["discovery"] = discover(self.rt, campaign, search=search)
                except BudgetExceeded as exc:
                    summary["discovery"] = {"budget_exhausted": str(exc)}
                except WorkerFailed as exc:
                    summary["discovery"] = {"failed": str(exc)}
                self._export(campaign_id)
                limit = max_prospects or params.prospect_count
                while summary["processed"] < limit:
                    self._guard(campaign_id)
                    ids = self.rt.repo.claim_prospects(campaign_id, RUNNABLE, self.owner, 1)
                    if not ids:
                        break
                    self.process_prospect(ids[0], params)
                    summary["processed"] += 1
                self._export(campaign_id)
        except CampaignHalted as exc:
            summary["halted"] = str(exc)
        return summary

    def _export(self, campaign_id: str) -> None:
        from dentrebair.persistence.excel import export_workbook
        try:
            export_workbook(self.rt, campaign_id)
        except Exception:
            pass   # export is a convenience copy; PostgreSQL is authoritative

    # ------------------------------------------------------------------ prospect
    def process_prospect(self, prospect_id: str, params: CampaignParams | None = None) -> S:
        p = self.rt.repo.get_prospect(prospect_id)
        params = params or CampaignParams(**self.rt.repo.get_campaign(str(p["campaign_id"]))["params"])
        stages: dict[S, tuple[str, S, Callable]] = {
            S.VERIFIED: ("investigation", S.INVESTIGATING, self._investigate),
            S.INVESTIGATED: ("qualification", S.QUALIFYING, self._qualify),
            S.QUALIFIED: ("contacts", S.CONTACT_RESEARCH, self._contacts),
            S.CONTACTS_READY: ("outreach", S.DRAFTING, self._draft),
        }
        try:
            with correlation(campaign_id=str(p["campaign_id"]), prospect_id=prospect_id), \
                    span("prospect.process", "AGENT", company=p["company_name"]):
                while True:
                    p = self.rt.repo.get_prospect(prospect_id)
                    state = S(p["state"])
                    if state not in stages:
                        return state
                    self._guard(str(p["campaign_id"]))
                    name, in_progress, fn = stages[state]
                    self._run_stage(p, params, name, state, in_progress, fn)
        except _StopProspect:
            return S(self.rt.repo.get_prospect(prospect_id)["state"])
        finally:
            self.rt.repo.release(prospect_id)

    def _run_stage(self, p: dict, params: CampaignParams, name: str, entry: S, in_progress: S, fn: Callable) -> None:
        pid = str(p["id"])
        attempt = 1 + int(self.rt.db.one("SELECT COUNT(*) AS n FROM workflow_runs WHERE prospect_id=%s AND stage=%s AND status='FAILED'",
                                          (pid, name))["n"])
        run = self.rt.db.one("INSERT INTO workflow_runs(campaign_id, prospect_id, stage, status, attempt) VALUES (%s,%s,%s,'RUNNING',%s) RETURNING id",
                             (p["campaign_id"], pid, name, attempt))
        run_id = str(run["id"])
        transition(self.rt.db, pid, in_progress, reason=f"{name} started (attempt {attempt})", actor="orchestrator", expect=entry)
        budget = prospect_budget(self.rt, p, params)
        status, error = "SUCCEEDED", None
        with correlation(stage=name, workflow_run_id=run_id), span(f"stage.{name}", "CHAIN", attempt=attempt) as sp:
            self.rt.db.run("UPDATE workflow_runs SET trace_id=%s WHERE id=%s", (format(sp.get_span_context().trace_id, "032x"), run_id))
            try:
                dst, reason = fn(p, params, budget)
                transition(self.rt.db, pid, dst, reason=reason, actor="orchestrator", expect=in_progress)
                sp.set_attribute("dentrebair.outcome_state", dst.value)
            except BudgetExceeded as exc:
                status, error = "BUDGET_EXHAUSTED", str(exc)
                transition(self.rt.db, pid, S.BUDGET_EXHAUSTED, reason=str(exc), actor="orchestrator")
            except CampaignHalted:
                status, error = "ABORTED", "campaign halted"
                transition(self.rt.db, pid, entry, reason="campaign halted mid-stage; will resume from checkpoint",
                           actor="orchestrator")
                raise
            except Exception as exc:   # WorkerFailed, provider errors, bugs
                status, error = "FAILED", f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=4)}"
                max_retries = int(self.rt.policy.get("budgets.retries", 2))
                if attempt <= max_retries:
                    transition(self.rt.db, pid, entry, reason=f"{name} failed (attempt {attempt}); will retry: {exc}"[:500],
                               actor="orchestrator")
                else:
                    transition(self.rt.db, pid, S.FAILED, reason=f"{name} failed after {attempt} attempt(s): {exc}"[:500],
                               actor="orchestrator")
            finally:
                self.rt.db.run("UPDATE workflow_runs SET status=%s, error=%s, finished_at=now() WHERE id=%s", (status, error, run_id))
        if status != "SUCCEEDED":
            raise _StopProspect(status)

    # ------------------------------------------------------------------ stages
    def _investigate(self, p: dict, params: CampaignParams, budget) -> tuple[S, str]:
        report, processes, reason = investigate(self.rt, p, params, budget)
        pid = str(p["id"])
        inv_id = self.rt.repo.save_artifact(pid, "investigation", report) if report else None
        proc_ids = [self.rt.repo.save_artifact(pid, f"process:{pm.challenge_ref}", pm) for pm in processes]
        self.rt.repo.save_artifact(pid, "research_round", {"investigation_id": inv_id, "process_ids": proc_ids, "reason": reason})
        if inv_id:
            for proc_id in proc_ids:
                self.rt.repo.link("artifact", proc_id, "artifact", inv_id)
        if not processes:
            self.rt.repo.save_artifact(pid, "rejection", {"stage": "investigation", "reason": reason})
            return S.REJECTED, reason
        return S.INVESTIGATED, reason

    def _qualify(self, p: dict, params: CampaignParams, budget) -> tuple[S, str]:
        pid = str(p["id"])
        rnd = self.rt.repo.latest_artifact(pid, "research_round")["payload"]
        report = InvestigationReport.model_validate(self.rt.repo.get_artifact(rnd["investigation_id"])["payload"])
        self.rt.repo.invalidate_opportunities(pid, "superseded by new qualification round")
        playbook = get_version(self.rt.db, p.get("playbook_version_id"))
        proc_ids = list(rnd["process_ids"])
        processes = [ProcessModel.model_validate(self.rt.repo.get_artifact(i)["payload"]) for i in proc_ids]
        designs, notes = design_scopes(self.rt, p, params, report, processes, budget, playbook)
        reasons = []
        for d in designs:
            persist_qualification(self.rt, p, d.pm, proc_ids[d.process_index], d.solution, d.result, variant=d.variant,
                                  playbook_version_id=playbook.id if playbook else None)
            tag = d.pm.challenge_ref + ("" if d.variant == "primary" else f" ({d.variant})")
            reasons.append(f"{tag}: {d.result.decision.value} - {'; '.join(d.result.reasons)[:400]}")
        best = best_design(designs)
        self.rt.repo.set_priority(pid, best.result.priority if best else None)
        if playbook:
            reasons.insert(0, f"playbook {playbook.label}")
        return DECISION_STATE[best.result.decision if best else Decision.REJECT], " | ".join(reasons + notes)

    def _contacts(self, p: dict, params: CampaignParams, budget) -> tuple[S, str]:
        opp = self.rt.repo.best_qualified_opportunity(str(p["id"]))
        if opp is None:
            raise WorkerFailed("no qualified opportunity found for contact research")
        found, eligible, pending, reason = research_contacts(self.rt, p, opp, budget)
        if eligible:
            return S.CONTACTS_READY, reason
        return (S.AWAITING_ENRICHMENT if pending else S.NO_ELIGIBLE_CONTACT), reason

    def _draft(self, p: dict, params: CampaignParams, budget) -> tuple[S, str]:
        opp = self.rt.repo.best_qualified_opportunity(str(p["id"]))
        mid, passed, reason = draft_outreach(self.rt, p, opp, budget)
        if mid is None:
            return S.NO_ELIGIBLE_CONTACT, reason
        return (S.AWAITING_APPROVAL if passed else S.DRAFT_NEEDS_OPERATOR), f"message {mid}: {reason}"


class _StopProspect(Exception):
    pass

