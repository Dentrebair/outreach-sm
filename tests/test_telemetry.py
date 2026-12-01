"""Trace hierarchy and attributes, captured with an in-memory exporter."""
from __future__ import annotations

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.telemetry.tracing import init_tracing
from tests.test_pipeline import gateway, setup


def test_trace_hierarchy_and_correlation(db, settings, policy):
    exporter = InMemorySpanExporter()
    init_tracing("dentrebair-test", "dentrebair-test", endpoint=None, exporter=exporter)
    try:
        rt, cid, pid = setup(db, settings, policy, gateway())
        Orchestrator(rt).run_campaign(cid, discover_companies=False)
        spans = exporter.get_finished_spans()
        by_id = {s.context.span_id: s for s in spans}
        names = {s.name for s in spans}
        assert {"campaign.run", "prospect.process", "stage.investigation", "stage.qualification", "stage.contacts", "stage.outreach"} <= names
        assert any(n.startswith("llm.") for n in names) and any(n.startswith("tool.") for n in names)
        assert "stage.qualification.decide" in names and "stage.outreach.evaluate" in names

        def ancestors(s):
            out = []
            while s.parent is not None and s.parent.span_id in by_id:
                s = by_id[s.parent.span_id]
                out.append(s.name)
            return out

        llm = next(s for s in spans if s.name == "llm.solution_designer")
        chain = ancestors(llm)
        assert "stage.qualification" in chain and "prospect.process" in chain and "campaign.run" in chain
        a = llm.attributes
        assert a["dentrebair.campaign_id"] == cid and a["dentrebair.prospect_id"] == pid and a["session.id"] == pid
        assert a["dentrebair.stage"] == "qualification" and a["openinference.span.kind"] == "LLM"
        assert a["llm.prompt_template.version"].startswith("solution_designer@v")
        assert "llm.token_count.prompt" in a and "llm.cost.total" in a
        assert a["input.value"].startswith("[redacted")             # no raw prompts by default
        decide = next(s for s in spans if s.name == "stage.qualification.decide")
        assert decide.attributes["dentrebair.decision"] == "QUALIFIED"
        assert all(s.resource.attributes["openinference.project.name"] == "dentrebair-test" for s in spans)
        run = rt.db.one("SELECT trace_id FROM workflow_runs WHERE prospect_id=%s AND stage='qualification'", (pid,))
        assert run["trace_id"] == format(decide.context.trace_id, "032x")
    finally:
        init_tracing("dentrebair-test", "dentrebair-test", endpoint=None)
