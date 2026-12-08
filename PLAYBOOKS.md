# Modular research playbooks v1.0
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

## Routing
Awareness → PB-01; change → PB-02; root cause → PB-03; proof → PB-04; revenue → PB-05; timing → PB-06; economics → PB-07. Secondary modules permitted with rationale. Rank by expected information value, stop at minimum viable intelligence. Do not repeat fresh completed tasks. Private information → validation_required.

## Common output schema (implement strict Zod)
```json
{"playbook_id":"PB-07","playbook_version":"1.0.0","opportunity_id":"uuid","research_run_id":"uuid","status":"completed","research_question":"string","findings":[{"claim":"string","classification":"inference","evidence_ids":[],"confidence":"medium","reasoning_summary":"string"}],"contradictions":[],"alternative_explanations":[],"assumptions":[],"resolved_intelligence_gaps":[],"remaining_intelligence_gaps":[],"recommended_next_actions":[],"research_cost_usd":0,"execution_duration_ms":0}
```
Cost and duration populated by application telemetry, not model guesses. Define typed array elements, enums, nullable fields and failure variants before implementation. Reject unknown fields and mismatched IDs.
