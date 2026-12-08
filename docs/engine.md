# New pipeline engine (`src/dentrebair/engine/`)

The five-stage pipeline of D-042, built inside the existing Python app (D-044). Phase 0 (foundation), Phase 1
(source and screen), Phase 2 (research and opportunities), Phase 3 (optional playbook) and Phase 4 (verification and
solutions) are in place. Implementation choices are recorded in D-045 to D-051.

## Layout

| Module | Role |
|---|---|
| `base.py` | `StrictModel`: Pydantic v2 with `strict=True` and `extra="forbid"`. Parse JSON with `parse_json`, so enums, dates and UUIDs arrive as JSON strings. |
| `enums.py` | Stages, task and company states, termination reasons, budget levels. A test pins them to the SQL CHECK lists. |
| `states.py` | The only code that changes a task or company state. Rejected and monitor need a reason, and every terminal task status needs a termination reason. |
| `budget.py` | Reservations on the existing `budget_ledger`, made before every paid call. |
| `gateway.py` | The single path to paid providers. Covers idempotency, bounded retries, alternatives, and "unavailable" when all fail. |
| `tasks.py` | Durable research tasks: idempotent enqueue, leased claims, restart recovery, outcomes. |
| `untrusted.py` | Screens external text and wraps it as data before it reaches any prompt. |
| `llm.py` | Structured model calls through the existing OpenRouter gateway, charged to the engine budget. |
| `providers/` | Interfaces for Places (Apify Maps), Jobs (Apify Indeed), Reviews (DataForSEO) and Search (Exa); mocks in `mocks.py`, live adapters in `apify.py`, `dataforseo.py`, `exa.py`. |
| `registry.yaml`, `registry.py` | Static archetype registry (D-030): 18 industries with Maps search terms, 8 archetypes. Industry assumptions, never company facts. |
| `identity.py` | Canonical domains, name matching, duplicate and possible-duplicate lookups (AT-10). |
| `evidence.py` | Evidence records and converters from Maps, Indeed, homepage and reviews. |
| `sourcing.py` | `source_maps` task (Maps search or place IDs) and CSV import. |
| `screening.py`, `scoring.py` | `screen` and `screen_followup` tasks; the screening schema, grounding, score, coverage and route. |
| `research.py`, `opportunities.py` | `research` task; the research output schema, claim and opportunity checks, scoring and merging. |
| `playbooks.py`, `playbooks.yaml` | Playbook router and `playbook` task; the seven versioned playbook guidance texts. |
| `verification.py` | `verify` task: selects one opportunity per company, runs the independent verifier and sets the verdict in code. |
| `solutions.py`, `economics.py` | `solution` task: solution engineering, option comparison, registry checks; economics computed by code. |
| `capabilities.yaml`, `capabilities.py` | Services and proof registry from dentrebair.com: case studies, guides, capabilities. |
| `runtime.py`, `cli.py` | Builds providers and handlers from settings; `dentrebair engine source / import / research / exception / verify / work / status`. |
| `config.py`, `repo.py` | The `engine:` block of `config/default.yaml` (protected from the learning loop), and creating campaigns and companies. |

## Tables (migration 012)

The new tables are:
- `engine_research_campaigns`, which holds a copy of the budgets taken when the campaign is created;
- `engine_companies`;
- `engine_campaign_companies`;
- `engine_research_tasks`;
- `engine_provider_calls`, which stores successful provider responses so a restarted task does not pay twice.

`budget_ledger` gains engine columns. Engine rows have `scope='engine'` and an `entry` of `reserve`, `release` or
`actual`, so `SUM(amount)` is always committed spend plus open reservations.

## Tables (migration 013)

- `engine_companies` gains the company record (website, phone, address, city, coordinates, Maps categories, the stored
  Maps record), the inferred industry and archetypes, and `identity_status` (`confirmed` or `needs_review`).
- `engine_evidence`: one row per stored excerpt, with source type, URL, publisher, date, retrieval status and a content
  hash. Reviews keep date, rating and text only.
- `engine_company_assessments`: versioned screening results with per-dimension scores, the computed score and
  coverage, the route and notes on anything that could not be collected.

## Source and screen (Phase 1)

1. **Source.** `dentrebair engine source --term "freight forwarder" --city Dubai --country AE --max 5` creates and
   starts a campaign and queues a Maps search, which is charged to the sourcing pool (about $0.008 per place).
   `dentrebair engine import FILE --campaign ID` takes a CSV with name and country plus either a place ID or a website
   whose domain resolves.
   - Duplicates (same place ID or domain) are linked to the campaign, not created again.
   - Possible duplicates (same phone, or similar name in the same city) are created as `needs_review` and not screened.
2. **Screen.** `dentrebair engine work` runs the queue. For each new company the `screen` task collects:
   - jobs from Indeed, keeping only postings whose employer and location match;
   - the homepage, where a failed fetch stores nothing;
   - the lowest-rated Google reviews, only when the company has 10 or more reviews including a 1 or 2 star;
   - Trustpilot reviews by domain.

   It then makes one model call (`prompts/engine_screening.md`). Screening makes no web search.
