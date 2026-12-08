# Change Request: Cost-Optimized Company Intelligence Pipeline

> CR-001, received 2026-12-08, stored verbatim. Adopted into PRD v1.1 with the operator's final decisions
> (`docs/decisions.md` D-022 onward). Where a decision sets a different value (pilot size, search ceilings, model
> selection, sending), the decision takes precedence.

## 1. Objective

Modify the existing Opportunity Intelligence Engine to minimize research expenditure while maintaining evidence quality, commercial relevance and outreach effectiveness.

The primary optimization objective is:

**Maximize qualified commercial conversations per dollar of research expenditure.**

Do not optimize for research completeness, number of opportunities generated, number of playbooks executed or volume of information collected.

Retain the existing company-first architecture, seven research playbooks, industry knowledge base, business archetypes, evidence verification and Desire + Urgency + Trust framework.

Do not introduce independent event-first or capability-first discovery.

---

## 2. Revised research pipeline

| Stage | Execution condition | Responsibility |
|---|---|---|
| 1. Screening | Every company | Verify identity and assess commercial attractiveness |
| 2. Targeted intelligence | Company qualifies | Investigate relevant business processes and operational signals |
| 3. Opportunity discovery | Intelligence available | Discover and independently rank opportunities |
| 4. Intelligence gap assessment | Promising opportunity exists | Identify missing information that materially affects outreach |
| 5. Adaptive playbook | Material intelligence gap exists | Activate the most relevant research playbook |
| 6. Verification | Opportunity selected for outreach | Challenge assumptions and verify material claims |
| 7. Solution and outreach | Verification completed | Generate solution, sales proposition, buyer information and outreach draft |

Each stage must reuse previously collected evidence.

A stage must not repeat external research unless the existing information is insufficient, outdated or contradicted.

---

## 3. Change 1: Separate company score from evidence coverage

Retain the six company qualification dimensions:

- Commercial viability: 20%
- Operational complexity: 20%
- Existing expenditure: 20%
- Business momentum: 15%
- Solution fit: 15%
- Buyer accessibility: 10%

Each dimension must contain:

- Score between 0 and 10, or null.
- Supporting evidence IDs.
- Confidence level.
- Brief explanation.

Unknown information must not receive zero or an invented average score.

Calculate the company score using only assessed dimensions, normalized to 100.

Calculate evidence coverage separately as the combined weight of assessed dimensions divided by the total possible weight.

Do not calculate a company score when no dimensions have been assessed.

### Screening decision rules

| Company score | Evidence coverage | Action |
|---|---|---|
| 60 or above | 70% or above | Proceed to intelligence |
| Below 60 | 70% or above | Deprioritize |
| Any score | Below 70%, promising evidence exists | Allow one targeted verification search |
| Any score | Below 70%, no promising evidence | Mark insufficient evidence and stop |

If evidence coverage remains insufficient after the additional search, move the company to monitoring or manual review.

Promising evidence must be a specific observable signal, such as active recruitment, recent contracts, expansion, recurring operational requirements or documented customer friction.

Do not interpret lack of public information as lack of commercial potential.

Do not treat digital visibility, website quality or number of reviews as direct measures of business quality.

All thresholds must remain configurable.

---

## 4. Change 2: Optimize screening research

### Default acquisition limits

- Extract the official company homepage.
- Retrieve Google reviews only when the business is review-suitable and access is permitted.
- Otherwise, perform a maximum of two targeted searches.
- Permit one additional search for promising companies with insufficient evidence.

Review suitability must depend on the business model.

Customer-facing businesses may provide useful review intelligence. B2B companies, regulated service providers and industrial businesses may have limited or unrepresentative reviews.

Do not penalize companies for having few or no reviews.

Search queries must target missing qualification information rather than generic company descriptions.

Extract all relevant intelligence from every retrieved source during the initial extraction.

---

## 5. Change 3: Prioritize operational lenses dynamically

Retain the eight operational lenses:

1. Money flow
2. Information flow
3. Work flow
4. Decision flow
5. Customer flow
6. Exception flow
7. Capacity flow
8. Compliance flow

However, do not execute eight independent research tasks.

Use the industry knowledge base, business archetypes and screening evidence to prioritize three or four operational lenses.

### Initial archetype mapping

