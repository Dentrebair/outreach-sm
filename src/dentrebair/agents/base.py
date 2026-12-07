"""Shared helpers for LLM workers: prompt assembly, evidence packs, reference validation."""
from __future__ import annotations

import json
from typing import Any, TypeVar

from pydantic import BaseModel

from dentrebair.agents.llm import SemanticValidator, WorkerFailed, WorkerResult
from dentrebair.orchestrator.budget import Budget
from dentrebair.policies.evidence import EvidenceRecord
from dentrebair.policies.injection import UNTRUSTED_NOTICE
from dentrebair.schemas.common import EvidenceClass, TemporalStatus
from dentrebair.telemetry.tracing import correlation

T = TypeVar("T", bound=BaseModel)


def run_worker(rt, worker: str, user_payload: str, output_model: type[T], budget: Budget | None,
               semantic: SemanticValidator | None = None, images: list[tuple[str, bytes]] | None = None,
               playbook=None) -> WorkerResult[T]:
    """`playbook` (agents.playbooks.PlaybookVersion) adds the operator's section for this worker after the base prompt."""
    if rt.llm is None:
        raise WorkerFailed("no LLM gateway configured (set OPENROUTER_API_KEY)")
    prompt = rt.prompts.get(worker)
    cfg = rt.worker_cfg(worker)
    schema = json.dumps(output_model.model_json_schema(), separators=(",", ":"))
    extra = playbook.section(worker, rt.policy) if playbook is not None else None
    label = f"{prompt.label}+playbook:{playbook.label}" if extra else prompt.label
    system = (f"{prompt.text}\n\n" + (f"{extra}\n\n" if extra else "") + f"## Data handling\n{UNTRUSTED_NOTICE}\n\n"
              f"## Output\nReturn a single JSON object that validates against this JSON Schema. No prose.\n{schema}")
    with correlation(agent=worker, prompt_version=label):
        return rt.llm.structured(worker=worker, system=system, user=user_payload, output_model=output_model,
                                 tier=cfg.get("tier", "reasoning"), max_tokens=int(cfg.get("max_tokens", 4000)),
                                 prompt_version=label, budget=budget, semantic=semantic,
                                 temperature=float(cfg.get("temperature", 0.2)), images=images)


def evidence_records(rows: list[dict]) -> dict[str, EvidenceRecord]:
    out: dict[str, EvidenceRecord] = {}
    for r in rows:
        out[r["ref"]] = EvidenceRecord(
            ref=r["ref"], url=r["url"], claim=r["claim"], excerpt=r["excerpt"],
            classification=EvidenceClass(r["classification"]), temporal_status=TemporalStatus(r["temporal_status"]),
            observed_date=r["observed_date"], confidence=float(r["confidence"]), excerpt_verified=r["excerpt_verified"],
            injection_flagged=bool(r.get("injection_flags")))
    return out


def evidence_pack(records: dict[str, EvidenceRecord], refs: set[str] | None = None, max_items: int = 80) -> str:
    """Compact evidence listing for prompts. Unverified items are labelled so models treat them as weak."""
    lines = []
    for ref, e in list(records.items())[:max_items]:
        if refs is not None and ref not in refs:
            continue
        status = "verified quote" if e.excerpt_verified else "UNVERIFIED quote"
        lines.append(f'{ref} [{e.classification.value} | {e.temporal_status.value} | {e.observed_date or "date unknown"} | {status}] '
                     f'{e.url}\n   claim: {e.claim}\n   quote: "{e.excerpt[:400]}"')
    return "\n".join(lines) or "(no evidence)"


def ref_validator(valid_refs: set[str], fields: list[str]) -> SemanticValidator:
    """Reject outputs citing evidence handles that do not exist."""
    def check(obj: BaseModel) -> list[str]:
        found: list[str] = []
        _collect_refs(obj.model_dump(), fields, found)
        bad = sorted({r for r in found if r not in valid_refs})
        return [f"unknown evidence refs {bad}; cite only refs listed in the evidence pack"] if bad else []
    return check


def _collect_refs(node: Any, fields: list[str], out: list[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in fields and isinstance(v, list):
                out.extend(str(x) for x in v)
            else:
                _collect_refs(v, fields, out)
    elif isinstance(node, list):
        for v in node:
            _collect_refs(v, fields, out)


def combine(*validators: SemanticValidator | None) -> SemanticValidator:
    def check(obj):
        errs: list[str] = []
        for v in validators:
            if v:
                errs.extend(v(obj))
        return errs
    return check


def compact(obj: Any) -> str:
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json", exclude_none=True)
    return json.dumps(obj, ensure_ascii=False, default=str)
