# PRD Amendment: Playbook Intelligence Upgrade v2

Received from the operator on 2026-12-09 and approved with the recommended resolutions in D-054
(`docs/decisions.md`). The text below is the amendment as supplied; D-054 records how each conflicting point was
resolved.

## 1. Objective

Upgrade the existing company-first research engine to identify multiple commercial opportunities within a company and dynamically map relevant playbooks, diagnostic patterns, economic models and urgency signals.

The objective is to improve opportunity discovery and outreach relevance without materially increasing research expenditure.

## 2. Scope

Retain the existing:

- Company discovery and screening.
- Company and opportunity scoring.
- Eight operational lenses.
- Evidence repository and verification.
- Research orchestration and budget controls.
- Desire, Urgency and Trust framework.
- Buyer identification and outreach generation.
- Human approval and Hostinger integration.

This is a playbook upgrade only. Do not rebuild the application or introduce independent research pipelines.

## 3. Revised intelligence hierarchy

Industry → Company → Business Archetype → Business Process → Opportunity → Intelligence Mapping → Gap Assessment → Adaptive Research → Verification → Outreach.

Rules:

- One industry can contain multiple business archetypes.
- One company can have multiple business archetypes and opportunities.
- One opportunity can map to multiple intelligence modules.
- One intelligence module can apply across multiple industries.
- Mapping a module does not automatically trigger additional research.

## 4. Opportunity categories

Classify each opportunity under one or more commercial outcomes:

| Category | Objective |
|---|---|
| Revenue improvement | Increase or recover revenue |
| Cost optimization | Reduce unnecessary expenditure |
| Capacity expansion | Handle more volume without proportional costs |
| Capability expansion | Enable new products, services or markets |
| Risk reduction | Reduce errors, losses and uncertainty |
| Asset utilization | Extract additional value from existing resources |

Do not restrict opportunity discovery to reported business problems.

## 5. Revised playbook taxonomy

### A. Discovery playbooks

Determine how an opportunity is discovered.

| Playbook | Purpose |
|---|---|
| Explicit Problem | Identify acknowledged business problems |
| Trigger-Based | Identify emerging needs caused by business changes |
| Diagnostic-Based | Identify hidden constraints and improvement opportunities |

### B. Diagnostic patterns

Embed these as reusable analytical components within opportunity discovery and diagnostic research.

| ID | Pattern | Investigation |
|---|---|---|
| DP-01 | Normalized Pain | Routine inefficiencies accepted as unavoidable |
| DP-02 | Shadow Workforce | Employees performing unrelated administrative work |
| DP-03 | Growth Ceiling | Processes that cannot scale economically |
| DP-04 | Capability Unlock | Unserved customers, services or markets |
| DP-05 | Competitive Asymmetry | Competitors with superior operating capabilities |
| DP-06 | Organizational Memory Loss | Undocumented or lost business knowledge |
| DP-07 | Exception Economics | Disproportionate cost of failures and exceptions |
| DP-08 | Coordination Tax | Excessive handoffs, approvals and status updates |
| DP-09 | Decision Latency | Delayed decisions and their commercial consequences |

These are analytical patterns, not independent research agents.

### C. Economic intelligence modules

| ID | Module | Investigation |
|---|---|---|
| EM-01 | Revenue Leakage | Potential lost or recoverable revenue |
| EM-02 | Economic Flow Mapping | Movement of money, resources and value |
| EM-03 | Substitute the Substitute | Existing expenditure on labour, software and workarounds |
| EM-04 | Stranded Assets | Underutilized data, equipment, knowledge and customer assets |

### D. Urgency intelligence modules

| ID | Module | Investigation |
|---|---|---|
| UM-01 | Contract Renewal | Upcoming purchasing or vendor commitment |
| UM-02 | Economic Breakpoint | When the existing operating model becomes uneconomical |
| UM-03 | Deadline-Driven | Time-sensitive regulatory, contractual or operational requirements |

Urgency modules must not fabricate deadlines, purchasing windows or financial pressure.

### E. Value-first interventions

