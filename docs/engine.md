# New pipeline engine (`src/dentrebair/engine/`)

The five-stage pipeline of D-042, built inside the existing Python app (D-044). Phase 0 (foundation), Phase 1
(source and screen) and Phase 2 (research and opportunities) are in place. Implementation choices are recorded in
D-045, D-046 and D-047.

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
| `runtime.py`, `cli.py` | Builds providers and handlers from settings; `dentrebair engine source / import / work / status`. |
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

## Budgets

Each campaign has two money pools:
- **Research:** $1, covering every stage except sourcing.
- **Sourcing:** $0.50.

Within the research pool, each company gets $0.25 and 6 web searches. Each stage also has a per-company search
ceiling: screening 0, research 2, playbook 2, verification 1, buyer 1.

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

Every test uses mock providers with synthetic data and runs in the normal suite (`.venv/bin/python -m pytest`).
