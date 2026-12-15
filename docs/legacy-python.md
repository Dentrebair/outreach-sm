# Shared modules outside the engine

The original seven-stage pipeline (campaigns, prospects, its agents, orchestrator and Approvals, Learning and Playbooks
pages) was removed in D-118. Its tables and rows stay in the database. What is left outside `src/dentrebair/engine/`
is shared infrastructure the engine uses. The pipeline itself is described in `docs/engine.md`.

## What is left

| Folder | Role |
|---|---|
| `api/` | The operator web app: `app.py` builds it, `web.py` holds the shared request helpers, `routes/` has one module per area, `auth.py` the sign-in (D-065). |
| `agents/llm.py`, `agents/prompts.py` | The OpenRouter model gateway (and the scripted one tests use) and prompt loading. |
| `execution/` | Mailboxes and daily counts, the email renderer and signature, suppression, and the mailbox monitor (replies, bounces, opt-outs, health). |
| `integrations/` | Hostinger mail, OpenRouter, ReachHunt, FullEnrich (D-120), Reacher, Exa and Brave search, and the secure page fetcher. |
| `orchestrator/runtime.py`, `tools.py`, `budget.py` | Builds the shared runtime: settings, database, guarded tools with permissions, the shared budget. |
| `persistence/` | The database wrapper and the audit log and system controls (`repo.py`). |
| `policies/` | Prompt-injection screening, jurisdiction checks and text normalising. |
| `telemetry/` | Tracing, provider usage, alerts and the Usage page's reports. |

## Mandatory controls

These are enforced in code and pinned by tests marked `critical`. A change that touches one keeps its test green; a
new control gets a `critical` test.

- **Approval binds to a content hash.** Any edit makes a new draft version and voids its approval.
- **Ambiguous send means reconcile.** Timeouts and 500/502/504 from Hostinger become UNCERTAIN; the Sent folder is searched before any retry. Communication tools are registered with `max_retries=0`.
- **Least privilege.** Tool access comes from `PRINCIPAL_PERMISSIONS` in `orchestrator/tools.py`.
- **Web content is data.** Retrieved text passes through `policies/injection.screen` and `wrap_untrusted` before any prompt.
- **Fetching stays public.** `integrations/search/fetch.py` refuses any host that resolves to a non-public address, and re-checks every redirect.

## Working here

- Tests run against `dentrebair_test` and drop its `public` schema; the conftest guard refuses any database whose name lacks `test`.
- Schema changes go in a new numbered file under `migrations/`; applied files are never edited.
- Build integrations from the provider's own docs and one real response (`dentrebair check <provider>`). Mocks and fixtures carry `is_mock` / `FIXTURE` markers so they are never mistaken for live data.
- `DRY_RUN` is the development mode: keep `LIVE_SENDING_ENABLED=false` unless the operator has authorised live sending.
