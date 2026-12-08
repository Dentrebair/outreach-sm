# New pipeline engine (`src/dentrebair/engine/`)

The five-stage pipeline of D-042, built inside the existing Python app (D-044). Phase 0 (foundation) is in place;
no stage logic exists yet. Implementation choices are recorded in D-045.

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
| `providers/` | Interfaces for Places (Apify Maps), Jobs (Apify Indeed), Reviews (DataForSEO) and Search (Exa), plus mocks. Live adapters arrive in Phase 1. |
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

Every test uses mock providers with synthetic data and runs in the normal suite (`.venv/bin/python -m pytest`).
