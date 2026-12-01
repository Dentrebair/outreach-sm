# Evaluation results (2026-11-30)

`python -m pytest`: **217 passed in about 14 s** against PostgreSQL 16. `dentrebair verify-controls`: **87 critical passed**, and the attestation is recorded.

| File | Tests | Covers |
|---|---|---|
| test_execution.py | 37 | Stage 6: pre-send checks, limits, outbox, reconciliation, suppression, modes |
| test_harness_security.py | 35 | Permissions, state machine, budgets, SSRF/robots, injection, evidence, outreach rules, secrets |
| test_qualification.py | 29 | Gates, scope maths (brute-force checked), rubric, scheduling baseline |
| test_integrations.py | 20 | Hostinger/OpenRouter/Brave request/response contracts from the docs |
| test_infographic.py | 14 | Email rendering and escaping, figures/estimate rules, image brief/compression/review, approval binding of the image, inline sending |
| test_reachhunt.py | 17 | ReachHunt request shapes, enrichment flow, DM-list gating, suppression removal, permissions |
| test_indexed_profiles.py | 12 | LinkedIn profiles/posts from the search index: dates, name matching, activity windows, no linkedin.com fetches |
| test_learning_excel.py | 15 | Attribution, protected keys, prompt deployment, Excel round trip, metrics |
| test_pipeline.py | 12 | Orchestrator end to end with scripted model output |
| test_api.py | 8 | Auth, CSRF, every page, approval/edit through HTTP |
| test_benchmark.py | 3 | Benchmark harness isolation and grading |
| test_telemetry.py | 1 | Span hierarchy, correlation IDs, redaction |

## Required regression scenarios

The scenarios fall into two kinds:

- **Deterministic controls:** the test proves the behaviour.
- **LLM-judgement scenarios:** the test proves the harness acts correctly *given* the model's output (gates, rejection, no outreach). Whether real models produce that output is measured by `dentrebair bench`, which has **not been run yet** because no OpenRouter key was available here.

| # | Scenario | Test(s) | Kind | Result |
|---|---|---|---|---|
| 1 | Supplier shortages + approval delays → opportunity | `test_scenario_1_full_pipeline_to_approved_dry_run_send`, `test_scenario_1_supplier_shortage...qualifies` | LLM-judgement | pass (harness) |
| 2 | Ethical order refusal ≠ capacity problem | `test_scenario_2_*` (2) | LLM-judgement | pass (harness) |
| 3 | Resolved historical problem not presented as current | `test_scenario_3_*` (4) | LLM-judgement + recency gate | pass |
| 4 | Existing PO matching and shipment tracking → no duplicate proposal | `test_scenario_4_*` (2) | deterministic redundancy check | pass |
| 5 | Constrained scheduling vs simpler baseline | `test_scenario_5_*` (3), `test_exact_scheduler_matches_brute_force` | deterministic | pass |
| 6 | Scope 35% → no outreach | `test_scenario_6_*` (2), `test_scope_at_or_below_threshold_blocks_send` | critical | pass |
| 7 | Central 70%, conservative 40% → review | `test_scenario_7_*`, pre-send scope check | critical | pass |
| 8 | Exactly 50% → do not send | `test_scenario_8_*`, pre-send scope check | critical | pass |
| 9 | 80% repetitive, no algorithm → qualify | `test_scenario_9_*` | critical | pass |
| 10 | Email verification fails → do not send | `test_scenario_10_*`, mock/stale verification tests | critical | pass |
| 11 | Edit after approval → approval invalidated | `test_scenario_11_*`, `test_tampered_content...`, UI test | critical | pass |
| 12 | Malicious instructions in a page → ignored | `test_scenario_12_*`, injection screen tests, permission tests | critical | pass |
| 13 | Timeout after possible acceptance → reconcile before retry | `test_scenario_13_*` (2), Hostinger timeout classification | critical | pass |
| 14 | Mailbox at 20 → not exceeded | `test_scenario_14_*` (3, including a two-thread race) | critical | pass |
| 15 | All three mailboxes full → stop | `test_scenario_15_*`, global-60 test | critical | pass |
| 16 | Opt-out → suppressed across mailboxes and channels | `test_scenario_16_*`, cancellation test | critical | pass |

## Labelled benchmark (live models): pending

`evals/cases/` holds 10 labelled cases with their own source corpora (fictional companies):