Use the existing Value-First playbook to select an appropriate trust-building intervention.

- Cross-industry solution mapping.
- Personalized process assessment.
- Sample automated workflow.
- Economic comparison.
- Small reversible pilot.
- Relevant genuine case study.
- Clearly scoped commercial offer.

Distinguish existing proof artifacts from proposed deliverables.

## 6. Industry-to-intelligence configuration

Introduce a configurable industry mapping registry.

| Industry | Priority diagnostic patterns | Economic modules | Urgency modules |
|---|---|---|---|
| Freight forwarding | DP-07, DP-08, DP-09 | EM-01, EM-02 | UM-02, UM-03 |
| Customs brokerage | DP-01, DP-02, DP-07 | EM-02, EM-03 | UM-03 |
| Accounting | DP-02, DP-03, DP-06 | EM-02, EM-03 | UM-02, UM-03 |
| Insurance brokers | DP-02, DP-04, DP-09 | EM-01, EM-04 | UM-01, UM-02 |
| Equipment rental | DP-03, DP-08, DP-09 | EM-01, EM-04 | UM-02 |
| Facility management | DP-02, DP-07, DP-08 | EM-02, EM-03 | UM-01, UM-02 |
| Construction subcontractors | DP-07, DP-08, DP-09 | EM-01, EM-02 | UM-03 |
| Testing laboratories | DP-01, DP-03, DP-07 | EM-03, EM-04 | UM-02, UM-03 |
| Certification agencies | DP-02, DP-03, DP-09 | EM-02, EM-03 | UM-03 |
| Medical billing | DP-01, DP-02, DP-07 | EM-01, EM-02 | UM-02, UM-03 |
| Agricultural exporters | DP-07, DP-08, DP-09 | EM-01, EM-02 | UM-03 |
| Property management | DP-06, DP-07, DP-08 | EM-01, EM-03 | UM-01 |
| Legal firms | DP-02, DP-04, DP-06 | EM-03, EM-04 | UM-02, UM-03 |
| Security services | DP-02, DP-03, DP-08 | EM-02, EM-03 | UM-01, UM-02 |
| Travel management | DP-05, DP-07, DP-09 | EM-01, EM-03 | UM-02 |
| Waste management | DP-03, DP-07, DP-08 | EM-02, EM-04 | UM-01, UM-02 |
| Market research | DP-02, DP-04, DP-06 | EM-03, EM-04 | UM-03 |
| Franchise operators | DP-05, DP-06, DP-08 | EM-01, EM-02 | UM-01, UM-02 |

These mappings are research priorities, not industry-exclusive restrictions or confirmed company problems.

Allow additional industries and mappings through configuration.

Company-specific evidence must override default industry mappings.

## 7. Opportunity-level mapping

For every discovered opportunity, store:

- Company and opportunity IDs.
- Affected business process.
- Current state and desired outcome.
- Commercial opportunity category.
- Supporting evidence IDs.
- Discovery playbooks.
- Applicable diagnostic patterns.
- Applicable economic modules.
- Applicable urgency modules.
- Missing intelligence.
- Recommended value-first intervention.
- Independent opportunity score.
- Desire, Urgency and Trust assessment.

Allow multiple mappings in each applicable category.

Consolidate overlapping opportunities addressing the same underlying constraint and commercial outcome.

## 8. Adaptive routing

Map all relevant intelligence modules using existing evidence.

Execute additional research only when a material intelligence gap exists.

| Missing intelligence | Route to |
|---|---|
| Problem awareness | Explicit Problem |
| Recent business change | Trigger-Based |
| Underlying constraint | Diagnostic-Based + relevant patterns |
| Revenue impact | EM-01 |
| Economic bottleneck | EM-02 |
| Existing expenditure | EM-03 |
| Underutilized resources | EM-04 |
| Purchasing window | UM-01 |
| Economic justification or breakpoint | UM-02 |
| Time-sensitive requirement | UM-03 |
| Credible solution proof | Value-First |
| No material gap | Skip additional research |

Retain the existing expected-value prioritization formula and eligibility gates.