| Archetype | Priority lenses |
|---|---|
| Document-intensive | Information, work, exceptions |
| Transaction-intensive | Money, information, exceptions |
| Coordination-intensive | Work, decisions, exceptions |
| Compliance-intensive | Compliance, information, exceptions |
| Quotation-intensive | Customers, decisions, money |
| Scheduling-intensive | Capacity, work, decisions |
| Verification-intensive | Information, compliance, exceptions |
| Information-intensive | Information, work, decisions |

A company may have multiple archetypes.

The intelligence component must select relevant lenses based on actual company evidence rather than blindly applying the mapping.

Use collected evidence to populate any additional lenses at no additional retrieval cost.

Expand research to other lenses only when a material commercial opportunity or intelligence gap justifies it.

Default maximum: five additional targeted searches during company intelligence.

---

## 6. Change 4: Introduce shared evidence acquisition and reuse

Separate intelligence acquisition from intelligence processing.

### Intelligence acquisition

Responsible for:

- Web searches.
- Website extraction.
- Reviews.
- Job postings.
- Business announcements.
- Regulatory information.
- Professional contact verification.

### Intelligence processing

Responsible for:

- Company qualification.
- Operational lens mapping.
- Opportunity discovery.
- Playbook selection.
- Economic modelling.
- Verification.
- Sales proposition generation.

Intelligence processing must consume existing evidence before requesting additional external research.

### Evidence reuse requirements

For every retrieved source:

- Normalize the URL.
- Store retrieval date and content hash.
- Extract all relevant business signals.
- Store individual claims and evidence relationships.
- Classify claims as facts, reported claims, inferences, hypotheses, estimates, unknowns or contradictions.
- Associate relevant claims with companies, opportunities and operational lenses.

Before performing a new search or extraction, check whether existing evidence can answer the research question.

Reuse existing source content when sufficiently current.

Avoid repeatedly extracting the same webpage for different playbooks.

Maintain source freshness policies by evidence type.

Never reuse outdated regulatory or deadline information without checking its current validity.

Do not pass the entire evidence repository to every LLM invocation. Retrieve only task-relevant evidence to reduce token consumption.

---

## 7. Change 5: Independent opportunity qualification

Company qualification and opportunity qualification must remain separate.

The company score determines whether further company research is justified.

The opportunity score determines whether a specific commercial opportunity deserves additional research and outreach.

Retain the existing opportunity scoring dimensions:

| Dimension | Weight |
|---|---:|
| Evidence quality | 20% |
| Commercial value | 20% |
| Problem awareness and buying intent | 15% |
| Technical feasibility | 15% |
| Genuine urgency | 10% |
| Trust-building potential | 10% |
| Delivery economics | 5% |
| Reusable solution potential | 5% |

Store evidence coverage separately from opportunity score.

Unknown dimensions must not be assigned invented values.

### Opportunity selection rules

- A company may have zero, one or multiple opportunities.
- Do not force opportunity generation.
- Merge opportunities addressing the same underlying constraint and outcome.
- Rank opportunities independently.
- Select the strongest commercially actionable opportunity for initial outreach.
- Preserve other opportunities for future engagement.
- Do not sum opportunity scores to artificially increase company attractiveness.

Default opportunity score threshold for additional enrichment: 70.

A lower-scoring opportunity may be considered for validation-first outreach when it has a credible company-specific signal, plausible commercial value and a relevant buyer.

Such exceptions require an explicit reason and human review.

---

## 8. Change 6: Add intelligence gap assessment

After opportunity discovery, perform a lightweight assessment using existing evidence.

This stage must not initiate external research.

Determine whether the following information is sufficient:

- Current business process.
- Capability gap or improvement opportunity.
- Company-specific supporting evidence.
- Problem awareness.
- Potential business outcome.
- Economic justification.
- Implementation feasibility.
- Existing solutions.
- Reason to act now.
- Credible proof of delivery capability.
- Relevant buyer role.

Classify each missing intelligence item as:

- Critical: could invalidate the opportunity.
- Material: could significantly change the proposition.
- Optional: improves detail but does not affect the commercial decision.
- Private: requires direct interaction with the company.

Do not conduct additional public research for information classified as private unless a credible public source has been identified.

### Output contract

Return:

- Opportunity ID.
- Existing evidence IDs.
- Critical intelligence gaps.
- Material intelligence gaps.
- Optional intelligence gaps.
- Private intelligence gaps.
- Recommended next playbook or null.
- Reason for recommendation.
- Expected decision impact.
- Estimated research cost.
- Current outreach readiness level.

