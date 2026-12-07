# Architecture

## Principle

Models do reasoning-heavy work and return structured artifacts. Code makes every consequential decision: state transitions, qualification, calculations, deduplication, verification, sending. Mandatory controls are enforced in Python and pinned by tests marked `critical`, so a model cannot talk its way past them.

## Layout

```text
src/dentrebair/
  orchestrator/   state machine, runner (checkpoints, retries, leases), tool registry, budgets, runtime wiring, operator actions
  agents/         one package per stage; each LLM worker = versioned prompt (prompts/*.md) + Pydantic output schema
    llm.py        OpenRouter gateway: local validation, bounded retries, escalation, budget reservation, spans
  policies/       deterministic rules: qualification gates, automation scope, algorithm rubric, evidence verification,
                  injection screening, outreach rules, jurisdiction, protected keys
  execution/      the only sending path: pre-send checks, outbox, counters, reconciliation, suppression, mailbox monitor
  integrations/   openrouter, search (exa, brave, fixture, secure fetch), hostinger, reachhunt, enrichment (interface + mock)
  algorithms/     catalogue plus small reference implementations used to compare against simpler baselines
  persistence/    PostgreSQL access, repositories, Excel import/export
  telemetry/      OpenTelemetry + OpenInference spans; business metric definitions
  api/            operator UI (FastAPI, server-rendered templates in frontend/)
```

## Workflow states

`NEW → VERIFIED → INVESTIGATING → INVESTIGATED → QUALIFYING → {QUALIFIED | ALGORITHM_ONLY | REVIEW_REQUIRED | REJECTED}`
`QUALIFIED → CONTACT_RESEARCH → {CONTACTS_READY | AWAITING_ENRICHMENT | NO_ELIGIBLE_CONTACT} → DRAFTING → {AWAITING_APPROVAL | DRAFT_NEEDS_OPERATOR} → CONTACTED → REPLIED`

- Any state can move to `BUDGET_EXHAUSTED`, `FAILED` or `CLOSED`. Resuming returns the prospect to the last checkpoint (the entry state of the interrupted stage).
- Transitions are validated against a table and applied with row locks; every change is written to `workflow_events`.
- Each stage writes its artifacts before transitioning, so a resume never repeats completed work. Sources already used for a prospect are not re-fetched or re-extracted.
- In-progress stages hold a lease. `recover_stale_leases` returns crashed work to its checkpoint.
- A stage failure is retried up to `budgets.retries` times, then the prospect goes to `FAILED`.

## Evidence model

Every extracted item carries a source URL, a date, a classification and a confidence, plus a temporal status (`CURRENT`, `HISTORICAL`, `RESOLVED`, `UNKNOWN`). The classifications are `VERIFIED_FACT`, `REPORTED_EXPERIENCE`, `SUPPORTED_INFERENCE`, `HYPOTHESIS` and `UNKNOWN`.

The model must quote the source; `excerpt_in_source` checks the quote against the stored text. Unverifiable quotes are downgraded to `HYPOTHESIS` with confidence capped at 0.3. A claim is only as strong as its usable evidence (`effective_claim_class`). Workers may cite only evidence refs that exist; outputs citing unknown refs fail validation.

## Qualification

**Automation scope** is computed from workload, not activity counts:

- `W = frequency × minutes`
- `baseline_manual = W × (1 − already automated)`
- `remaining = baseline_manual × (1 − eliminated by simplification)`
- `newly_automatable = remaining × automatable × (1 − residual review)`, counted only for activities covered by a proposed component
- `scope = Σ newly_automatable / Σ remaining`

Every manual activity must carry an estimate, so the denominator cannot be narrowed. A process whose every activity is about 100% automatable is treated as suspicious and sent to review.

The conservative scope is the exact minimum over the stated ranges (Dinkelbach iteration on a ratio of sums, checked against brute force in the tests).

**Gates**, all mandatory:

1. relevant company
2. meaningful current operational challenge
3. sufficient recent verified evidence
4. understandable process
5. feasible solution (AI only with justification)
6. incremental value beyond existing automation (components duplicating existing tools are dropped)
7. conservative scope `> 50%`
8. an outcome tied to the challenge

**Decision rules:**

| Condition | Decision |
|---|---|
| A hard gate fails | `REJECT` |
| Central scope ≤ 50% and the algorithm qualifies | `ALGORITHM_ONLY` |
| Central scope ≤ 50% and the algorithm does not qualify | `REJECT` |
| Scope uncertain, or a gate lacks information | `REVIEW_REQUIRED` |
| All gates pass | `QUALIFIED` |

The priority score is computed only for `QUALIFIED` opportunities and never changes a decision.

**Algorithm rubric** (configurable in `config/default.yaml`): six criteria scored 0–3. Scores above 1 need verified evidence; minima apply per criterion; there is a weighted threshold; a catalogue algorithm and a named simpler baseline are required.

## Playbooks and alternative designs

