"""Solution engineering for a verified opportunity (Phase 4: FR-09, CR-001 §12, D-013, D-050).

One model call (no searches) works through: question the requirement, delete unnecessary work, simplify, accelerate,
automate. It compares no change, process redesign, existing software, conventional automation and AI. Code then:
  * keeps "no change" among the options and never lets AI be recommended when a simpler option is judged sufficient
    by the solution model or the verifier (bias check); "no change" recommended rejects the opportunity;
  * keeps every capability the solution needs, marking which are Dentrebair's listed services and which are not
    (D-051: the solution is not limited to the list, and the list is not linked to proof);
  * keeps only proof that exists in the registry: case studies and guides are cited with their link and verbatim
    figures, chosen for relevance; anything else is a proposed artifact, labelled proposed (AT-36, AT-37);
  * computes the economics itself from labelled inputs (engine.economics; AT-34, AT-35).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Callable, Literal

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import economics as econ
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.capabilities import CapabilityRegistry, load_capabilities
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import OpportunityReason, OpportunityState, SolutionOption, Stage, TaskStatus, TerminationReason
from dentrebair.engine.research import _company_lines, retry_note
from dentrebair.engine.states import audit, transition_opportunity
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.engine.verification import BAD_CHECKS, load_claims
from dentrebair.persistence.db import J

WORKER = "engine_solution"
SIMPLER = [SolutionOption.NO_CHANGE, SolutionOption.PROCESS_REDESIGN, SolutionOption.EXISTING_SOFTWARE,
           SolutionOption.CONVENTIONAL_AUTOMATION]
REGISTRY_TRUST = ("case_study", "guide", "process_review")
PROPOSED_TRUST = ("sample_workflow", "feasibility_assessment", "validation_exercise", "pilot", "working_demonstration")


# ---------------------------------------------------------------- model-facing schema
class Steps(StrictModel):
    question_requirements: str = Field(max_length=600)
    unnecessary_work: list[str] = Field(default_factory=list, max_length=6)
    simplify: str = Field(max_length=600)
    accelerate: str = Field(max_length=600)
    automate: str = Field(max_length=600)


class OptionOut(StrictModel):
    kind: SolutionOption
    description: str = Field(max_length=500)
    sufficient: bool | None                       # would this alone deliver the outcome? null when unknown
    why: str = Field(max_length=400)


class TrustOut(StrictModel):
    kind: Literal["case_study", "guide", "process_review", "sample_workflow", "feasibility_assessment", "validation_exercise",
                  "pilot", "working_demonstration"]
    key: str | None = Field(default=None, max_length=80)          # registry key for case studies and guides
    description: str = Field(max_length=400)
    relevance: str = Field(max_length=300)


class SolutionOutput(StrictModel):
    opportunity_id: str = Field(max_length=64)
    current_process: str = Field(max_length=800)
    proposed_process: str = Field(max_length=800)
    eliminated_work: list[str] = Field(default_factory=list, max_length=6)
    outcome: str = Field(max_length=500)
    steps: Steps
    options: list[OptionOut] = Field(min_length=2, max_length=5)
    recommended: SolutionOption
    capabilities: list[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=4)
    human_judgment: str = Field(max_length=500)
    integrations: list[str] = Field(default_factory=list, max_length=6)
    data: list[str] = Field(default_factory=list, max_length=6)
    exceptions: list[str] = Field(default_factory=list, max_length=6)
    security: list[str] = Field(default_factory=list, max_length=6)
    dependencies: list[str] = Field(default_factory=list, max_length=6)
    validation_questions: list[str] = Field(default_factory=list, max_length=6)
    trust: list[TrustOut] = Field(default_factory=list, max_length=3)
    economics_inputs: list[econ.EconInput] = Field(default_factory=list, max_length=12)
    model_figures: econ.ModelFigures | None = None
    economic_value: str = Field(default="", max_length=500)      # E1, qualitative, cites K labels (D-056)


# ---------------------------------------------------------------- checks
def choose(out: SolutionOutput, verifier_non_ai: str) -> tuple[SolutionOption, list[dict], list[str]]:
    """Bias check: the simplest sufficient option wins over AI; "no change" is always compared."""
    notes: list[str] = []
    options = [o.to_json() for o in out.options]
    if not any(o.kind == SolutionOption.NO_CHANGE for o in out.options):
        options.insert(0, {"kind": "no_change", "description": "Keep the current process.", "sufficient": None,
                           "why": "added by code: no change is always compared"})
        notes.append("no-change option was missing; added for comparison")
    rec = out.recommended
    if rec not in {o.kind for o in out.options}:
        notes.append(f"recommended {rec.value} is not among the options compared")
    sufficient = [o.kind for o in out.options if o.sufficient and o.kind in SIMPLER]
    simplest = min(sufficient, key=SIMPLER.index) if sufficient else None
    if simplest is not None and (rec == SolutionOption.AI or SIMPLER.index(simplest) < (SIMPLER + [SolutionOption.AI]).index(rec)):
        notes.append(f"{rec.value} recommended although {simplest.value} is judged sufficient; {simplest.value} recommended")
        rec = simplest
    elif rec == SolutionOption.AI and verifier_non_ai == "sufficient":
        alt = next((k for k in reversed(SIMPLER) if k in {o.kind for o in out.options} and k != SolutionOption.NO_CHANGE), None)
        if alt is not None:
            notes.append(f"the verifier judged a non-AI alternative sufficient; {alt.value} recommended instead of AI")
            rec = alt
    return rec, options, notes


def check_capabilities(names: list[str], reg: CapabilityRegistry) -> tuple[list[dict], list[str]]:
    """D-051: nothing is dropped. A listed service is recorded under its key; anything else is kept as needed by the
    solution but marked as not a listed service, so it is never presented as an established Dentrebair service."""
    notes, kept, seen = [], [], set()
    d = reg.capability_defaults
    for name in names:
        key = reg.service(name)
        ident = key or " ".join(name.lower().split())
        if not ident or ident in seen:
            continue
        seen.add(ident)
        if key is not None:
            kept.append({"key": key, "label": reg.capabilities[key], "listed": True, "operator_confirmed": d.operator_confirmed})
        else:
            kept.append({"key": None, "label": name.strip(), "listed": False, "operator_confirmed": False})
            notes.append(f"capability {name.strip()!r} is not one of Dentrebair's listed services; kept, marked unlisted")
    if any(c["listed"] for c in kept) and not d.operator_confirmed:
        notes.append("capability prerequisites, limitations and security are not yet confirmed by the operator")
    return kept, notes


def check_trust(items: list[TrustOut], reg: CapabilityRegistry) -> tuple[list[dict], list[str]]:
    notes, kept = [], []
    for t in items:
        if t.kind in REGISTRY_TRUST:
            key = "process-review" if t.kind == "process_review" else t.key
            entry = reg.proof("case_study" if t.kind == "case_study" else "guide", key)
            if entry is None:
                notes.append(f"{t.kind} {t.key!r} does not exist in the registry; never claimed")
                continue
            kept.append({"kind": t.kind, "status": "exists", "registry": entry, "relevance": t.relevance})
        elif t.kind == "working_demonstration":
            notes.append("no working demonstration is in the registry; recorded as a proposed artifact")
            kept.append({"kind": t.kind, "status": "proposed", "description": t.description, "relevance": t.relevance})
        else:
            kept.append({"kind": t.kind, "status": "proposed", "description": t.description, "relevance": t.relevance})
    return kept, notes


def solution_task(campaign_id: str, company_id: str, opportunity_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.VERIFICATION, kind="solution",
                    objective="Engineer the solution and its economics for the verified opportunity",
                    idempotency_key=f"solution:{campaign_id}:{opportunity_id}", scope={"opportunity_id": opportunity_id})


# ---------------------------------------------------------------- the task
@dataclass
class SolutionDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    registry_loader: Callable[[], CapabilityRegistry] = load_capabilities
    on_solved: Callable[[str, str, str], dict] | None = None     # (campaign, company, opportunity) -> buyer queueing


def make_handlers(deps: SolutionDeps) -> dict[str, Handler]:
    def solution(ctx: TaskContext) -> dict[str, Any]:
        oid = ctx.task["scope"]["opportunity_id"]
        if ctx.db.one("SELECT 1 AS x FROM engine_solutions WHERE task_id=%s", (ctx.task["id"],)):
            return {"skipped": "this task already recorded its solution"}
        opp = ctx.db.one("SELECT * FROM engine_opportunities WHERE id=%s", (oid,))
        ver = ctx.db.one("SELECT * FROM engine_verifications WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        if opp["state"] != OpportunityState.CANDIDATE or ver is None or ver["verdict"] not in ("supported", "validation_first"):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS,
                           "the opportunity is not a verified candidate")
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        reg = deps.registry_loader()
        co = ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],))
        claims, _ = load_claims(ctx.db, oid)
        status = {r["id"]: r["verification"] for r in ctx.db.all("SELECT id, verification FROM engine_claims WHERE id = ANY(%s)",
                                                                  ([c.id for c in claims.values()],))}
        usable = {k: c.outreach_eligible and status.get(c.id) not in [b.value for b in BAD_CHECKS] for k, c in claims.items()}
        payload = "\n".join(_company_lines(co, ctx.db.one("SELECT current_date AS d")["d"]) + [
            f"opportunity_id: {oid}",
            f"Opportunity: {opp['title']} | process: {opp['process']} | constraint: {opp['constraint_text']} | current state: "
            f"{opp['current_state']} | desired state: {opp['desired_state']} | value hypothesis: {opp['value_hypothesis']}",
            f"Verification: {ver['verdict']}; existing solution: {ver['existing_solution']['status']}; non-AI alternative: "
            f"{ver['non_ai_alternative']['status']} ({ver['non_ai_alternative'].get('note', '')}); feasibility: "
            f"{ver['feasibility']['status']}",
            "Non-AI alternatives already noted: " + ("; ".join(opp["non_ai_alternatives"]) or "none"),
            "Claims (K labels; only usable ones may support an evidenced input):",
            *[f"{k} [{'usable' if usable[k] else 'not usable'}; {c.classification.value}] {c.text} | quotes: "
              + "; ".join(f"\"{r['quote']}\"" for r in c.refs) for k, c in claims.items()],
            reg.summary()])
        prompt = load_file_prompt(WORKER)
        res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text, sources=[],
                                    payload=payload, output_model=SolutionOutput, tier=deps.cfg.solutions.model_tier,
                                    max_tokens=deps.cfg.solutions.max_tokens, prompt_version=prompt.version)
        out: SolutionOutput = res.output
        notes = retry_note(WORKER, res)
        if out.opportunity_id != oid:
            raise StopTask(TaskStatus.FAILED, TerminationReason.INVALID_MODEL_OUTPUT,
                           f"solution echoed opportunity {out.opportunity_id!r}, expected {oid}")
        rec, options, n1 = choose(out, ver["non_ai_alternative"]["status"])
        caps, n2 = check_capabilities(out.capabilities, reg)
        trust, n3 = check_trust(out.trust, reg)
        text = {k: {"usable": usable[k], "text": " ".join([c.text] + [r["quote"] for r in c.refs])} for k, c in claims.items()}
        inputs, n4 = econ.check_inputs(out.economics_inputs, text)
        impl = deps.cfg.solutions.implementation_cost_usd
        economics = econ.compute(inputs, {s: getattr(impl, s) for s in econ.SCENARIOS} if impl else None)
        for v in economics["inputs"].values():
            if v["claim"]:
                v["claim_id"] = claims[v["claim"]].id
        n5 = econ.compare_model(economics, out.model_figures)
        n6 = econ.assign_level(economics, out.economic_value, {k: (usable[k], c.id) for k, c in claims.items()})
        notes += n1 + n2 + n3 + n4 + n5 + n6
        with ctx.db.tx() as c:
            sid = str(c.execute(
                "INSERT INTO engine_solutions(company_id, campaign_id, opportunity_id, verification_id, task_id, current_process, "
                "proposed_process, outcome, steps, options, recommended, capabilities, design, validation, trust, economics, notes, "
                "model, prompt_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (ctx.task["company_id"], ctx.task["campaign_id"], oid, ver["id"], ctx.task["id"], out.current_process,
                 out.proposed_process, out.outcome, J({**out.steps.to_json(), "eliminated_work": out.eliminated_work}), J(options),
                 rec.value, J(caps), J({"human_judgment": out.human_judgment, "integrations": out.integrations, "data": out.data,
                                        "exceptions": out.exceptions, "security": out.security, "dependencies": out.dependencies}),
                 J(out.validation_questions), J(trust), J(economics), J(notes), res.model, res.prompt_version)).fetchone()["id"])
            if rec == SolutionOption.NO_CHANGE:
                transition_opportunity(c, oid, OpportunityState.REJECTED, actor="engine:solution",
                                       reason=OpportunityReason.NO_CHANGE_NEEDED)
            audit(c, "engine:solution", "engine:solution_designed", "engine_opportunity", oid,
                  {"solution_id": sid, "recommended": rec.value, "roi": economics["roi"], "level": economics["level"]})
        result = {"solution_id": sid, "recommended": rec.value, "capabilities": [x["key"] or x["label"] for x in caps],
                  "trust": [f"{t['kind']}:{t['status']}" for t in trust], "economics": economics["roi"],
                  "economic_level": economics["level"]}
        if rec != SolutionOption.NO_CHANGE and deps.on_solved:
            result["buyer"] = deps.on_solved(str(ctx.task["campaign_id"]), str(ctx.task["company_id"]), oid)
        return result

    return {"solution": solution}


def queue_solution(db, campaign_id: str, company_id: str, opportunity_id: str) -> dict:
    tid, created = enqueue(db, solution_task(campaign_id, company_id, opportunity_id))
    return {"queued": created, "task_id": tid}