Diagnostic patterns and economic modules should first reason over existing evidence before requesting additional research.

Do not execute all mapped modules independently.

## 9. Sales intelligence

Apply Desire, Urgency and Trust independently to each opportunity.

**Desire:** Commercial outcome, economic value and relevance.

**Urgency:** Verified timing pressure, economic breakpoint or defensible cost of delay. Return unknown or absent when unsupported.

**Trust:** Genuine proof, relevant experience, demonstration, assessment or reversible pilot.

Do not infer the prospect's actual psychological state from public information alone.

Select the strongest qualified opportunity for initial outreach. Preserve remaining opportunities for subsequent engagement.

Retain existing L1, L2 and L3 outreach readiness rules.

## 10. Research cost constraints

Preserve existing pilot limits:

- Maximum eight external searches per company.
- Maximum $0.25 research expenditure per company.
- Maximum $0.05 incremental opportunity enrichment budget, included within the company budget.
- Maximum zero or one additional playbook activation per company.
- Existing campaign budget and model routing.

Multiple intelligence mappings are permitted within the existing token and monetary budgets.

Mapping is not execution.

Reuse previously collected evidence and avoid separate LLM calls for every diagnostic pattern.

Do not sacrifice evidence quality to complete research within budget.

## 11. Example

Industry: Equipment rental.

Company: Example Rental Ltd. (hypothetical).

Opportunity A: Delayed quotations.

- Discovery: Explicit Problem, if reported.
- Diagnostic: DP-09 Decision Latency.
- Economics: EM-01 Revenue Leakage.
- Outcome: Revenue improvement.
- Trust: Sample quotation automation workflow.

Opportunity B: Underutilized equipment.

- Discovery: Diagnostic-Based.
- Economics: EM-04 Stranded Assets, EM-02 Economic Flow Mapping.
- Outcome: Asset utilization.
- Trust: Equipment utilization assessment.

Opportunity C: Increasing dispatch workload.

- Discovery: Trigger-Based, if growth is evidenced.
- Diagnostic: DP-02 Shadow Workforce, DP-08 Coordination Tax.
- Urgency: UM-02 Economic Breakpoint, if supported.
- Outcome: Cost optimization and capacity expansion.
- Trust: Sample dispatch coordination workflow.

Rank these independently. Select one for enrichment and initial outreach.

All opportunities remain hypotheses until supported by appropriate company-specific evidence.

## 12. Acceptance criteria

- A company can contain multiple independently ranked opportunities.
- Each opportunity supports multiple intelligence mappings.
- Industry mappings guide but do not restrict discovery.
- Existing evidence is reused across modules.
- Mapping multiple modules does not trigger multiple research calls.
- The system discovers growth and capability opportunities, not just problems.
- Existing solutions and non-AI alternatives are considered.
- Unsupported industry assumptions are not presented as company facts.
- Urgency and proof are not fabricated.
- Existing research budgets and approval controls remain enforced.
- Companies with no credible opportunities are correctly rejected.
- Existing playbook IDs and historical records remain compatible.

## 13. Implementation instructions

Inspect the existing application before implementing this amendment.

1. Preserve existing playbook IDs and orchestration.
2. Introduce the new taxonomy as configurable modules, submodules or tags.
3. Extend existing opportunity discovery prompts with diagnostic patterns.
4. Add the industry mapping registry.
5. Extend opportunity schemas with multiple intelligence mappings.
6. Update intelligence gap assessment and adaptive routing.
7. Update existing opportunity UI to display mapped versus executed modules.
8. Update relevant tests and documentation.

Do not create 20 separate agents.

Do not introduce mandatory additional searches.

Do not modify unrelated application components.

Run regression tests and the existing four-company smoke test after implementation, subject to the approved research budget.

Report implementation changes, actual test results, costs and unresolved issues.

## Core architectural principle

Industry determines where to search.

Business archetype determines how to investigate.

Opportunity determines which intelligence modules apply.

Missing intelligence determines what additional research executes.

Desire, Urgency and Trust determine the outreach proposition.