3. **Decide (code).** Each dimension score must cite evidence. Momentum counts only with evidence dated in the last
   90 days. The score is normalised over the known weights (V20, C20, M15).
   - Score 60 or more, with viability and complexity known: the company becomes `screened` (research next).
   - Score below 60: rejected, `deprioritised`.
   - Viability or complexity unknown, with a cited promising signal: one targeted search in a `screen_followup` task
     (research stage), then screened again. If still unknown, the company goes to `monitor` with a review date 90
     days out.
   - Viability or complexity unknown, with no signal: rejected, `insufficient_evidence`.
   - Listed as permanently closed: rejected, `inactive`.
4. `dentrebair engine status` shows spend by stage, task counts and each company's route and score.

Provider credentials: `APIFY_TOKEN`, `DATAFORSEO_LOGIN`, `DATAFORSEO_PASSWORD`, plus the existing `OPENROUTER_API_KEY`
and `SEARCH_API_KEY` (Exa). A provider without credentials is left out, and the data it would supply is recorded as
unknown.

## Research and opportunities (Phase 2)

A company routed to research gets a `research` task automatically. For companies screened before Phase 2, run
`dentrebair engine research --campaign ID`.

1. **Revalidate.** Job postings (14 days), reviews (30 days) and the homepage (90 days) past their freshness period
   are collected again. Old rows are kept as history; if collecting again fails, the stale rows are not used.
2. **Plan.** One small model call picks 3–4 priority lenses and decides whether searches are needed. When the
   evidence is enough, no search is made.
3. **Search.** At most 2 searches, capped by the research ceiling and the company's 6 searches. A result counts
   only if it ties to the company's domain, city, address or phone. Each page is stored once under a normalised URL.
4. **Analyse.** One model call returns claims, opportunities and graded gaps. Code then:
   - drops claims whose quotes are not in the cited source;
   - sets each claim's basis and caps its classification (hiring, reviews, third-party pages, industry
     assumptions, contradictions);
   - drops opportunities with no company evidence behind their current state;
   - scores each opportunity on its own and merges duplicates.
5. **Record.** Claims (`engine_claims`, `engine_claim_evidence`), opportunities (`engine_opportunities`,
   `engine_opportunity_claims`), gaps (`engine_intelligence_gaps`) and the run (`engine_company_research`) are written
   in one transaction. With opportunities the company becomes `researched`. With none it goes to `monitor`, with the
   closest weak signal and the reason ("nothing solid").

`dentrebair engine status` lists each company's opportunities with score, coverage and enrichment eligibility.

## Optional playbook (Phase 3)

Code chooses the playbook. The model can only recommend one; the recommendation is stored in
`engine_opportunities.recommended_playbook` and has no effect. Routing runs after research, and again whenever
the operator marks an exception.

**Gap kinds (D-048).** Each gap has a `kind`. The routing table in `engine.playbooks.routing` sends:

| Gap kind | Playbook |
|---|---|
| problem_awareness | PB-01 |
| recent_change | PB-02 |
| deadline | PB-06 |
| root_cause | PB-03 |
| proof_of_capability | PB-04 |
| revenue_impact | PB-05 |
| economic_justification | PB-07 |

Other kinds go to no playbook. A private gap is stored as `validation_required` with no search query.

**Which opportunity.** Candidates are tried in this order:
1. enrichment-eligible opportunities;
2. operator exceptions: `dentrebair engine exception --opportunity ID --reason "..."`;
3. automatically, the best below-threshold opportunity with an open, critical, public gap. It is marked as an
   engine exception and needs human review before outreach.

**Which playbook.** Gaps must be critical or material, open, of a routable kind, without a fresh run (30 days),
and within budget. They are grouped by playbook, and the groups are ranked by most severe gap, then more critical
gaps, then more material gaps, then lower estimated cost, then the fixed order. One activation per company per
campaign; a second request is refused.

**The `playbook` task.**
- PB-01, PB-02 and PB-06 search up to 2 times, using the queries research proposed. Results are grounded as in
  research.
- PB-03, PB-04, PB-05 and PB-07 analyse stored evidence with no searches.
- One model call returns findings tied to the gap labels.

Code then checks the output:
- It rejects a run whose playbook or opportunity ID doesn't match.
- Findings about other things are queued in `engine_unrelated_signals`.
- Findings are grounded like research claims.
- A gap is resolved only by a grounded, company-evidenced finding that is not a hypothesis. A deadline also needs
  an official or company source.
- If only the company can answer, the task ends `needs_private_info` and the gaps become `validation_required`.

Runs are stored in `engine_playbook_runs` with the version, the prompt hash, cost and duration. Findings go to
`engine_claims` with the `playbook` role.

## Verification and solutions (Phase 4)

**Which opportunity.** One per company per campaign: the one a playbook enriched, else the best enrichment-eligible
one, else the best operator exception. Verification is queued when the playbook finishes, or straight after research
when no playbook ran. `dentrebair engine verify --campaign ID` queues any that were missed.

