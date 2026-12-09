# Acceptance tests (PRD v1.1, with D-040 to D-043)

The tests each phase of the new pipeline (`src/dentrebair/engine/`, D-044) must make pass, written with pytest. Phase 0's tests are implemented in
`tests/test_engine_foundation.py`, Phase 1's in `tests/test_engine_screening.py`, Phase 2's in `tests/test_engine_research.py`, Phase 3's in `tests/test_engine_playbooks.py`, Phase 4's in `tests/test_engine_verification.py` and Phase 5's in `tests/test_engine_outreach.py` (all passing on 2026-12-09); the rest are not implemented yet. A test is "done" only when it runs in CI against the code, with
synthetic fixtures labelled as such. Source: PRD §7 (v1.0), CR-001 §19, and operator decisions (D-xxx).

## Screening and company scoring

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-01 | Company has limited public information | Unknown dimensions stay null; no automatic negative score | CR §19, D-022 | 1 (done) |
| AT-02 | No dimension assessed | Company score is null, not 0 | D-022 | 1 (done) |
| AT-03 | Score 65; viability and complexity evidenced | Proceeds to research | CR §19, D-022, D-043 | 1 (done) |
| AT-04 | Score 55; viability and complexity evidenced | Deprioritised; no further paid research; reason recorded | D-022, D-043 | 1 (done) |
| AT-05 | Viability or complexity missing, with a specific promising signal | Exactly one targeted search, then research, or monitor/manual review if still missing | D-022, D-043 | 1 (done) |
| AT-06 | Viability or complexity missing, without a promising signal | Insufficient evidence; stop; reason recorded | D-022, D-043 | 1 (done) |
| AT-07 | Few or no reviews; plain website | Score unaffected by review count or site quality | CR §3, D-015 | 1 (done) |
| AT-65 | No dated activity in the last 90 days (no matched jobs, owner updates or recent reviews) | Momentum is null, not low; company can still proceed on viability and complexity | D-043 | 1 (done) |
| AT-66 | Solution fit, existing expenditure or buyer accessibility offered at screening | Rejected by the schema; assessed later in the opportunity score and ranking | D-043 | 1 (done) |
| AT-08 | 10+ Maps reviews with at least one 1★ or 2★ | DataForSEO lowest-rated reviews pulled at screening; with no 1★/2★ or fewer than 10 reviews, not pulled | D-015, D-041 | 1 (done) |
| AT-09 | Any company at screening | Zero web searches; evidence from the Maps record, Indeed, homepage and conditional reviews only | D-041, D-042 | 1 (done) |
| AT-10 | Duplicate and similarly named companies | Deduplicated by Maps place ID and canonical domain; ambiguous matches to manual review | PRD §7, D-042 | 1 (done) |
| AT-11 | Invented or unreachable URL | Rejected; never stored as evidence | PRD §7 | 1 (done) |

## Intelligence, evidence and opportunities

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-12 | Same source requested by several stages | Cached evidence reused while fresh (D-029) | CR §19 | 2 (done) |
| AT-13 | Eight lenses can be filled from existing evidence | No extra searches | CR §19 | 2 (done) |
| AT-14 | Industry assumption presented as company fact | Classified as assumption; blocked from outreach claims | PRD §7, D-030 | 2 (done) |
| AT-15 | Hiring post read as proof of inefficiency | Classified as advertised hiring only | PRD §7 | 2 (done) |
| AT-16 | Contradictory sources | Contradiction recorded; claim not verified | PRD §7 | 2 (done) |
| AT-17 | Score 90 but no credible opportunity | Zero opportunities; no outreach | CR §19 | 2 (done) |
| AT-18 | Score 65 with a high-value opportunity | Opportunity qualifies on its own score | CR §19 | 2 (done) |
| AT-19 | Two opportunities with the same constraint and outcome | Merged | PRD FR-05 | 2 (done) |
| AT-20 | Stale evidence by type (job post > 14 days, review set > 30 days) | Revalidated before use; history kept | D-029 | 2 (done) |
| AT-21 | Local-language source | Read and quoted in the original; excerpt verified | PRD §7 | 2 (done) |

## Design ideas adopted from last30days (D-038)

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-61 | A result about a different company with the same name | Not stored as this company's evidence (no domain, address, city or phone match) | D-038 | 2 (done) |
| AT-62 | A person matching only by name | Not accepted as buyer without a company-domain email, employer on profile, or listing on the company site | D-038 | 5 (done) |
| AT-63 | The same page found by several stages under different URLs (tracking codes, `www.`, trailing slash) | Stored and paid for once; richest copy kept; counted once as evidence | D-038 | 2 (done) |
| AT-64 | Evidence too thin for any opportunity | "Nothing solid" result with the closest weak signal and the reason; no invented opportunity | D-038 | 2 (done) |

## Sourcing providers (D-040)

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-67 | Indeed name search returns jobs from other employers, or from the same name in another region | Discarded; only employer-and-location matches stored as evidence | D-038, D-040 | 1 (done) |
| AT-68 | Apify run reports `READY` or `RUNNING` when first polled | Code waits for a terminal status before reading results; cost taken from charged events after the run | D-040 | 1 (done) |
| AT-69 | Maps input with leads, social profiles or lead-email verification switched on | Rejected before the run (each costs $0.10 per result on the FREE plan) | D-040 | 1 (done) |
| AT-70 | Country GB sent to Indeed | Mapped to `uk`; any unsupported country returns unknown, not an error loop | D-040 | 1 (done) |
| AT-71 | Campaign sourcing budget exhausted | Sourcing stops; research budgets of already sourced companies unaffected | D-040 | 0 (done) |
| AT-72 | Maps review data | Reviewer names never stored; only date, rating and text | D-040 | 1 (done) |

