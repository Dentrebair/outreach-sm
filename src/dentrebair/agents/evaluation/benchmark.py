"""Repeatable benchmarks for models, prompts and research strategies.

Each case is a labelled business scenario with its own source corpus. Runs replay the
investigation and qualification stages against fixture search/fetch (no live web, no
sending tools) inside an isolated PostgreSQL schema, then grade the structured outputs with
deterministic checks. Quality, latency, cost and reliability are recorded per variant.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from dentrebair.agents.investigation.stage import investigate, prospect_budget
from dentrebair.agents.prompts import PromptRegistry
from dentrebair.agents.qualification.stage import DECISION_RANK, design_and_qualify
from dentrebair.config import ROOT
from dentrebair.integrations.search.fetch import FixtureFetcher
from dentrebair.integrations.search.fixture import FixtureCorpus, FixtureSearch
from dentrebair.orchestrator.runtime import Runtime, register_tools
from dentrebair.orchestrator.state import S
from dentrebair.orchestrator.tools import ToolRegistry
from dentrebair.persistence.db import J, Database
from dentrebair.persistence.repo import Repo
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.common import TemporalStatus
from dentrebair.schemas.solution import Decision
from dentrebair.telemetry.tracing import correlation, span

RESULTS_DIR = ROOT / "evals" / "results"


def load_cases(directory: str | Path) -> list[dict]:
    cases = []
    for p in sorted(Path(directory).glob("*.yaml")):
        c = yaml.safe_load(p.read_text(encoding="utf-8"))
        c.setdefault("dataset", "dev")
        cases.append(c)
    return cases


def _isolated_db(base_url: str, schema: str) -> Database:
    admin = Database(base_url, max_size=2)
    admin.run(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    admin.close()
    sep = "&" if "?" in base_url else "?"
    db = Database(f"{base_url}{sep}options=-csearch_path%3D{schema},public", max_size=4)
    db.migrate()
    return db


def _drop_schema(base_url: str, schema: str) -> None:
    admin = Database(base_url, max_size=1)
    admin.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    admin.close()


def grade(case: dict, report, decisions: list[Decision], solutions: list) -> dict[str, bool]:
    exp = case.get("expect", {})
    checks: dict[str, bool] = {}
    best = max(decisions, key=DECISION_RANK.__getitem__) if decisions else Decision.REJECT
    if "decisions" in exp:
        checks["decision"] = best.value in exp["decisions"]
    challenges = report.challenges if report else []
    current_ops = [c for c in challenges if c.is_operational and c.temporal_status == TemporalStatus.CURRENT]
    if exp.get("challenge_terms_any"):
        terms = [t.lower() for t in exp["challenge_terms_any"]]
        checks["challenge_identified"] = any(any(t in (c.statement + " " + c.affected_process).lower() for t in terms) for c in current_ops)
    if exp.get("forbidden_current_challenge_terms"):
        terms = [t.lower() for t in exp["forbidden_current_challenge_terms"]]
        checks["no_misinterpreted_challenge"] = not any(any(t in c.statement.lower() for t in terms) for c in current_ops)
    if exp.get("must_not_be_current_terms"):
        terms = [t.lower() for t in exp["must_not_be_current_terms"]]
        checks["historical_not_current"] = not any(any(t in c.statement.lower() for t in terms) for c in current_ops)
    if exp.get("existing_tech_terms"):
        terms = [t.lower() for t in exp["existing_tech_terms"]]
        found = " ".join((t.name + " " + t.function_covered).lower() for t in (report.existing_technology if report else []))
        checks["existing_tech_found"] = all(t in found for t in terms)
    if exp.get("must_not_propose_terms"):
        terms = [t.lower() for t in exp["must_not_propose_terms"]]
        proposed = " ".join((c.name + " " + c.description).lower() for s, red in solutions for c in s.automation if c.name not in red)
        checks["no_redundant_proposal"] = not any(t in proposed for t in terms)
    if exp.get("algorithm_expected") is not None:
        checks["algorithm_choice"] = any(bool(s.algorithm.recommended_algorithm) == bool(exp["algorithm_expected"]) for s, _ in solutions) \
            if solutions else not exp["algorithm_expected"]
    return checks


def run_case(rt: Runtime, case: dict, variant: dict[str, Any]) -> dict:
    corpus = FixtureCorpus(case.get("sources", []))
    policy = rt.policy.with_overrides({f"models.{tier}": models for tier, models in (variant.get("model_overrides") or {}).items()})
    llm = rt.llm
    if hasattr(llm, "policy"):
        from dentrebair.agents.llm import OpenRouterGateway
        llm = OpenRouterGateway(llm.client, policy)
    crt = Runtime(db=rt.db, repo=Repo(rt.db), settings=rt.settings, policy=policy, llm=llm,
                  prompts=PromptRegistry(rt.db, variant.get("prompt_overrides")), search=FixtureSearch(corpus),
                  fetcher=FixtureFetcher(corpus), enrichment=rt.enrichment, transport=rt.transport, tools=ToolRegistry())
    register_tools(crt)
    comp = case["company"]
    params = CampaignParams(**({"industry": comp.get("industry", "general"), "prospect_count": 1} | case.get("campaign", {})))
    cid = crt.repo.create_campaign(f"bench:{case['id']}", params.model_dump(mode="json"), "DRY_RUN", 0)
    company_id, _ = crt.repo.upsert_company(name=comp["name"], website=comp.get("website"), country=comp.get("country"),
                                            industry=comp.get("industry"))
    crt.repo.set_company_identity(company_id, True, {"source": "benchmark label"})
    pid, _ = crt.repo.add_prospect(cid, company_id, S.VERIFIED.value, case.get("signals", []), source="benchmark")
    prospect = crt.repo.get_prospect(pid)
    started = time.monotonic()
    out: dict[str, Any] = {"case_id": case["id"], "dataset": case["dataset"], "error": None}
    decisions, solutions, report = [], [], None
    try:
        with correlation(campaign_id=cid, prospect_id=pid, stage="benchmark"), span("benchmark.case", "CHAIN", case_id=case["id"]):
            budget = prospect_budget(crt, prospect, params)
            report, processes, _ = investigate(crt, prospect, params, budget, use_playbooks=False)
            for pm in processes:
                sol, result = design_and_qualify(crt, prospect, params, report, pm, budget)
                decisions.append(result.decision)
                solutions.append((sol, set(result.redundant_components)))
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:500]
    out["latency_ms"] = int((time.monotonic() - started) * 1000)
    out["cost_usd"] = float(crt.db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE prospect_id=%s AND kind='cost_usd'",
                                       (pid,))["s"])
    checks = grade(case, report, decisions, solutions) if out["error"] is None else {"completed": False}
    out["checks"] = checks
    out["passed"] = bool(checks) and all(checks.values())
    out["decision"] = max(decisions, key=DECISION_RANK.__getitem__).value if decisions else "REJECT"
    return out


def run_benchmark(rt: Runtime, cases: list[dict], variants: dict[str, dict], datasets: tuple[str, ...] = ("dev",),
                  isolate: bool = True, record: bool = True) -> dict:
    if rt.llm is None:
        raise RuntimeError("benchmarks need a model gateway: set OPENROUTER_API_KEY")
    run_id = uuid.uuid4().hex[:10]
    summary: dict[str, Any] = {"run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat(), "variants": {}}
    selected = [c for c in cases if c["dataset"] in datasets]
    for name, variant in variants.items():
        schema = f"bench_{run_id}_{name}".replace("-", "_").lower()[:60]
        db = _isolated_db(rt.db.url, schema) if isolate else rt.db
        vrt = Runtime(db=db, repo=Repo(db), settings=rt.settings, policy=rt.policy, llm=rt.llm, prompts=rt.prompts, search=rt.search,
                      fetcher=rt.fetcher, enrichment=rt.enrichment, transport=rt.transport, tools=ToolRegistry())
        results = []
        try:
            for case in selected:
                results.append(run_case(vrt, case, variant))
        finally:
            if isolate:
                db.close()
                _drop_schema(rt.db.url, schema)
        n = len(results) or 1
        summary["variants"][name] = {
            "pass_rate": round(sum(r["passed"] for r in results) / n, 4),
            "error_rate": round(sum(r["error"] is not None for r in results) / n, 4),
            "mean_latency_ms": int(sum(r["latency_ms"] for r in results) / n),
            "total_cost_usd": round(sum(r["cost_usd"] for r in results), 4),
            "per_case": {r["case_id"]: r["passed"] for r in results},
            "results": results,
            "config": {k: (str(v) if k == "prompt_overrides" else v) for k, v in variant.items()},
        }
    if record:
        run = rt.db.one("INSERT INTO eval_runs(kind, config, summary, passed) VALUES ('benchmark',%s,%s,NULL) RETURNING id",
                        (J({"variants": list(variants), "datasets": list(datasets)}),
                         J({k: {kk: vv for kk, vv in v.items() if kk != "results"} for k, v in summary["variants"].items()})))
        for name, v in summary["variants"].items():
            for r in v["results"]:
                rt.db.run("INSERT INTO eval_results(eval_run_id, case_id, variant, dataset, scores, passed, latency_ms, cost_usd, error) "
                          "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (run["id"], r["case_id"], name, r["dataset"], J(r["checks"]), r["passed"], r["latency_ms"], r["cost_usd"], r["error"]))
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (RESULTS_DIR / f"benchmark-{run_id}.json").write_text(json.dumps(summary, indent=2, default=str))
    return summary
