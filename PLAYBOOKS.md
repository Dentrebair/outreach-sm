# Modular research playbooks v2

v2 (2026-12-09) adds the Playbook Intelligence Upgrade (`docs/prd-amendment-playbooks-v2.md`, D-054): the taxonomy below, four new runnable modules PB-08 to PB-11 and an extended routing table. PB-01 to PB-07 keep their IDs and text. Mapping a module to an opportunity never runs it; code runs at most one playbook per company in the pilot.

All modules receive a bounded research task, company/opportunity IDs, relevant claims, industry context, missing intelligence, permitted tools and limits. They return structured findings, not outreach or unrelated discovery. Follow AI_GUARDRAILS.md. Multiple modules may enrich one opportunity; none is mandatory.

## PB-01 Explicit problem
Activate when awareness is unknown. Search founder/employee statements, interviews, customer feedback, procurement requests and discussions. Extract exact reported problem, speaker, date, source, process, current relevance, attempted resolution and awareness. Distinguish individual complaint from systemic problem. Seek evidence issue was resolved.
## PB-02 Trigger-based
Activate for material recent change. Search hiring, expansion, contracts, launches, technology changes, regulation and leadership. Verify trigger/date; map direct implications, second-order effects, affected processes, alternative interpretations and commercial relevance. Hiring is not proof of inefficiency or intent to replace staff.
## PB-03 Diagnostic
Activate when process is known but constraint unclear. Decompose inputs, outputs, dependencies, bottlenecks and exceptions; apply first principles, Theory of Constraints, Five Whys and inversion. Return process hypothesis, root-cause candidates, supporting/contradicting evidence, existing solutions, validation questions and non-AI alternatives. Internal causes remain hypotheses without direct evidence.
## PB-04 Value-first
Activate when proof is missing. Propose workflow redesign, economic comparison, process audit, integration assessment, sample transformation, demonstration or validation experiment. Return artifact type, required inputs, creation status, demonstrated capability, limitations, success criteria and buyer. Never claim artifact exists unless actually created and verified. Autonomous development excluded.
## PB-05 Revenue leakage
Activate on acquisition, conversion, fulfilment, payment or retention friction. Map enquiries, quotations, follow-up, abandonment, billing, collections, churn and unfulfilled orders. Recoverable revenue = affected opportunities × recoverable fraction × conversion probability × average transaction value. Calculate incremental profit separately after costs. Return mechanism, evidence, assumptions, low/base/high estimates, validation needs and intervention. Never call modeled revenue actual losses.
## PB-06 Deadline-driven
Activate on possible time-sensitive obligation. Research official regulatory, contractual, accreditation, reporting, launch or migration deadlines. Verify jurisdiction, scope, exemptions, company applicability, operational requirement and consequences. Latest safe start = deadline minus critical path minus buffer. Return dependencies, dates, feasibility and evidence. Unknown applicability prevents factual urgency; no compliance guarantees.
## PB-07 Economic breakpoint
Activate on cost, volume, capacity or complexity change. Research labor, software, outsourcing, transaction volumes, capacity, marginal/step costs and exceptions. Existing and proposed cost models C(q)=F+Vq+S(q), with implementation, migration, maintenance, oversight and errors over a consistent horizon. Calculate breakpoint where proposed cost becomes preferable, payback and sensitivity; handle no crossover and unknown inputs. Return low/base/high scenarios, assumptions, evidence, budget displacement and validation. Time saved is not automatically cash saved.

## PB-08 Economic flow mapping (EM-02)
Activate when money, resources or value stall in the flow. Trace the flow from first contact to cash received, who hands what to whom, what waits and what is tied up; name the bottleneck and the costliest step. Mark inputs evidenced or assumed; derived numbers are estimates. Zero searches.
## PB-09 Substitute the substitute (EM-03)
Activate when existing expenditure is unknown. Find the current substitute: advertised roles, named tools and subscriptions, outsourced services, manual workarounds; estimate their cost with inputs marked. A job advert shows a role is advertised, not that it is wasted; time saved is not cash saved. Zero searches.
## PB-10 Stranded assets (EM-04)
Activate when resources may be underused. Identify data, equipment, knowledge and customer assets the sources show, evidence of underuse and the value they could create. Never assume an asset exists because the industry usually has it. Zero searches.
## PB-11 Contract renewal (UM-01)
Activate on a possible purchasing window. Search official tender and contract-award notices and the company's own statements. A purchasing window counts only with a dated official or company source; a renewal guessed from typical contract length is a hypothesis. Never invent timing or pressure. At most two searches.

## Taxonomy (v2)
- **Discovery playbooks**: Explicit Problem (PB-01), Trigger-Based (PB-02), Diagnostic-Based (PB-03). Each opportunity records which found it, with the claims that show it.
- **Diagnostic patterns** (analytical lenses inside research and PB-03, never research tasks): DP-01 Normalized pain, DP-02 Shadow workforce, DP-03 Growth ceiling, DP-04 Capability unlock, DP-05 Competitive asymmetry, DP-06 Organizational memory loss, DP-07 Exception economics, DP-08 Coordination tax, DP-09 Decision latency.
- **Economic modules**: EM-01 Revenue leakage (PB-05), EM-02 Economic flow mapping (PB-08), EM-03 Substitute the substitute (PB-09), EM-04 Stranded assets (PB-10).
- **Urgency modules**: UM-01 Contract renewal (PB-11), UM-02 Economic breakpoint (PB-07), UM-03 Deadline-driven (PB-06). Never fabricate deadlines, purchasing windows or financial pressure.
- **Value-first interventions** (PB-04): cross-industry solution mapping, process assessment, sample workflow, economic comparison, reversible pilot, genuine case study, scoped offer. Always proposed unless a real case study exists.
- **Industry priorities**: per industry in `src/dentrebair/engine/registry.yaml`; they guide research, never restrict it, and company evidence overrides them.

## Routing
Awareness → PB-01; change → PB-02; root cause → PB-03 (with the opportunity's mapped patterns); proof → PB-04; revenue → PB-05 (EM-01); timing → PB-06 (UM-03); economics or breakpoint → PB-07 (UM-02); economic bottleneck → PB-08 (EM-02); existing expenditure → PB-09 (EM-03); underused resources → PB-10 (EM-04); purchasing window → PB-11 (UM-01); no material gap → no research. Secondary modules permitted with rationale. Rank by expected information value, stop at minimum viable intelligence. Do not repeat fresh completed tasks. Private information → validation_required.

## Common output schema (implement strict Zod)
```json
{"playbook_id":"PB-07","playbook_version":"1.0.0","opportunity_id":"uuid","research_run_id":"uuid","status":"completed","research_question":"string","findings":[{"claim":"string","classification":"inference","evidence_ids":[],"confidence":"medium","reasoning_summary":"string"}],"contradictions":[],"alternative_explanations":[],"assumptions":[],"resolved_intelligence_gaps":[],"remaining_intelligence_gaps":[],"recommended_next_actions":[],"research_cost_usd":0,"execution_duration_ms":0}
```
Cost and duration populated by application telemetry, not model guesses. Define typed array elements, enums, nullable fields and failure variants before implementation. Reject unknown fields and mismatched IDs.