Operator playbooks (`agents/playbooks.py`, tables `playbooks` / `playbook_versions`) are generated by the `playbook_builder` worker
from one operator instruction and held in `playbook_drafts` until the operator confirms; confirming saves exactly the proposal shown.
They add a section to four worker prompts:
`solution_designer` (scope), `outreach_drafter` and `outreach_evaluator` (email), and `infographic_brief` (image). The
`playbook_selector` worker runs once per company after the investigation report, only when at least one playbook is ACTIVE.
It chooses one playbook (or none) and orders the viable challenges, so the processes reconstructed are those the playbook
suits. The choice is stored on `prospects.playbook_version_id` and in a `playbook_choice` artifact. A selector failure falls back to
the base prompts instead of failing the stage.

`design_scopes` produces `qualification.scopes_per_company` designs: one per reconstructed process, then alternatives. An
alternative is told the first design and must differ from it (`_differs_from`); a repeat or an unaffordable alternative is
skipped. Each design is qualified by code and stored as its own opportunity (`design_variant`). `best_qualified_opportunity`
emails the highest priority.

Previews (`agents/playbook_preview.py`) run the same design, drafting and review code on stored research. They use an
in-memory budget (`playbooks.preview_max_cost_usd`), turn recipient checks off, and write only to `playbook_previews`.

## Sending

The pre-send checks, in order:

1. Opportunity still qualified
2. Scope above threshold
3. Contact email verified, fresh and not mock (outside dry run)
4. Not suppressed on any channel
5. Evaluation passed for the exact content hash
6. Approval or AUTO_SEND authorisation exists
7. Content matches the approved hash
8. Mailbox, global and campaign limits allow it
9. Mailbox authorised and healthy
10. Campaign running, no emergency stop, live sending permitted
11. Not a duplicate (idempotency key; one initial message per recipient; one person per company per 30 days)
12. Jurisdiction rule, opt-out footer and sender identity (postal address required for live)

Reservation happens in one transaction: an advisory lock, then the mailbox row lock, then a recount, then the counter increment and the outbox row. This is tested with two threads racing for the last slot.

Emails are sent as HTML plus a plain-text part. The body is written in a small Markdown subset that is rendered deterministically and escaped, so the approved body fully determines the HTML. The infographic is attached inline (`cid:infographic`). Its SHA-256 is part of the approved content hash, and the bytes are re-hashed at send time, so a swapped or altered image blocks the send.

Outcomes:

- **ACCEPTED** consumes the approval.
- **FAILED** releases the counter.
- **UNCERTAIN** keeps the slot and the outbox row. `reconcile` searches Hostinger's `INBOX.Sent` for the message (by recipient and date, then subject and body). If found, the send becomes `ACCEPTED`. If still absent after the grace period, it becomes a retryable `FAILED`. A retry reuses the same outbox row, so one logical send can never become two.

Effective mode is the most restrictive of the environment and the campaign settings. `LIVE_SENDING_ENABLED=false` forces dry run. AUTO_SEND needs all four of:

- `OUTREACH_MODE=AUTO_SEND`
- campaign mode `AUTO_SEND`
- an operator activation record
- a critical-controls attestation less than 1 day old (the worker re-runs the tests daily; live sending needs it too)

AUTO_SEND only auto-approves recipients in countries whose policy is `allow`.

## Telemetry

Spans follow the hierarchy `campaign.run → prospect.process → stage.<name> → llm.<worker> | tool.<name> | *.decide (GUARDRAIL) | *.evaluate (EVALUATOR) | execution.*`.

- Every span carries `dentrebair.campaign_id`, `prospect_id`, `stage`, `agent`, `prompt_version`, `workflow_run_id` and, where relevant, `message_id`.
- `session.id` is set to the prospect id, so Phoenix groups a prospect's traces across retries.
- Token counts and cost come from OpenRouter's `usage` and are recorded once, on the LLM span.
- Prompts and outputs are exported as hashes unless `TELEMETRY_LOG_PAYLOADS=true`.
- `workflow_runs.trace_id` links database records to traces.

Business metrics (`telemetry/metrics.py`, shown in the UI) state their numerator, their denominator, and whether they are human-validated, model-evaluated or system-counted.

## Learning loop

The loop runs OBSERVE → IDENTIFY FAILURE → PROPOSE → EVALUATE → APPROVE → DEPLOY:

1. **Observe.** Operator corrections mark which steps were wrong.
2. **Identify failure.** `attribution.attribute` picks the earliest upstream failure. For example, missed ERP → wrong process → overstated scope → redundant proposal is attributed to technology investigation, not to email wording.
3. **Propose.** `failure_summary` ranks targets by frequency × downstream impact. The failure analyst proposes one change.
4. **Evaluate.** Prompt proposals are benchmarked against the active baseline on the dev and held-out cases in isolated schemas. Any per-case regression fails the evaluation.
5. **Approve.** The operator approves.
6. **Deploy.** Deployment writes a new ACTIVE prompt version, and rollback restores the file baseline.

Proposals that touch protected keys, or prompt text that weakens controls, are blocked before they reach evaluation.