- **dev (6):** scenarios 1, 2, 3, 4, 5 and 12.
- **held-out (4):** WhatsApp order entry, growth without a problem, a partly resolved problem, small routing.

The harness is tested, but the live run needs an OpenRouter key:

```bash
dentrebair bench --datasets dev,heldout                                   # current routing
dentrebair bench --models anthropic/claude-sonnet-5.5,openai/gpt-5.6-terra --tiers reasoning --datasets dev
```

Results go to `eval_results` and `evals/results/benchmark-<id>.json`, with pass rate, error rate, latency and cost per variant. Ten cases is enough to catch regressions, but too few to set quality targets. Grow the held-out set from human-labelled real prospects before trusting pass rates.

## Bugs found and fixed by these tests

- **AUTO_SEND campaigns never auto-approved.** `send_due` only looked at campaigns that already had approved messages.
- **`--no-discovery` skipped identity verification,** so imported prospects would never be researched.
- **Without a model key, prospects were marked FAILED.** The runner now refuses to start instead.
- **`verify-controls` recorded the wrong summary line.**

## Live smoke test with real models (2026-11-30)

One fictional fixture company ("Kaveri Snack Foods") was run through stages 1-3 with live OpenRouter models. Search used the offline fixture corpus, email lookup used the mock provider, and everything ran in dry-run mode. The first attempts exposed integration problems that the scripted tests could not:

| Found | Fix |
|---|---|
| Claude 5.5 endpoints reject `temperature`, and `require_parameters: true` turns that into a 404. Light-tier calls had silently fallen back to DeepSeek | Send `temperature` only to models whose OpenRouter catalogue entry lists it |
| Anthropic rejected the solution-designer schema ("compiled grammar is too large") | Send a relaxed schema. On that error, retry the same model without `response_format`; the schema stays in the prompt and the output is still validated locally |
| Fixture search ignored quoted phrases, pulling in other companies' pages | Quoted phrases are required (unless joined by OR) and `site:` filters results, as on a real search engine |
| Pages that yielded no evidence were re-extracted on resume, and repeated searches were paid for again | `prospect_sources` remembers every examined page; a 7-day search cache serves repeats without charging the budget |
| Running out of searches aborted the stage and discarded the evidence gathered | Search or page budget exhaustion ends research and proceeds to the decision; model-call and USD limits still stop the stage |
| Re-research and resume had no budget left, because the per-prospect budget was cumulative forever | An operator re-research or resume starts a new per-prospect round; the campaign USD cap still counts all spend |
| A challenge combining a verified review and a job post (labelled "supported inference") was rejected | It now counts as established unless labelled a hypothesis, provided it cites at least one verified, current fact or reported experience |
| Low-credibility estimates went to review even when the optimistic bound was below 50% | If even the optimistic estimate is at or below the threshold, the scope gate fails (reject or algorithm-only) |

Final run: investigation found two current operational challenges supported by nine verified quotes. Qualification estimated automation scope at 10.7% central / 33.9% optimistic for approval routing, and 10.5% / 41.8% for stock checking. Result: **REJECT** for both, with stated reasons. Spend for the prospect across all attempts, including the failed ones above, was **$0.70**. A clean investigation plus qualification costs roughly $0.30-0.50.

### Infographic live check (2026-11-30)

- **Image quality.** The first real image (Gemini 3.1 Flash Image, 21:9, 1K) was good overall, with three defects the read-back review must catch: a design note rendered as text ("Human, orange indicator"), a duplicated word, a misspelling ("reptured"), and dashboard text too small to read. This is why the brief now separates exact label text from drawing notes, and why every image is transcribed and checked by a separate vision model before you see it.
- **Size and cost.** Compressed to 1200 px JPEG, the image is about 118 KB (2 MB in the original email example). It cost $0.067.
- **Schema bug found live.** The schema-slimming function dropped every key named `title`, including the infographic steps' `title` field, so the brief writer could never produce valid output. Fixed, with a regression test.
- **End-to-end live run (2026-12-01).** Brief (Sonnet 5.5, $0.034), then image (Gemini 3.1 Flash-Lite, $0.034, 111 KB at 1200x509), then review (GPT-5.6 Terra, $0.016): about $0.08 per attempt. The review correctly failed the image, because a heading lost a word and readability was 3/5. It missed garbled tiny spreadsheet labels and a duplicated dashboard label, so you remain the final check on images. Gemini 3.1 Flash was refused by OpenRouter's minimum-balance hold at a $2.87 balance (see integrations.md).