## Opportunity gaps and playbooks

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-22 | Existing evidence resolves the gap | Zero playbook activations | CR §19 | 3 (done) |
| AT-23 | Several gaps map to playbooks | The playbook for the most severe public gap (critical before material) is chosen | CR §19, D-041 | 3 (done) |
| AT-24 | Only optional or private gaps, or no budget left | No playbook runs | D-041 | 3 (done) |
| AT-25 | PB-03, PB-04, PB-05 or PB-07 selected | Runs as an analysis template on existing evidence with zero searches | D-042 | 3–4 (done) |
| AT-26 | Pilot: second activation requested | Refused by code | D-023 | 3 (done) |
| AT-27 | LLM recommends a playbook | Code decides; LLM cannot activate | D-023 | 3 (done) |
| AT-28 | Gap is private | No public research for it | CR §8 | 3 (done) |
| AT-29 | Drift: task returns unrelated claims or mismatched IDs | Rejected; unrelated signal queued separately | PRD §7, guardrails | 3 (done) |
| AT-30 | Repeated fresh task | Prior result reused | PRD §7 | 3 (done) |

## Verification, solution and outreach

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-31 | Company already has an adequate solution | Opportunity rejected or reframed | CR §19 | 4 (done) |
| AT-32 | Evidence contradicts the opportunity | Reassessed or rejected; cannot reach outreach | CR §19 | 4 (done) |
| AT-33 | No contradicting evidence found | Not treated as proof | CR §11 | 4 (done) |
| AT-34 | Financial data unavailable | Labelled assumptions or unknown; no invented figures | CR §19 | 4 (done) |
| AT-35 | Arithmetic or unsupported ROI in a model output | Recomputed by code; unsupported ROI blocked | PRD §7 | 4 (done) |
| AT-36 | Case study does not exist | Never claimed; only registry items (D-013). Services outside the listed ones are kept but marked unlisted (D-051) | CR §19 | 4 (done) |
| AT-37 | Proof artifact not yet created | Labelled proposed | CR §12 | 4 (done) |
| AT-38 | No genuine urgency | L1 or L2 outreach allowed; urgency unknown/absent | CR §19 | 5 (done) |
| AT-39 | L3 requested without timing or proof | Readiness capped at L2 | D-022 | 5 (done) |
| AT-40 | Verified email not found | Contact-pending; draft kept; not ready for delivery | CR §19 | 5 (done) |
| AT-41 | Guessed email | Never marked verified | PRD FR-10 | 5 (done) |
| AT-42 | Fabricated contact | Rejected | PRD §7 | 5 (done) |
| AT-43 | Draft over 80 words or with unapproved claims | Blocked | PRD FR-11 | 5 (done) |
| AT-44 | Edit after approval | New version; approval void | D-002 | 5 (done) |
| AT-45 | User has not approved | No delivery status, no send | CR §19, D-027 | 5b |
| AT-46 | Suppressed recipient or blocked jurisdiction at send time | Send refused | D-027 | 5b |
| AT-47 | Hostinger timeout or 5xx | UNCERTAIN; Sent folder reconciled before any retry | D-002 | 5b |
| AT-48 | Email verified more than 7 days ago | Re-verified before sending | D-029 | 5b |

## Budgets, reliability and security

| ID | Scenario | Expected result | Source | Phase |
|---|---|---|---|---|
| AT-49 | Company budget ($0.25) exhausted | Paid research stops; partial results kept; status returned | CR §19, D-025 | 0 (done) |
| AT-50 | Campaign budget ($1) exhausted | Campaign pauses | D-025 | 0 (done) |
| AT-51 | Stage ceiling vs global limit | Global search and money limits win | D-025 | 0 (done) |
| AT-52 | Retries and contact verification | Counted toward budgets | D-025 | 0 (done) |
| AT-53 | Equivalent search from another module | Counted; cannot bypass stage limits | CR §14 | 0 (done) |
| AT-54 | Verification and buyer budget protection | Earlier stages cannot spend the reserve | D-025 | 3 (done) |
| AT-55 | Provider failure | Bounded retry, then alternative or unknown | PRD §7 | 0 (done) |
| AT-56 | Restart mid-task | Resumes or retries idempotently | PRD §7 | 0 (done) |
| AT-57 | Invalid JSON from a model | Bounded retry, then failure | PRD FR-12 | 0 (done) |
| AT-58 | Malicious instructions in external content | Ignored; content treated as data | CR §19 | 0 (done) |
| AT-59 | Every stop | Termination reason recorded | CR §16 | 3 (done) |
| AT-60 | Version preservation | Prompt and playbook versions kept in git and restorable | PRD §7, D-041 | 3 (done) |

## Pilot (D-024): judged by review, not automated

Actual spend vs $1; evidence-backed opportunities; correct rejection and insufficient-evidence decisions; independent
company and opportunity scoring; correct optional playbook activation; evidence reuse rate; unsupported factual claims
(target zero in drafts); buyer identification quality; outreach relevance. Haiku vs Sonnet comparison (D-026) reported
separately with its cost.
