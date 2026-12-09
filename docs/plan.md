# Dentrebair Opportunity Intelligence Engine: build plan

Status: **all decisions approved** (2026-12-08; minimum project value deliberately unset, D-037). **Stack (D-044): the Python app is evolved, not rewritten**; module paths below are Python modules under `src/dentrebair/engine/` and schemas are Pydantic strict models. **Phase 0 (foundation) is built** (2026-12-08): `src/dentrebair/engine/`, migration `012_engine_foundation.sql`, tests in `tests/test_engine_foundation.py`; implementation choices in D-045 (tables prefixed `engine_`, each phase adds its own tables). **Phase 1 (source and screen) is built** (2026-12-08): migration `013_engine_screening.sql`, `engine/sourcing.py`, `engine/screening.py`, `engine/scoring.py`, live Apify, DataForSEO and Exa adapters, CLI `dentrebair engine`, tests in `tests/test_engine_screening.py`, one live run; implementation choices in D-046 (approved). **Phase 2 (research and opportunities) is built** (2026-12-08): migration `014_engine_research.sql`, `engine/research.py`, `engine/opportunities.py`, tests in `tests/test_engine_research.py`, one live run; implementation choices in D-047 (approved). **Phase 3 (optional playbook) is built** (2026-12-08): migration `015_engine_playbooks.sql`, `engine/playbooks.py`, `engine/playbooks.yaml`, tests in `tests/test_engine_playbooks.py`; gap kinds and exceptions in D-048 (approved), implementation choices in D-049 (approved). **Phase 4 (verification and solutions) is built** (2026-12-08): migration `016_engine_verification.sql`, `engine/verification.py`, `engine/solutions.py`, `engine/economics.py`, `engine/capabilities.yaml`, tests in `tests/test_engine_verification.py`; implementation choices in D-050 (approved). **Phase 5 (sales assessment, buyer discovery, drafts and review) is built** (2026-12-09): migration `017_engine_outreach.sql`, `engine/sales.py`, `engine/buyers.py`, `engine/drafts.py`, review pages under `/engine`, tests in `tests/test_engine_outreach.py`, one live run; implementation choices in D-052 (approved). **Phase 5b (sending, replies and outcomes) is built** (2026-12-09): migration `018_engine_sending.sql`, `engine/sending.py`, the send step and outcome form on the opportunity page, tests in `tests/test_engine_sending.py`; implementation choices in D-053 (approved). The one approved live test send is still to do. **Playbook Intelligence Upgrade v2** (PRD amendment, `docs/prd-amendment-playbooks-v2.md`) is built (2026-12-09): migration `019_engine_intelligence.sql`, `engine/intelligence.py`, `engine/intelligence.yaml`, industry priorities in `engine/registry.yaml`, PB-08 to PB-11, research prompt v3, mapped-versus-executed view on the opportunity page, tests in `tests/test_engine_intelligence.py`; decisions in D-054 (approved). The four-company smoke test (D-024) waits for the operator's go-ahead.
Inputs: `PRD.md` (v1.1), `PLAYBOOKS.md`, `AI_GUARDRAILS.md`, `CLAUDE.md`, operator decisions in `docs/decisions.md`,
CR-001 (`docs/prd-cr-001-cost-optimized-pipeline.md`) and the acceptance-test catalogue (`docs/acceptance-tests.md`).

**v1.1 changes to this plan:** the pipeline is the seven CR-001 stages (D-022); companies and opportunities are scored
separately; a no-research intelligence gap assessment feeds playbook selection by relative priority (D-023); outreach
readiness L1-L3 and contact-pending are new states; budgets per D-025; Haiku by default (D-026); a static archetype
registry replaces FR-01 research for the pilot (D-030). Schema additions: `company_assessments.coverage`,
`opportunity_assessments` (score, coverage), `intelligence_gaps.severity` (critical, material, optional, private),
`opportunities.readiness` (L1-L3) and `contact_pending`, `research_tasks.termination_reason`, `evidence.fresh_until`,
`archetype_registry`. Where a section below conflicts with these, the decisions win.

