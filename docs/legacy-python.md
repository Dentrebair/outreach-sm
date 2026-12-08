# Legacy Python app (being replaced, see CLAUDE.md)

Business-opportunity research and evidence-backed outreach. Python 3.12, Pydantic, PostgreSQL, OpenRouter, Hostinger Mail API, OpenTelemetry → Phoenix.

## Architecture

Seven stages, one deterministic orchestrator (`src/dentrebair/orchestrator/`). LLM workers (`agents/*/stage.py`, prompts in `prompts/*.md`) produce schema-validated artifacts only; deterministic code in `policies/` decides, and `orchestrator/state.py` owns every state transition. Stage 6 lives in `execution/` and is the sole path to sending. Design notes: `docs/architecture.md`; verified provider facts and open dependencies: `docs/integrations.md`.

## Mandatory controls

These are enforced in code and pinned by tests marked `critical`. A change that touches one keeps its test green; a new control gets a `critical` test.

- **Decisions are deterministic.** Qualification (`policies/qualification.py`), scope maths (`policies/automation_scope.py`) and the 12 pre-send checks (`execution/service.py`) run as Python. A model output feeds them; it never replaces them.
- **Threshold is strict.** Conservative scope must be `> 50`; exactly 50 fails. Ceilings 20/mailbox and 60/day are validated at settings load.
- **Evidence is quoted, then verified.** A claim counts as evidence only when its excerpt is found in the stored source text; otherwise it is downgraded to HYPOTHESIS.
- **Approval binds to a content hash.** Any edit creates a new version and invalidates approval (`execution/messages.py`).
- **Ambiguous send → reconcile.** Timeouts and 500/502/504 from Hostinger become UNCERTAIN; the Sent folder is searched before any retry. Communication tools are registered with `max_retries=0`.
- **Least privilege.** Tool access comes from `PRINCIPAL_PERMISSIONS` in `orchestrator/tools.py`; only `execution` holds `EMAIL_SEND`.
- **Web content is data.** Retrieved text passes through `policies/injection.screen` and `wrap_untrusted` before any prompt.
- **Learning stays inside the fence.** `policies/protected.py` blocks proposals that touch thresholds, verification, sending or permissions.

## Working here

- Tests run against `dentrebair_test` and drop its `public` schema; the conftest guard refuses any database whose name lacks `test`.
- Schema changes go in a new numbered file under `migrations/`; applied files are never edited.
- Build integrations from the provider's own docs and one real response (`dentrebair check <provider>`). Mocks and fixtures carry `is_mock` / `FIXTURE` markers so they are never mistaken for live data.
- `DRY_RUN` is the development mode: keep `LIVE_SENDING_ENABLED=false` unless the operator has authorised live sending.
