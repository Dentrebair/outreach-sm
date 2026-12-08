# Claude Code — project instructions
Read PRD.md, PLAYBOOKS.md and AI_GUARDRAILS.md before coding. PRD is product source of truth; guardrails are mandatory. If requirements conflict, record issue, propose smallest resolution and request approval for material changes. Do not silently expand scope.

## Invariants
Company-first only; multiple opportunities per company and multiple playbooks per opportunity; evidence independent of claims; industry context not company fact; deterministic orchestration/scoring/state; strict runtime schemas; bounded research; human-approved outreach; no sending. Unknowns allowed. No fabricated evidence, contacts, API capabilities, credentials or test results.

## Engineering
Python 3.12, Pydantic v2 strict mode (`strict=True`, `extra="forbid"`), PostgreSQL with plain SQL migrations (D-044 replaces the original strict TypeScript, Zod and Prisma), durable jobs, provider interfaces, transactional budgets, idempotency, server-side secrets, authentication, audit logs. Mock providers and synthetic fixtures until approved credentials. Verify current official dependency documentation. No unapproved paid integrations, autonomous agents, multi-tenancy, independent event/capability discovery or extra infrastructure. Record decisions in docs/decisions.md. Each phase requires acceptance tests, failure handling, reproducible migrations and documentation. Report actual commands/results and limitations.

## Initial task (run before implementation)
Act as principal software architect and AI systems engineer. Read all four files. Identify conflicting, ambiguous and missing requirements. Produce requirement traceability matrix mapping FR IDs to modules and tests; propose database schema, explicit state transitions, provider interfaces, structured schemas, security and budget controls, phase dependencies and implementation plan. Identify decisions needing approval, including provider pricing/capabilities, ranking aggregation, service registry and research budgets. Present plan before Phase 0. After approval implement only authorized phase. Do not claim tests passed unless executed.

## Approved deviations and transition
Operator-approved departures from PRD.md, PLAYBOOKS.md and AI_GUARDRAILS.md are recorded in `docs/decisions.md` and take precedence where they apply (sending via Hostinger, providers, snippet evidence, limits). The existing Python app (`src/dentrebair/`) is evolved, not rewritten (D-044): the new pipeline goes in `src/dentrebair/engine/` and reuses the tested sending, approval, suppression, budget, audit and provider code; old pipeline modules are deleted after the pilot. Operating notes for the current app are in `docs/legacy-python.md`; the new pipeline is described in `docs/engine.md`.