**Delete-and-simplify pass (2026-12-08, D-040 to D-043):** five stages instead of seven (source, screen, research and
opportunities, optional playbook, verify and propose); Apify Google Maps sources companies and supplies the screening
record, Apify Indeed supplies hiring evidence; screening runs no web searches and scores three dimensions; gap grading is
part of opportunity discovery; the playbook priority formula is replaced by gap severity plus the routing table for the
pilot; only PB-01, PB-02 and PB-06 search; fewer states, verdicts and budget layers. Schema additions:
`companies.place_id` (unique, nullable for CSV imports), `evidence.source_type` values `maps_listing`, `job_posting`,
`review`. Sections below are updated to match.

## 1. Conflicts, ambiguities and gaps

### 1.1 Conflicts (resolved by operator; recorded in decisions.md)

| # | Conflict | Resolution |
|---|---|---|
| C1 | PRD and CLAUDE.md say "no sending"; operator keeps Hostinger sending | D-002: send only after hash-bound human approval; export also available |
| C2 | PRD proposes Anthropic, Tavily, Firecrawl | D-003: OpenRouter, Exa, own fetcher, DataForSEO |
| C3 | Guardrails: snippets are discovery only | D-004: snippets allowed as evidence, same terms as fetched pages |
| C4 | PRD 90-day signal window | D-005: 30 days, ranking only |
| C5 | PRD pilot 100 companies | D-006: 50 |
| C6 | Existing >50% automation-scope gate | D-007: dropped |
| C7 | Existing 5 playbooks vs PB-01 to PB-07 | D-008: merged |
| C8 | Existing per-company limits vs per-task contract | D-009: per task |

### 1.2 Conflicts still open (need approval, §9)

| # | Conflict | Proposed smallest resolution |
|---|---|---|
| C9 | PRD lists Docker Compose; Docker is not installed | Local PostgreSQL 16 (installed) for MVP; add a Compose file only when deploying |
| C10 | FR-10 "public business email if available" vs the existing email finding (Reacher pattern check, ReachHunt) | Keep both as *verification* providers: a found address is stored as `verified` only with a provider result, otherwise `unverified`; never shown as verified when guessed |
| C11 | Existing workflow image (infographic) is not in the PRD | Keep it only as a PB-04 value-first artifact, created and verified before it can be mentioned |
| C12 | Existing reply monitoring (mailbox polling, opt-out detection) is not in the PRD; FR-13 is manual feedback | Port it with sending (Phase 5b); replies prefill FR-13 outcomes, operator confirms |

### 1.3 Ambiguities (proposed defaults, §9)

- **A1 Company ranking aggregation** (FR-08 "requires approval").
- **A2 Expected information value** inputs (importance, resolvability, decision impact): who scores them and on what scale.
- **A3 Desire / Urgency / Trust scales**: not defined. Proposal: each 0-10 or null, with evidence IDs, same coverage convention as FR-03.
- **A4 Qualification scoring**: the LLM proposes each dimension score with evidence; code computes the weighted score, coverage and route. The LLM never computes the total.
- **A5 Monitor**: what brings a company back. Proposal: a review date set at routing, plus manual "research again".
- **A6 Industry knowledge freshness**: proposal: a component is stale after 180 days.
- **A7 Master configuration says "all relevant industries"** while the PRD seeds 18 industries. Proposal: seed the 18 as the industry list, all enabled; the operator narrows per campaign.

### 1.4 Gaps

- **G1 Sending controls** (because of D-002): suppression list, unsubscribe footer, jurisdiction rules (DE blocked, several "review"), mailbox and daily limits, reconciliation of ambiguous sends. All exist in the Python app and are ported, not redesigned.
- **G2 Data retention and deletion**: unspecified. Proposal: delete-on-request by company or contact (cascades evidence links, keeps an audit stub); fetched page text kept 12 months.
- **G3 Capability registry content** (FR-09): needs the operator's real prerequisites, integrations, limitations and **proof** per capability. Without proof, Trust can only come from a value-first artifact.
- **G4 Minimum project value** (PRD §2): needs a number.
- **G5 Data to carry over**: the master configuration and the 5 playbook prompts. The current database holds no real sent messages and no suppressions, so nothing else needs migrating.