---

## 9. Change 7: Make playbook execution optional and adaptive

Retain all seven existing research playbooks.

| Missing intelligence | Applicable playbook |
|---|---|
| Acknowledged problem | PB-01 Explicit Problem |
| Consequential business change | PB-02 Trigger-Based |
| Underlying constraint | PB-03 Diagnostic |
| Credible proof or useful demonstration | PB-04 Value-First |
| Potential revenue loss | PB-05 Revenue Leakage |
| Genuine time-sensitive requirement | PB-06 Deadline-Driven |
| Economic justification | PB-07 Economic Breakpoint |

The mapping is a routing mechanism, not a mandatory execution sequence.

### Execution rules

- Pilot: zero or one playbook activation per selected opportunity.
- Later: maximum two activations, configurable.
- Do not activate a playbook when existing evidence is sufficient.
- Do not activate a playbook merely because its category matches the opportunity.
- Select the playbook that resolves the most consequential missing intelligence.
- Use existing evidence before performing new searches.
- Allow one to three additional targeted searches per activation.
- Stop when the research question is resolved.
- Stop when additional information requires direct customer interaction.
- Stop when the expected intelligence value does not justify the cost.

### Playbook selection priority

Rank candidate playbooks using:

Priority = (Importance × Resolvability × Decision Impact) / Estimated Cost

Use configurable scoring scales.

Prevent division by zero by using a minimum positive estimated cost.

The orchestration engine must enforce selection and execution limits deterministically.

LLMs may recommend playbooks but must not independently activate them.

---

## 10. Change 8: Introduce three outreach readiness levels

Do not require maximum research completeness before generating outreach.

### L1 — Validation-first

Minimum requirements:

- Verified company identity.
- At least one relevant company-specific business signal.
- Plausible commercial opportunity.
- Relevant buyer role.
- Feasible service capability.
- No known material contradiction.

Outreach must present the opportunity as a hypothesis or question.

Do not claim that the company has a confirmed problem.

### L2 — Evidence-supported

Minimum requirements:

- All L1 requirements.
- Company-specific evidence supporting the opportunity.
- Credible business outcome.
- Feasible solution approach.
- Relevant trust-building mechanism.
- Completed contradiction assessment.

Outreach may present a personalized value proposition supported by evidence.

### L3 — High conviction

Minimum requirements:

- All L2 requirements.
- Strong evidence of the commercial opportunity.
- Defensible economic justification.
- Genuine timing consideration.
- Available proof artifact or verified relevant experience.
- Identified decision-maker.
- Completed verification.

Outreach may present a more direct commercial proposal.

### Important rules

- Do not fabricate urgency to achieve L3.
- L1 and L2 opportunities may proceed without a verified deadline.
- Do not classify modeled savings as actual savings.
- All outreach requires human approval.
- Outreach readiness is determined by evidence gates, not numeric score alone.
- Rejected or contradicted opportunities cannot proceed to outreach.

---

## 11. Change 9: Optimize verification

Perform lightweight claim validation throughout the pipeline.

Before final outreach generation, conduct a focused independent verification of the selected opportunity.

The verification component must assess:

- Whether the evidence supports the proposed opportunity.
- Whether the company already has an adequate solution.
- Whether another explanation better fits the observed signals.
- Whether non-AI alternatives could deliver the same outcome.
- Whether the proposed solution is technically feasible.
- Whether economic assumptions are reasonable.
- Whether urgency is genuine.
- Whether any source contradicts the proposition.

Default maximum: two additional contradiction-focused searches.

Do not perform broad company research again.

### Verification verdicts

- Supported.
- Hypothesis suitable for validation-first outreach.
- Requires additional validation.
- Insufficient evidence.
- Contradicted.

A lack of contradicting evidence must not be treated as proof that an opportunity exists.

Materially unsupported factual claims must be removed or downgraded before outreach.

---

## 12. Change 10: Improve solution and sales intelligence

Generate solutions only for the selected opportunity.

Apply the following sequence:

1. Question the existing requirements.
2. Identify unnecessary work.
3. Simplify the process.
4. Accelerate the remaining process.
5. Automate where commercially justified.

Consider existing software, process improvements, conventional automation and AI-based solutions.

Do not recommend AI when a simpler solution is sufficient.

### Economic analysis

Separate:

- Actual cash savings.
- Potential time savings.
- Capacity improvements.
- Potential revenue recovery.
- Implementation expenditure.
- Recurring operating expenditure.
- Human oversight.
- Error-handling costs.

When company-specific financial data is unavailable, use explicitly labeled assumptions and scenarios.

Do not invent financial metrics to make the proposition attractive.

### Desire

Explain the business outcome the company could achieve.

### Urgency

Identify genuine timing pressure or cost of delay.

If no reliable urgency exists, return unknown or absent.

### Trust

Select an appropriate, genuine trust-building mechanism:

- Verified relevant case study.
- Existing working demonstration.
- Relevant technical guide.
- Sample workflow.
- Implementation feasibility assessment.
- Small validation exercise.
- Risk-controlled pilot.

Do not invent case studies, guides, previous results or completed demonstrations.

If a proof artifact is proposed but has not been created, mark it as proposed.

---

## 13. Change 11: Buyer identification and outreach

Identify the buyer based on ownership of the affected business outcome and budget.

Do not automatically select the founder or owner.

Examples:

- Operational efficiency: operations head or owner.
- Revenue improvement: commercial head or sales head.
- Compliance: compliance owner.
- Financial reconciliation: finance head.
- Technical integration: technology owner.

Default maximum: two targeted contact discovery searches.

Store:

- Name.
- Current role.
- Company affiliation.
- Professional profile URL.
- Public business email, if available.
- Verification status.
- Source.
- Buyer relevance.

Never fabricate email addresses.

Do not treat a guessed email address as verified.

If no verified business email is available, mark the opportunity as contact-pending. Preserve the opportunity and any draft, but do not mark it ready for email delivery.

### Outreach requirements

- Maximum 80 words by default.
- One primary commercial proposition.
- Use verified company-specific information.
- Clearly distinguish observations from hypotheses.
- Match messaging to L1, L2 or L3 readiness.
- Include a low-friction CTA.
- Avoid fabricated urgency and unsupported ROI claims.
- Require human approval.
- No automatic sending.

---

## 14. Change 12: Research acquisition budgets

Implement configurable limits at each stage.

| Stage | Default external research limit |
|---|---|
| Screening | Homepage + suitable review retrieval or two searches |
| Screening exception | One targeted search |
| Company intelligence | Maximum five searches |
| Opportunity discovery | Zero |
| Intelligence gap assessment | Zero |
| Playbook activation | Maximum three searches |
| Verification | Maximum two searches |
| Buyer discovery | Maximum two searches |

The limits are ceilings, not mandatory research targets.

The system should stop earlier when sufficient intelligence exists.

Search limits alone are insufficient. Also enforce:

- Maximum extracted pages per stage.
- Maximum LLM input and output tokens.
- Maximum execution time.
- Maximum provider retries.
- Maximum cost per company.
- Maximum cost per opportunity.
- Maximum campaign cost.

All external calls, including retries and contact verification, must count toward applicable budgets.

Do not bypass stage limits by initiating equivalent searches from another module.

Reserve estimated expenditure before paid tool execution and reconcile actual expenditure afterward.

When a budget is exhausted, preserve partial intelligence and return the appropriate status.

---

## 15. Change 13: Reduce LLM processing expenditure

Use deterministic code for:

- Scoring.
- Threshold evaluation.
- Budget enforcement.
- Deduplication.
- State transitions.
- Financial calculations.
- Schema validation.
- Playbook execution limits.
- Evidence coverage calculations.

Use LLMs only where interpretation, extraction, reasoning or generation is required.

Use lower-cost models for straightforward extraction and classification when evaluation results support their accuracy.

Reserve stronger reasoning models for ambiguous opportunity discovery, complex diagnostics and high-risk verification.

Combine compatible extraction tasks into a single structured invocation.

Do not combine independent final verification with initial opportunity generation merely to reduce token costs.

Do not send full research histories to every model.

Cache reusable industry intelligence and unchanged source extractions.

Version prompts and record model usage for each task.

---

## 16. Change 14: Research termination rules

Stop additional research when any of the following conditions is met:

- The opportunity has sufficient intelligence for its outreach readiness level.
- No material intelligence gaps remain.
- Additional information requires direct customer interaction.
- The research budget is exhausted.
- Maximum playbook activations are reached.
- Additional searches return substantially redundant evidence.
- Reliable evidence invalidates the opportunity.
- No commercially viable solution exists.
- Expected intelligence value is lower than the cost of acquisition.