**Verify.** The verifier is a different model family (`models.verifier`: DeepSeek V4.1 Flash, then GPT-5.6 Terra).
It sees the opportunity's claims with their quotes and excerpts, plus at most one search for an existing solution
or contradiction. It reports; code decides:

| Finding | Result |
|---|---|
| Adequate existing solution, with a quote | rejected (`adequate_solution`) |
| Core claim disproved (judged contradicted, and a grounded quote names it), no core claim confirmed | rejected (`contradicted`) |
| The verifier says contradicted, with a grounded quote | rejected (`contradicted`) |
| A verified company statement, or two confirmed claims from different evidence | supported |
| One confirmed claim | validation-first |
| Nothing confirmed | insufficient evidence: monitor |

A disproved core claim while other core claims stand confirmed, any other contradiction, and doubtful feasibility
cap the result at validation-first. Finding no contradiction is never proof. Claims judged unsupported, overstated or
contradicted stop being usable in outreach.

**Model calls.** Engine prompts end with the output model's field limits (generated from its schema), because the
provider grammar has them removed. `models.reasoning_params` sets OpenRouter's `reasoning` per tier; the verifier
uses effort low, as DeepSeek otherwise can spend all of `max_tokens` reasoning and return nothing (D-050).

**Solution.** For supported and validation-first opportunities. One model call works through question, delete,
simplify, accelerate, automate, and compares no change, process redesign, existing software, conventional automation
and AI. Code recommends the simplest option judged sufficient. Capabilities are not limited to Dentrebair's listed
services; any other is kept and marked unlisted (D-051). Proof is only case studies and guides that exist in the
registry, cited with their links and chosen for relevance; everything else is labelled proposed.

**Economics.** The model gives inputs only (low, base, high or unknown), each evidenced by a claim that states the
number or marked as an assumption. Code computes cash savings, time saved and its value (not cash), revenue recovery,
running costs, net cash and payback. Payback needs the implementation cost in `engine.solutions.implementation_cost_usd`,
which is unset until the operator gives a price.

## Budgets

Each campaign has two money pools:
- **Research:** $1, covering every stage except sourcing.
- **Sourcing:** $0.50.

Within the research pool, each company gets $0.25 and 6 web searches. Each stage also has a per-company search
ceiling: screening 0, research 2, playbook 2, verification 1, buyer 1.

$0.05 of each company's money is held back for verification and buyer discovery; the optional playbook stage
cannot spend it (AT-54).

A reservation is checked in this order: pool, company money, company searches, then the stage ceiling. Because the
global limits come first, they win over stage ceilings.

Charging rules:
- Failed attempts and retries are charged.
- When a cost is unknown, the estimate is charged, never zero.

What happens when a limit is reached:

| Limit reached | Effect | Termination reason |
|---|---|---|
| Research pool | The task stops and the campaign pauses. | `campaign_budget_exhausted` |
| Sourcing pool | Only sourcing stops. | `sourcing_budget_exhausted` |
| Company money | The task stops. Partial results are kept. | `company_budget_exhausted` |
| Company searches | The task stops. Partial results are kept. | `company_search_limit` |
| Stage ceiling | The task stops. Partial results are kept. | `stage_search_ceiling` |

## Running tasks

A worker calls `run_one(db, gateway, handlers)` repeatedly. It only claims:
- task kinds it has a handler for;
- tasks from campaigns that are `running`.

To make a task survive a restart, a handler should:
- call `ctx.save_partial(...)` after each step, which also extends the lease;
- make every paid call through `ctx.call(...)`.

`recover_stale` handles tasks whose worker stopped:
- It requeues tasks whose lease expired, after charging any reservation the dead worker left open.
- On the rerun, calls the dead worker already completed are replayed from `engine_provider_calls` at no cost.

Errors are retried up to `max_attempts`, after which the task goes to `dead_letter`. Invalid model output is retried
inside the gateway (`models.max_validation_retries`), then the task ends `failed` with `invalid_model_output`.

## Tests

`tests/test_engine_foundation.py` covers acceptance tests AT-49 to AT-53, AT-55 to AT-58 and AT-71, plus:
- the state guards;
- strict-schema behaviour;
- concurrent reservations.

`tests/test_engine_screening.py` covers acceptance tests AT-01 to AT-11, AT-65 to AT-70 and AT-72. The Apify and
DataForSEO adapters run against `httpx.MockTransport` with response shapes taken from real responses sampled on
2026-12-08.

`tests/test_engine_research.py` covers AT-12 to AT-21, AT-61, AT-63 and AT-64.

`tests/test_engine_playbooks.py` covers AT-22 to AT-30, AT-54, AT-59, AT-60 and the D-048 exceptions.

`tests/test_engine_verification.py` covers AT-31 to AT-37: verdict rules, the verification and solution tasks,
economics and the registry.

Every test uses mock providers with synthetic data and runs in the normal suite (`.venv/bin/python -m pytest`).