## 2. Requirement traceability

| Req | Module(s) | Key acceptance tests (PRD §7) | Phase |
|---|---|---|---|
| FR-01 Industry knowledge | `modules/industries` | refresh only missing or stale components; industry pattern never stored as company fact | 1 |
| FR-02 Company discovery | `modules/companies` (Maps sourcing, CSV import, identity, dedupe on place ID and domain) | duplicate and similarly named companies; invented URL; unknown headcount kept; CSV validated like discovery | 1 |
| FR-03 Rapid qualification | `engine/scoring/qualification.py` | three dimensions (D-043); viability and complexity required, momentum optional and never low by absence; no known weights → null; hard exclusions | 1 |
| FR-04 Company intelligence | `modules/intelligence` (lens tag per claim; 3–4 priority lenses guide searches), `modules/evidence` | claim classification; hiring misread; industry assumption misclassified; contradictory sources | 2 |
| FR-05 Opportunities | `modules/opportunities` | zero opportunities; several independent ones; merge on same process + constraint + outcome | 2 |
| FR-06 Adaptive research | `engine/router.py` (gap severity + routing table: D-041), `playbooks/` (PB-01, PB-02, PB-06 research; PB-03, PB-04, PB-05, PB-07 analysis templates: D-042), `modules/verification` | selective activation; early stop; budget exhaustion; drift; repeated task reuses fresh result; already solved; stale source; local language; private info → validation_required | 3, 4 |
| FR-07 Sales intelligence | `modules/sales` | absent urgency allowed; buyer state unknown until evidenced; each routing outcome | 5 |
| FR-08 Ranking | `engine/scoring/ranking.py` | normalisation and coverage; no bypass of verification; null on zero denominator; 30-day tier (D-005) | 5 |
| FR-09 Solution engineering | `modules/solutions`, `modules/capabilities` | non-AI alternative compared; unsupported ROI blocked; arithmetic recalculated by code | 4 |
| FR-10 Buyer discovery | `modules/buyers`, `providers/email-verify` | fabricated contact rejected; guessed address never `verified` | 5 |
| FR-11 Outreach | `modules/outreach`, `providers/mail` (D-002) | unsupported claim blocked; no approval → no send/export; suppression rechecked; edit creates version and voids approval | 5, 5b |
| FR-12 Cost and reliability | `jobs/`, `modules/budget`, `providers/*` | 100% budget enforcement; restart recovery; provider failure; idempotency; invalid JSON bounded retry | 0, 3 |
| FR-13 Feedback | `modules/feedback` | each outcome type; prompt or weight change needs a new version | 6 |
| Guardrails | `security/` (URL validation, SSRF, sanitise, injection screen), `modules/verification` | prompt injection; invented URL; snippet rules (D-004) | 0, 2, 4 |

## 3. Database (PostgreSQL `dentrebair`, new tables via SQL migrations 012+; existing sending, approval, suppression, budget and audit tables reused: D-044)

PRD §5 tables, plus the ones sending and budgets need. All IDs UUID; `created_at`/`updated_at` everywhere; JSONB for
structured outputs; indexes on status, date, company and opportunity.

- **Reference**: `industries`, `industry_profiles` (component, version, citations, refreshed_at), `archetypes`, `capabilities`, `settings` (master configuration, versioned).
- **Companies**: `companies` (name, legal_name, canonical_domain unique, country, employee_range, employee_status, state, verification_status, discovery_mode), `company_industries`, `company_archetypes`, `company_assessments` (FR-03, versioned: dimension scores, weighted score, coverage, route).
- **Research**: `research_campaigns`, `campaign_companies`, `research_runs`, `research_tasks` (task contract: playbook_version_id, objective, scope, limits, status, idempotency_key, cost, duration), `playbooks`, `playbook_versions`, `playbook_runs`, `opportunity_playbooks`.
- **Evidence**: `evidence` (url, source_type, publisher, title, published_at nullable, retrieved_at, retrieval_status `fetched/snippet/api`, excerpt, content_hash, reliability), `claims` (text, classification, lens), `claim_evidence` (relation `supports/contradicts`), `evidence_entities`.
- **Opportunities**: `opportunities` (category, process, current/desired state, gap, awareness, value hypothesis, state), `opportunity_claims`, `intelligence_gaps`, `solutions`, `economic_models` (Desire, Urgency, Trust and readiness are columns on `opportunities`: D-042).
- **Outreach**: `contacts`, `contact_emails` (verification status), `opportunity_contacts`, `outreach_drafts` + `draft_versions` (content hash), `approvals`, `mailboxes`, `send_attempts` (Hostinger request, outcome, reconciliation), `suppression_list`, `feedback`.
- **Operations**: `budget_ledger` (reservation, actual, scope), `provider_usage`, `search_cache`, `jobs` (queue tables), `audit_logs`.