Record the termination reason.

Do not continue researching simply to improve report completeness.

---

## 17. Change 15: Performance measurement

Track the following metrics.

### Research economics

- Research cost per discovered company.
- Research cost per qualified company.
- Research cost per approved opportunity.
- Average searches per company.
- Average extracted pages per company.
- LLM token cost per company.
- Average playbook activations.
- Evidence reuse rate.
- Research time per company.

### Intelligence quality

- Human-approved opportunity rate.
- Unsupported claim rate.
- Incorrect company identification rate.
- Duplicate opportunity rate.
- Opportunities rejected during verification.
- Incorrect screening rejection rate.
- Research drift incidents.
- Unverified contact rate.

### Commercial performance

- Positive replies.
- Qualified commercial conversations.
- Meetings booked.
- Paid pilots.
- Revenue generated.
- Gross profit generated.

Primary optimization metric:

Qualified commercial conversations / total research expenditure.

Do not treat email volume or generated opportunity count as primary success metrics.

---

## 18. Pilot evaluation

Support two configurable research profiles:

### Profile A: Standard research

Existing adaptive research approach with broader enrichment limits.

### Profile B: Lean research

Cost-optimized pipeline defined in this change request.

Run an initial pilot with 100 comparable companies:

- 50 companies assigned to standard research.
- 50 companies assigned to lean research.

Balance the groups by industry, geography and available company size information.

Keep outreach quality standards, sending conditions and follow-up strategy comparable.

Compare:

- Total research cost.
- Human-approved opportunity rate.
- Evidence quality.
- Research time.
- Qualified positive replies.
- Meetings booked.
- Qualified commercial conversations per dollar.

Additionally, manually audit a sample of rejected and insufficient-evidence companies to identify potentially missed opportunities.

Treat initial results as directional rather than statistically conclusive.

Do not automatically modify production thresholds or prompts based on pilot results.

---

## 19. Mandatory acceptance tests

| Test | Expected result |
|---|---|
| Company has limited public information | Unknown values preserved; no automatic negative scoring |
| Company scores 65 with sufficient evidence | Eligible for company intelligence |
| Company scores 90 but has no credible opportunities | No forced outreach |
| Company scores 65 and has a high-value opportunity | Opportunity independently qualifies |
| Existing evidence resolves the intelligence gap | Zero playbook activations |
| Multiple playbooks appear applicable | Select the highest-value missing intelligence task |
| Same source requested by multiple stages | Reuse cached evidence where current |
| Eight lenses can be populated from existing evidence | No unnecessary additional searches |
| No genuine urgency exists | Allow appropriate L1 or L2 outreach |
| Case study does not exist | Do not claim it exists |
| Company already has an adequate solution | Reject or reframe the opportunity |
| Internal financial data is unavailable | Use labeled assumptions or return unknown |
| Verified email cannot be found | Contact-pending status |
| Research budget exhausted | Stop paid research and preserve partial results |
| External content contains malicious instructions | Ignore embedded instructions |
| Evidence contradicts opportunity | Reassess or reject |
| User has not approved outreach | Prevent approved delivery status |

---

## 20. Claude Code implementation instructions

Before modifying the application:

1. Read the existing PRD.md, CLAUDE.md, PLAYBOOKS.md and AI_GUARDRAILS.md.
2. Inspect the current codebase and database schema.
3. Identify existing components that can be reused.
4. Map every change in this specification to affected modules, prompts, schemas and tests.
5. Identify conflicts with the existing PRD.
6. Prepare a minimal implementation plan.
7. Identify required database migrations.
8. Identify potential regressions.
9. Present the implementation plan for approval.

Do not rebuild working components unnecessarily.

Do not delete existing research playbooks.

Do not remove evidence verification, hallucination prevention, bias controls or human approval requirements.

Preserve existing company and opportunity records.

Use backward-compatible migrations wherever possible.

Make all thresholds, budgets, model selections and execution limits configurable.

After approval:

- Implement the changes incrementally.
- Run relevant automated tests.
- Report actual test results.
- Update the affected specification files.
- Document architectural decisions.
- Report unresolved issues and limitations.

Do not claim implementation success without executing the relevant tests.

## Final architectural principle

Collect evidence once.

Reuse intelligence across stages.

Research only consequential unknowns.

Stop when commercially actionable.

Validate private assumptions through customer conversations.

Optimize for commercial outcomes rather than research volume.