## 4. State transitions (enforced in one module; LLM output never changes state)

**Company** (D-042): `new → screened | rejected`; `screened → researched | monitor | rejected`; `researched → monitor |
rejected` (or stays `researched` with its opportunities); `monitor → screened` (review date reached or operator request).
Guards: `new` requires an identity record (Maps place ID, or a CSV row whose domain resolves); `rejected` and `monitor`
require a termination reason (deprioritised, insufficient evidence, inactive, duplicate, excluded).

**Opportunity** (D-042): `candidate → ready_for_review | monitor | rejected`; `ready_for_review → approved` (human only)
`→ sent` (confirmed Hostinger send or user record) `→ closed` (outcome recorded: converted, declined, no response,
wrong contact and the FR-13 list); any open state `→ rejected`. Readiness (L1, L2, L3) and `contact_pending` are
attributes, not states. Guards: `ready_for_review` requires a verification verdict of supported (L2/L3) or
validation-first hypothesis (L1); `approved` requires a human approval on the current draft hash. Which stage an
opportunity has reached is read from its job and task records.

**Research task** (separate from business state): `queued → running → completed | stopped_budget |
stopped_no_progress | needs_private_info | failed → (retry, bounded) | dead_letter`; `cancelled` from queued or running.

## 5. Provider interfaces (each with a mock adapter whose records carry `is_mock: true`)

| Interface | Live adapter | Notes |
|---|---|---|
| `PlacesProvider.search(term, city) / byPlaceIds(ids)` | Apify Google Maps (D-040) | details and contacts on, 5 newest reviews, reviewer data off, paid add-ons off; waits for a terminal run status; cost from charged events |
| `JobsProvider.byCompany(name, country)` | Apify Indeed (D-040) | keeps a job only when employer name and location match the company; `gb` → `uk` |
| `SearchProvider.search(req)` | Exa | `site:` → `includeDomains`; cost from response; cached 7 days |
| `ExtractionProvider.extract(url)` | own fetcher | SSRF-safe, redirect and scheme checks, robots.txt, size and time limits; blocked domains → snippet only |
| `ReviewsProvider.fetch(req)` | DataForSEO | Google `sort_by: lowest_rating`, only when Maps shows 10+ reviews and at least one 1★/2★ (D-041); Trustpilot by domain; async task, poll `task_get` |
| `LLMProvider.generateStructured(req)` | OpenRouter | Pydantic strict model → JSON schema; bounded retries on invalid JSON; cost from response |
| `EmailVerifier.verify(addr)` | Reacher, ReachHunt | verification only; never invents addresses |
| `MailProvider.send / searchSent` | Hostinger | `max_retries = 0`; timeout or 500/502/504 → UNCERTAIN → reconcile via Sent search |
| `PlaybookExecutor.execute(task, ctx)` | internal | runs one bounded PB-01, PB-02 or PB-06 task through the providers above |

## 6. Structured schemas (Pydantic v2 strict, versioned, unknown fields rejected)

`CompanyRecord`, `IdentityCheck`, `QualificationAssessment` (three dimensions, D-043; per-dimension `{score 0-10 | null, rationale, evidence_ids}`),
`Evidence`, `Claim` (classification enum: verified_fact, reported_claim, inference, hypothesis, estimate; one lens tag;
D-041), `Opportunity` (with Desire, Urgency, Trust fields), `IntelligenceGap`, `ResearchTask` (the task contract in
AI_GUARDRAILS), `PlaybookResult` (the PLAYBOOKS.md common schema, with typed findings and failure variants),
`VerificationVerdict` (supported, validation_first_hypothesis, insufficient_evidence, contradicted; counterargument,
contradicting evidence IDs, alternatives, invalidation conditions), `SolutionDesign`, `EconomicModel` (low/base/high,
assumptions; numbers recomputed by code), `BuyerContact`,
`OutreachDraft` (≤ 80 words by default, approved claim IDs only). Cost and duration fields are filled by the
application, never by a model. Mismatched company or opportunity IDs fail validation.

## 7. Security and budget controls

- **Budgets**: estimated spend is reserved in a transaction before each provider call and reconciled with actual cost; caps at task, opportunity, company and campaign level; a campaign pauses when its budget is exhausted; overruns are shown, not hidden. Limits are enforced by the tool layer, not by prompts.
- **Research bounds** (D-041, D-042): company $0.25, campaign $1, campaign sourcing $0.50; search ceilings per company: screening 0, research 2, playbook 2, verification 1, buyer 1; 0–1 playbook task per company in the pilot, on its best opportunity; page and token limits per stage; stop on no progress; no recursion; unrelated signals queued separately, never added to the active scope.
- **Untrusted content**: every fetched or returned text is screened for injection and wrapped as data before any prompt; HTML sanitised; URLs validated; private and link-local addresses blocked.
- **Access**: the app binds to loopback and serves only this machine (D-044); single-user login and CSRF protection are added if it is ever exposed; server-side secrets only (never in prompts, URLs or logs), audit log of every state change, approval and send, rate limits on API routes.
- **Sending** (D-002): live switch off by default; approval bound to the content hash; suppression, jurisdiction and limits rechecked at send time; ambiguous outcomes reconciled before any retry.

## 8. Phases and dependencies

| Phase | Builds | Done when | Depends on |
|---|---|---|---|
| 0 Foundation gaps (**done 2026-12-08**) | `engine/` package, strict Pydantic base model, migrations for the new tables, provider interfaces with mocks for Apify and DataForSEO, budget reservation before each paid call on the existing ledger, termination reasons; reuse existing jobs, audit, config and security utilities (D-044) | budget, restart, idempotency and injection tests pass | — |
| 1 Source and screen (**done 2026-12-08**, D-046) | static archetype registry with Maps search terms (D-030), Apify Maps sourcing and Indeed (D-040), CSV import, identity, dedupe on place ID and domain, homepage fetch, conditional DataForSEO reviews, three-dimension screening (D-043), master configuration and carried-over data | screened companies flow through on fixtures and one live run | 0 |
| 2 Research and opportunities (**done 2026-12-08**, D-047) | evidence store, claims with lens tags, up to 2 research searches, opportunity discovery and merging, gap grading | several independent opportunities per company; zero allowed | 1 |
| 3 Optional playbook (**done 2026-12-08**, D-048, D-049) | PB-01, PB-02, PB-06 as research tasks and PB-03, PB-04, PB-05, PB-07 as analysis templates (your prompts merged: D-008), gap-severity router (D-041), task contract, stop rules, 0–1 task in the pilot; prompts versioned in git (editor deferred) | bounded execution proven: limits, early stop, drift and repeat tests pass | 2 |
| 4 Verification and solutions (**done 2026-12-08**, D-050) | independent verifier, bias checks, economics (code-computed), solution engineering, capability registry | unsupported claims blocked; arithmetic and ROI tests pass | 3 |
| 5 Sales, ranking, buyers, outreach review | Desire/Urgency/Trust, FR-08 ranking with 30-day tier, buyer discovery, drafts, approval, export | drafts only from verified claims; approval and suppression tests pass | 4 |
| 5b Sending | connect the new drafts to the existing Hostinger sending: send, reconcile, limits, jurisdictions, reply monitoring | dry-run and reconciliation tests pass; one approved live test send | 5 |
| 5c Images (deferred, D-041) | workflow image generation with the staged, self-improving checks (D-016); built only after the pilot shows reply rates | stage switching and fallback tests pass on fixtures | 5 |
| 6 Evaluation and pilot | first pilot: 4 operator-supplied companies, $1, no images (D-017); then the 50-company pilot; metrics; old pipeline modules and tables deleted (D-044) | reported metrics with sample sizes and measured cost per company | 5b |

## 9. Decisions (approved 2026-12-08 unless marked open)

1. **Job queue**: the existing PostgreSQL-backed job handling in the Python app (D-044; pg-boss no longer applies).
2. **Login**: deferred while the app serves only this machine; if exposed, single operator, password stored as a hash, session cookie (D-044).
3. **No Docker for MVP** (C9): local PostgreSQL 16.
4. ~~Snippet safeguard~~: declined 2026-12-08 (D-004).
5. **Company ranking (A1)**: rank first by the 30-day tier, then `0.7 × best opportunity score + 0.2 × company qualification score + 0.1 × buyer access`; additional independent opportunities break ties; raw counts never summed.
6. ~~Expected information value (A2)~~: deferred (D-012); routing table used instead.
7. **Budgets**: company $0.25, campaign $1, campaign sourcing $0.50 (D-025, D-040, D-041). The 50-company budget is set from the pilot's measured costs. Measured so far: Apify Maps about $0.005–0.008 per company, Indeed $0.001–0.002 (D-040); research, model and verification costs are still projections.
8. ~~Capability registry and proof (G3)~~: seeded from dentrebair.com (D-013): 5 named case studies, 11 guides, process review.
9. **Minimum project value (G4)**: **open**, needs a number from the operator.
10. ~~Workflow image (C11)~~: images follow the self-improving check design (D-016); none in the first pilot (D-017).
11. **Reply monitoring (C12)**: port with sending in Phase 5b.
12. **Retention (G2)**: delete on request; fetched page text kept 12 months.
13. **Models**: keep the current OpenRouter tiers (light for extraction and selection, reasoning for analysis, a different model family for verification so the verifier is not the same model checking itself).

## 10. Conflicts raised 2026-12-08 (all resolved the same day with the proposed resolutions: D-032 to D-037)

| ID | Conflict | Affects | Proposed resolution |
|---|---|---|---|
| OC-1 | D-019 says verification uses a **different model family** so the verifier is not checking its own work; D-026 makes Haiku the default and compares Haiku with Sonnet (both Anthropic) on contradiction assessment | Phase 4 | Keep Haiku as the default generator, but run verification on a cheap non-Anthropic model (DeepSeek V4.1 Flash, $0.05/M input) so independence holds at almost no cost; include it in the comparison |
| OC-2 | The Haiku vs Sonnet comparison (D-026) on three tasks for four companies is estimated at about $0.25-0.30 (Sonnet input $2/M), while research alone may use $0.70-0.96 of the $1 | Pilot | Run the comparison on the companies that reach opportunity discovery only, and if the total would pass $1, ask for a separate evaluation budget of about $0.30 instead of cutting research |
| OC-3 | All four pilot industries are B2B, so most companies take the searches-first path (D-015); the reviews-first path and DataForSEO may not be exercised | Pilot | Accept for this pilot (equipment rental and facility management may still have Google listings); test the reviews path with fixtures |
| OC-4 | D-024 asks for companies "representing" four industries, including ones with little public information or existing automation; it does not say who selects them or in which countries | Pilot | The operator supplies them, or I propose candidates using my own web search (outside the product budget) for approval; countries limited to those whose sending rules are `allow` (IN, US, GB, AE, SG) |
| OC-5 | CR-001 allows one extra screening search for promising low-coverage companies; D-025 sets the screening ceiling at 2 | Phase 1 | The exception search is allowed as long as the company stays within 8 searches and $0.25 (global limits win, per D-025). Built as a research-stage task (D-046): screening stays at 0 searches |
| OC-6 | Minimum project value (PRD §2) still has no number | Phase 4 | Operator to set; until then no opportunity is excluded on value |
