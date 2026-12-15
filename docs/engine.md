# New pipeline engine (`src/dentrebair/engine/`)

The five-stage pipeline of D-042, built inside the existing Python app (D-044). Phase 0 (foundation), Phase 1
(source and screen), Phase 2 (research and opportunities), Phase 3 (optional playbook) and Phase 4 (verification and
solutions), Phase 5 (sales assessment, buyer discovery, drafts and review) and Phase 5b (sending, replies and
outcomes) are in place. Implementation choices are recorded in D-045 to D-053. Only `engine/sending.py` sends, one
approved email at a time when the operator clicks, and only when live sending is on.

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
| `registry.yaml`, `registry.py` | Static archetype registry (D-030): 18 industries with Maps search terms, 8 archetypes, and each industry's priority patterns and modules (D-054). Industry assumptions, never company facts. |
| `identity.py` | Canonical domains, name matching, duplicate and possible-duplicate lookups (AT-10). |
| `evidence.py` | Evidence records and converters from Maps, Indeed, homepage and reviews. |
| `sourcing.py` | `source_maps` task (Maps search or place IDs) and CSV import. |
| `screening.py`, `scoring.py` | `screen` and `screen_followup` tasks; the screening schema, grounding, score, coverage and route. |
| `research.py`, `opportunities.py` | `research` task; the research output schema, claim and opportunity checks, scoring and merging. |
| `playbooks.py`, `playbooks.yaml` | Playbook router and `playbook` task; the eleven versioned playbook guidance texts (PB-08 to PB-11 added by D-054). |
| `intelligence.py`, `intelligence.yaml` | Intelligence taxonomy (D-054): discovery playbooks, diagnostic patterns DP-01 to DP-09, economic modules EM-01 to EM-04, urgency modules UM-01 to UM-03, and the playbook that runs each module. |
| `verification.py` | `verify` task: selects one opportunity per company, runs the independent verifier and sets the verdict in code. |
| `solutions.py`, `economics.py` | `solution` task: solution engineering, option comparison, registry checks; economics computed by code. |
| `sales.py` | Desire, Urgency and Trust, readiness gates (L1 to L3), ranking and FR-08 metrics. Code only, no model call. |
| `buyers.py` | `buyer` task: company pages and one search, people checked against their sources and anchored to the company, email verification. |
| `email_lookup.py` | D-062: when ReachHunt may look for a buyer's email, and the lookup steps (people search, add, email search). |
| `linkedin.py` | D-063: LinkedIn or email for each chosen buyer (people search, recent-activity filter, add, full-name check). |
| `linkedin_texts.py` | D-063: the LinkedIn connection note and first message: `linkedin_texts` task, checks, approval with the email. |
| `linkedin_send.py` | D-063 L3: the connection request, the first message on acceptance, the email when LinkedIn gets no answer. |
| `drafts.py` | `draft` task, the text checks (AT-43), and review: edit, recipient, approve, reject, CSV export. |
| `capabilities.yaml`, `capabilities.py` | Services and proof registry from dentrebair.com: case studies, guides, capabilities. |
| `runtime.py`, `cli.py` | Builds providers and handlers from settings; `dentrebair engine source / import / research / exception / verify / outreach / rank / work / emails / linkedin / status`. |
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
   whose domain resolves. The operator's own lists, with challenges and contacts, go through Add companies instead
   (D-068, below).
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
A failed research task is final; `dentrebair engine research --campaign ID --retry-failed` gives each still-screened
company whose latest research failed a new task under a new key, keeping the failed one as history.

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

## Sales assessment, buyers and drafts (Phase 5)

**Order.** A solved opportunity (recommended option other than no change) queues buyer discovery, which queues the
draft. `dentrebair engine outreach --campaign ID` queues any that were missed.

**Buyer.** Sources are up to two of the company's own pages (`engine.buyers.page_paths`: team, about, contact),
fetched without search cost, plus the stored homepage and at most one search. One light-tier model call names people
with roles. Code keeps a person only when:
- the quote naming them is in the cited source, and so is their role;
- something other than the name ties them to the company: the company's own site, a company-domain email in the
  source, or a LinkedIn or XING profile naming the company (AT-62);
- any email is written in the source and is on the company's domain (AT-42).

The buyer is the person who owns the outcome. A founder or chief executive is chosen only when nobody else does.

**Email.** Reacher checks a published address, or tries common patterns, through a local SMTP check. Only an
address the mail server accepts (VALID) is verified. Catch-all, unknown and unverified results are stored with their
status but never used as the recipient (AT-41). Without a verified address the opportunity is contact-pending and the
draft is still written (AT-40). Tests and scripts never make SMTP checks: only the CLI passes the verifier.

**ReachHunt, the third way** (D-062, `email_lookup.py`). Only when the published address and Reacher's patterns both got
a real answer and neither was confirmed. Since D-080, "could not connect to the mail server" (outbound port 25 blocked) or no Reacher at all also sends the
contact to ReachHunt at once, so a blocked port never stalls the lookup.
The review page's **Find email** button (D-067, `find_now`) runs the first two ways for that buyer and, when they give no
confirmed address or cannot run (port 25 blocked), starts ReachHunt at once, even while LinkedIn still has its turn: the
operator's click is the go-ahead. Each click ("Check again") moves the lookup on one step; the daily limit still applies.
Since D-080 every lookup starts at once and the worker moves it on every run (2 minutes); Find email also runs after a
LinkedIn reply. The review page shows its step (1 to 3), when it was last checked and when next. The
LinkedIn activity check shows its step (1 or 2 of 2) and a **Check now** button that runs it for that buyer at once.
ReachHunt's free people search (by the company's name, then its first word, then the person's name alone) must find
exactly one member whose company website is the company's domain and whose first name matches; a first-name field
holding only a title ("CA") passes, and the full name decides once the person is added. That person is added to the enrichment lead list (1,000 credits), their full name is checked, then
ReachHunt searches for the email (20,000 credits if found). Only a valid address on the company's domain becomes the
recipient, as a new draft version; an operator-entered recipient is never replaced. `dentrebair engine emails` moves
each open lookup one step (`engine work` does too when its queue empties), with no daily cap (D-106): ReachHunt's own limits and credits apply.

**LinkedIn or email** (D-063, `linkedin.py`, migration 025; plan in `docs/plan-linkedin-outreach.md`). Choosing a buyer
queues a check in `engine_linkedin_outreach`. The same free people search as above must find exactly one member on the
company's domain; the same search again with ReachHunt's "posted on LinkedIn recently" filter says whether they are
active. Active: they are added to the enrichment lead list (1,000 credits) and, once their full name matches, the
buyer takes the LinkedIn route (`planned`). No single match, not active, a different full name, or never added: the
email route, as today. `dentrebair engine linkedin [--queue-existing] [--send] [--loop]` moves each check one step (`engine work` does
too), at most `engine.linkedin.max_checks_per_day` (30, D-107) new ones a day; `--queue-existing` first queues buyers chosen before
the check existed. The review page shows the route as "Channel".

**LinkedIn texts** (D-063 L2, `linkedin_texts.py`, prompt `prompts/engine_linkedin.md`, migration 026). A buyer on the
LinkedIn route gets a connection note and a first message (sent once they accept), written by one model call from the
same brief and approved claims as the email. The task (`linkedin_texts`) is queued when both exist: the draft and the
route, whichever comes last. Code checks both texts, the model's and the operator's alike, with the email's content
rules (`content_problems`: approved claims only, numbers from them, no unevidenced urgency or return, no review
sources) and their own: the note at most `engine.linkedin.note_max_chars` characters (300), the message at most
`engine.linkedin.message_max_words` words in short paragraphs, a question at L1, and no link in either. They are part of
the draft: an edit of any of the three texts is a new version. The LinkedIn DM and the email are approved separately
(operator, 2026-12-11; migration 028 adds `engine_draft_approvals.part`): the LinkedIn approval binds `linkedin_hash`
(note and message), the email approval binds `email_hash` (recipient when bound, subject, body, image and link when
ticked; equal to the old hash for drafts without LinkedIn texts, so earlier approvals stay valid). An edit voids only
the changed part's approval. Rejecting a part (`reject_part`) voids its approval and records the reason, which the
model receives when that part is regenerated; the part cannot be approved again until a new version. Rejecting the
prospect (`reject`) rejects the draft and withdraws its LinkedIn outreach. `dentrebair engine linkedin --texts` queues
texts for LinkedIn-route drafts that have none. The review page (D-066) has a LinkedIn DM section and an Email
section; each shows its text with an action rail beside it that follows the scroll: send, edit, regenerate, reject
(with a reason). There is no approve button: Send approves the version on screen (`approve_seen`, refused when the
draft changed since the page was opened) and then sends. The LinkedIn Send starts the connection request now
(`run_outreach(opportunity_id=...)`) with every rule in force and says why when nothing went (limits, live sending off).
It goes at any hour (D-080). The email Send sends now (a dry run while live sending is off); with no address it first asks for
one, and nothing is tried without it; on the LinkedIn route before the email is due it approves the email, which goes
on its own when the wait ends. Edit opens that part's texts in place (`?edit=email` or `?edit=linkedin`; the email's
form also holds its recipient). Regenerate runs at once on the page (no worker needed) and asks the model for clearly
different wording; the note and the first message each have their own regenerate icon, which keeps the other text
exactly. A finished request can be asked again; a second click while one runs reuses it. The image tick box applies
itself when changed. Once sent, the email's rail is gone; "Reject this prospect" stays at the end.

**LinkedIn sending** (D-063 L3, `linkedin_send.py`, migration 027). A LinkedIn-route draft may be approved before its
address is known: the email approval then binds the email but not the recipient (`engine_drafts.recipient_bound`
false). An address found later is attached to the approved version without a new one, only when rated valid, on the
company's own domain and not suppressed; an address the operator types always needs a new approval. `run_outreach`
moves each approved prospect one step per run, and only while live sending is permitted (LIVE_SENDING_ENABLED, a live
mailbox, no emergency stop):
- the connection request: a one-person ReachHunt campaign in the `workflow` format: a connect step with the note,
  then an `invite_accepted` condition whose yes branch holds the approved first message (ReachHunt refuses to start a
  campaign without a message step, verified live 2026-12-11). It is read back before it starts (the note and the
  message word for word; the audience exactly this lead of the enrichment list) and its targets checked right after (a
  draft campaign's audience is not counted until it starts); otherwise it is deleted and the email path starts. Texts
  containing `{` or `}` wait (ReachHunt spin syntax). Once the request has gone, the note and message are locked (an
  edit or regenerate is refused); rejecting the LinkedIn DM before the message goes deletes the campaign and starts
  the email path.
  At most `engine.linkedin.send.max_requests_per_day` (25, D-104) a day, at any hour (D-080): the campaign's daily window is the 10 hours from the moment it starts (D-109);
- accepted at any time before `accept_wait_hours` (24, D-104) from the request: ReachHunt sends the approved first message on
  acceptance, within the campaign's daily 10-hour window (D-109); the app only watches the conversation for that message and never
  sends it itself, so it cannot go twice. A late acceptance still gets the message from ReachHunt;
- a reply on LinkedIn ends the email path. D-104: no ReachHunt email search runs for a LinkedIn-route buyer before
  the email path starts (finding an address is free once they are connected, paid before), and ReachHunt never looks
  for the other contacts; the Find email button still looks for anyone at once;
- no acceptance, or no reply within `reply_wait_hours` (24, D-104) of the first message: the address (the draft's own,
  else Reacher again through `retry_pending`, else a ReachHunt lookup queued now) and the approved email through the normal sender, every send check again, as soon
  as it is due, at any hour and any day (D-071). No address found: `no_address`.
- D-105: the wait is chosen on Mailboxes & sending controls (Send now, 1, 4 or 24 hours; stored as the
  `email_after_linkedin` control; unset means the configured hours). With Send now, Send on the email sends it at once
  and LinkedIn carries on beside it; with hours, both waits above use the chosen hours, also for requests already sent.
`dentrebair engine linkedin --send` runs one step; `--loop` repeats the checks, lookups and sends every
`engine.linkedin.send.poll_minutes` (2, D-080); the worker in the web service does the same every run, so an acceptance
or a due email is acted on within about 2 minutes. These runs read ReachHunt's stored copy of LinkedIn, so they add no
LinkedIn activity. Webhooks and replies are L4.

**Desire, Urgency, Trust and readiness** are set by code (D-052). Urgency is never invented: it is evidenced,
absent or unknown. Readiness follows the evidence gates:

| Level | Needs (and every gate below it) |
|---|---|
| L1 | Identity confirmed; a usable company-specific claim; a verified open opportunity; a buyer role for its category; a change that is needed and feasible |
| L2 | Verdict supported; an outcome; the recommended option judged sufficient; a trust item; verification done |
| L3 | Evidence quality 8+; ROI computed by code; evidenced urgency; registry proof; a buyer who owns the outcome |

The gates the next level still needs are stored in `readiness_notes`. Until the implementation price is set, ROI is
never computed, so L3 is not reachable. With no level, no draft is written.

**Draft.** One model call, framed by the level: L1 is a question, L2 a value proposition kept apart from hypotheses,
L3 a direct proposal. Code checks every version, the model's and the operator's:
- at most 80 words in the body;
- only approved claims (confirmed, outreach-eligible, company-specific), and at least one;
- every number in the subject and body appears in a cited claim or in the cited proof's verbatim figures;
- links only to the cited proof;
- no urgency words without evidenced urgency, and no ROI or guarantee words without computed ROI;
- never a review source, rating or review count (`outreach.source_terms`, except words in the company's own name):
  "customers mention …" is the observation (D-057);
- short paragraphs separated by blank lines, none over `outreach.max_paragraph_words` (40) words (D-057).

The email is rendered at most 600px wide with spaced paragraphs, and bare URLs become links (D-057).

**Redraft** (D-057): `dentrebair engine redraft <draft_id>…` (or the Redraft button) queues a fresh model version; `dentrebair engine work` runs it. It becomes the next version of the same draft, keeps the recipient, voids any approval and runs every check again; a redraft that fails the checks leaves the draft as it was. Rejected and sent drafts cannot be redrafted.

**Workflow image** (D-058, D-059, D-064): the operator decides per email with the tick box "Send the workflow image with
this email" under the draft. New drafts start unticked and get no image (`outreach.images.default_included: false`);
ticking makes one if there is none. Unticked, the email is text only and the image and its link are not part of the
approved content. When an image is made, the `image` task plans a Before -> Turn -> After story (a heading of
at most 4 words, a before scene from one approved claim, 3 icon steps, an after scene, 2-3 benefit tiles, at most 28
words). Code checks the plan: a claim's number only on the before scene as today's state, a benefit figure only if the
proposed process states it, no review sources, a human step, the automated style only for software solutions. It fills
`prompts/engine_image.md`, generates the image, stamps the logo strip and has a vision model of another family review it
(at most 2 generations per task, 6 per draft, about $0.065 per attempt with its review, from the company budget; a
generation starts only when the company has room for it and its review). Code also fails any transcribed text that is
not an approved string; out of OpenRouter credits stops the task at once. The plan also picks the dentrebair.com page the
image opens (D-060: a page, case study or guide from `capabilities.yaml` about the same problem or the prospect's
industry; no match, no link; the operator can change or remove it). While the box is ticked, a passed image becomes the
draft's next version and is part of the approved hash; a new image voids an approval, and approval waits for a reviewed
image. Ticking or unticking is a new version and voids an approval. The worker only makes images when the CLI gives it the generator
(`dentrebair engine work` does); `dentrebair engine image <draft_id>…` queues one for existing drafts.

A model draft that fails is retried, then the task fails with nothing stored. An edit that fails leaves the draft
blocked: it can be edited again but not approved.

**Review** at `/engine` (ranked companies, metrics, CSV export) and `/engine/opportunities/{id}` (the draft as it
would be sent, its checks, the review form, the assessment, the people found, and claims with their sources).
- The email approval binds the SHA-256 of recipient, subject and body (and the image when ticked); the LinkedIn DM has
  its own approval.
- An edit or a recipient change makes a new version, voids the changed part's approval and returns the opportunity to ready for
  review (AT-44).
- The operator may enter an address they know. It is stored and shown as operator-supplied, never as verified.
- Suppression, claim validity and the verdict are rechecked at approval and at export.
- Reject closes the opportunity as `operator_rejected`.

**Export.** A CSV of approved drafts whose approval matches their current content. Cells starting with `=`, `+`, `-`
or `@` are escaped. Excluded drafts are counted in the `X-Excluded-Drafts` header, with reasons in the audit log.

**Ranking** (`dentrebair engine rank --campaign ID`). Companies with evidence from the last 30 days come first. Then
0.7 × best verified opportunity + 0.2 × screening score + 0.1 × buyer access (100 for a usable address, 50 for a
named buyer without one, 0 when nobody was found), over the known parts, with coverage shown. Ties go to the company
with more other open opportunities.

## Sending, replies and outcomes (Phase 5b)

`engine/sending.py` sends an approved draft through the legacy Hostinger path (D-053). It reuses:
- the shared `outbox` ledger, where a row is either a legacy message or an engine draft;
- the mailbox counters, so the per-mailbox (20) and global (60) daily limits cover both pipelines;
- the transport behind the `execution` tool principal, the renderer, the unsubscribe footer, suppression, the
  jurisdiction table and the emergency stop.

**Send step.** On `/engine/opportunities/{id}`, once the draft is approved, the page shows the email exactly as it
will leave: sender mailbox, recipient, subject, body, signature and footer. The button carries a hash of that email,
and the server refuses the send if anything changed since the page was opened. There is no batch, schedule or
follow-up (D-027).

**Mailbox.** A person keeps the mailbox that first wrote to them (`engine_contacts.mailbox_id`). New people rotate
across the authorised, active mailboxes, sharing the rotation with the legacy pipeline.

**Checks at send time,** all of which must pass:
- the approval matches the stored content, and the draft still passes its text, claim and verdict checks;
- the opportunity is `approved`;
- the recipient is verified or operator-supplied, and is not a fixture contact on a live send;
- a typed address, or a verified one older than `engine.sending.verified_max_age_days`, gets the free Reacher check
  before a live send; an address the server rejects is refused, and without Reacher (`EMAIL_FINDER=reacher`) a typed
  address cannot go out live;
- suppression of the address and its domain;
- the email is the one shown;
- the mailbox, global and campaign limits (`engine.sending.campaign_daily_limit`);
- the mailbox is authorised, active and passed a health check in the last 24 hours (live only);
- no emergency stop; for live sends, `LIVE_SENDING_ENABLED=true`, and a live transport (D-083: no safety-test run);
- not a duplicate: this draft already sent, the address already emailed by either pipeline, or someone at the company
  emailed within `engine.sending.company_gap_days`;
- the country rule: `block` refuses, `review` needs the operator's tick; the footer names the sender and the opt-out,
  and a live send needs `SENDER_POSTAL_ADDRESS`.

**Outcomes of a send.** The protocol is the legacy one:
- Accepted: the draft becomes `sent` and never changes again, the approval is consumed, and the opportunity moves to
  `sent`.
- Definite failure: the slot is released.
- Timeout or 5xx: the send is `UNCERTAIN`, and nothing is retried until `dentrebair poll` (or the worker) searches the
  Sent folder. If a copy is found, the send counts as accepted. If none is found after the grace period, it becomes a
  retryable failure and the approval is active again.
- Live sending off: the send is recorded as a dry run and nothing is called.

"I sent it myself" records that the operator sent the approved version from their own mail (for example from the CSV).

**Replies.** `dentrebair poll` and the worker match replies, bounces and opt-outs to engine emails as well. A hard bounce
or an opt-out suppresses the address. A reply is labelled by the existing reply classifier and listed on the
opportunity page with a suggested outcome. Nothing is recorded automatically.

**Outcomes (FR-13).** The operator records one of: no response, positive response, problem confirmed or denied,
already solved, no budget, wrong contact, later timing, meeting, pilot, closed deal, opted out or bounced. The first
outcome closes the opportunity (`sent → closed`); later ones are added to its history.

## Intelligence mapping (D-054)

The PRD amendment `docs/prd-amendment-playbooks-v2.md` adds a taxonomy on top of the playbooks. **Mapping is not
execution**: an opportunity can map many patterns and modules, research stays one model call with no extra
searches, and at most one playbook runs per company, for a critical or material public gap (D-049 unchanged).

**IDs.** PB-01 to PB-07 keep their IDs, versions and history. The amendment's IDs are tags:

| Amendment | Runs as | Searches |
|---|---|---|
| Explicit Problem, Trigger-Based, Diagnostic-Based, Value-First | PB-01, PB-02, PB-03, PB-04 | PB-01, PB-02 only |
| EM-01 Revenue leakage | PB-05 | no |
| EM-02 Economic flow mapping | PB-08 (new) | no |
| EM-03 Substitute the substitute | PB-09 (new) | no |
| EM-04 Stranded assets | PB-10 (new) | no |
| UM-01 Contract renewal | PB-11 (new) | at most 2 |
| UM-02 Economic breakpoint | PB-07 | no |
| UM-03 Deadline-driven | PB-06 | at most 2 |
| DP-01 to DP-09 | never run on their own; given to a PB-03 run | — |

**Industry priorities.** `registry.yaml` stores the amendment's industry table under each industry's `intelligence`
(a test checks it against the amendment document). Research receives them as one labelled line: an assumption about
the industry that company evidence overrides. Industries without the block have no priorities.

**What an opportunity stores** (migration `019_engine_intelligence.sql`):

| Column | Content | Rule |
|---|---|---|
| `outcomes` | 1-3 of revenue improvement, cost optimization, capacity expansion, capability expansion, risk reduction, asset utilization | required in the research output; FR-05 `category` is kept |
| `discovery` | PB-01, PB-02 or PB-03 with the claims that show it | dropped without surviving company evidence |
| `mappings` | module, kind (pattern, economic, urgency), basis, claims, reason | `evidence` when it cites surviving company-evidenced claims; `industry_prior` when it cites none but the industry lists it; otherwise dropped. Evidence first. |
| `intervention` | one of the seven value-first types, with a note, always `proposed` | a case study needs one in `capabilities.yaml` |

Opportunities with the same process and constraint and a shared outcome are merged; mappings are combined, evidence
winning over a prior. Rows stored before 019 keep empty values and still render.

**Routing.** Four gap kinds were added: `economic_bottleneck` → PB-08, `existing_expenditure` → PB-09,
`underutilized_resources` → PB-10, `purchasing_window` → PB-11. A purchasing window, like a deadline, is resolved
only by an official or company source. PB-03 (version 1.1.0) receives the opportunity's mapped patterns, labelled
evidence or industry prior; they are part of the stored prompt hash.

**Provisional Desire, Urgency and Trust.** Unverified opportunities get an assessment computed by code
(`sales.provisional`) from their research record, shown as provisional and never used in outreach. Urgency is at
best "indicated, not verified" (an urgency dimension or urgency module citing company evidence); trust is at best a
proposed intervention. The verified opportunity keeps the full assessment and readiness L1-L3.

**Compact research output (D-055).** The provider compiles the response schema into a grammar and refuses it when it
is too large ("compiled grammar is too large"). Nested object arrays are what push it over: the research schema had
been refused on every call since Phase 2 (the gateway then retried without a schema), and D-054's additions made the
schema-free retry fail too. Research therefore returns the per-opportunity detail as short strings that code parses
and checks:

| Field | Format | Code check |
|---|---|---|
| `dimensions` | `evidence_quality: 8 \| C1, C2 \| rationale` | unknown dimension ignored; score outside 0-10 or unreadable is unknown, with a note; missing is unknown; a repeat keeps the first |
| `discovery` | `PB-01: C1, C4` | ID must be PB-01..03; claims must survive grounding |
| `mappings` | `DP-08: C2, C5`, or `DP-07` with no claims | as in the table above |
| `intervention` | `sample_workflow: short note` | one of the seven types |
| `outcomes` | `capacity_expansion` | values outside the six are dropped, with a note |

What is stored is unchanged. The prompt is `engine_research.md` v4. Test gateways cannot detect a grammar refusal, so
a schema change to a model output should get one live check (a tiny call, well under $0.001).

**Request deadline.** httpx's read timeout restarts whenever bytes arrive, and OpenRouter sends keep-alive bytes, so a
call could run for 13 minutes in the pilot. The OpenRouter client now reads the response in chunks and abandons it after
`deadline_s` (300 s) overall. That error is not retried by the client; the gateway moves on to the next model.

**Opportunity page.** Shows outcomes, how the opportunity was found, the proposed value-first step, each mapped
module with its basis and whether it ran, the playbooks that actually ran, and the company's other opportunities
with their (provisional) Desire, Urgency and Trust.

## Selection, reassessment and economic levels (D-056)

**Model call log.** Every model attempt an engine task makes is a row in `engine_model_calls`: stage, worker, model
asked for and used, prompt version, schema name and SHA-256, response format asked for and used, whether it fell back
to no schema and why, attempt and escalation level, outcome (`valid`, `invalid_output`, `provider_error`), validation
errors, provider error, tokens, cost and latency. No prompt or response text is stored. Example:

```sql
SELECT worker, model_used, format_used, fallback, outcome, cost_usd FROM engine_model_calls WHERE task_id = '…';
```

**Live contract tests.** `DENTREBAIR_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_live_contracts.py -rs` sends
each engine output schema to every model of its stage's tier with a tiny prompt; the run prints what it spent and stops
at `live_tests.max_usd` ($0.01). Run it after changing an output model, a tier or the provider preferences. Off by default.

**Dimensions.** The research prompt (v5) defines each scoring dimension from this consultancy's side, about the
company's own operations. Urgency is the company's own dated reason to change; a deadline its clients face is demand for
the service it sells. Trust potential is how readily we could earn its trust, not its reputation.

**Selection audit.** `engine_opportunity_selections` holds one row each time code picks an opportunity (playbook
routing, verification, reassessment): every opportunity of the company with score, coverage, usable company evidence
and mapped modules, which one was picked, and why each was picked or passed over. The opportunity page shows it under
"Why this opportunity".

**Playbook effectiveness.** A run records why it was selected, its question, findings, resolved and remaining gaps,
why a gap stayed open (`not_public`, `official_source_silent`, `wrong_playbook`, `question_mismatch`,
`insufficient_findings`, `needs_private_info`, or `unstated`), the opportunity score before and after, and its cost.
Findings are information; only `resolved_gaps` counts as a gap resolved. The playbook may rescore dimensions its
findings change: lowering is always allowed, raising needs a grounded finding of the same run.

**Reassessment.** A playbook earns its opportunity a verification, not outreach. After verification:

| Verification result | What happens |
|---|---|
| supported, no grounded existing solution | the opportunity goes on to solution engineering |
| weakened (verdict below supported, or a grounded adequate or partial existing solution) | look for an unverified alternative with at least as much usable company evidence and a score at most 5 points lower (`verification.reassessment`) |
| such an alternative exists | it gets one replacement verification (inside the verification budget, no playbook); the stronger verdict, then more evidence, then the higher score goes on; a tie keeps the original |
| none exists | the original goes on if its verdict allows it |

No further research is bought. Company ranking prefers the opportunity that reached solution engineering.

**Economic levels.** On every solution, `economics.level`:

| Level | Meaning | Where it can appear |
|---|---|---|
| E1 | a qualitative statement of value citing usable claims | the operator page; the draft gets the sentence, without figures |
| E2 | low, base and high scenarios computed by code, some inputs labelled assumptions | operator page only |
| E3 | a return computed from verified inputs and the operator's implementation price | readiness L3 and return wording |

Missing financial inputs block the return figure, never the qualitative statement.

**Buyers.** The model rates each person's closeness (1-5) to the process the opportunity changes. Code picks an owner
of the outcome first, otherwise the closest adjacent role, a founder or chief executive only when no one else
qualifies, and stores the reason.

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

**Where the worker runs (D-070).** `cli.Worker.tick()` is one pass: mailbox health (hourly), usage alerts, control
tests, old campaigns, due sends, engine tasks, LinkedIn steps, replies and the ReachHunt sync. `dentrebair worker`
loops it; `dentrebair serve --with-worker` (the Dockerfile's command) runs it in a background thread every
`--interval` seconds (default 120), so one Railway service does both. Each pass writes `system_controls`
`worker_heartbeat` (`at`, `where`, `tasks`, `error`). `board.worker_status` reads it: alive when a task holds an
unexpired lease or the last pass was within 10 minutes. The board and company pages show a notice when it is not.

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

`tests/test_engine_outreach.py` covers AT-38 to AT-44 and AT-62: readiness gates, buyer checks, email status, draft
checks, review, suppression rechecks, export, ranking, metrics and the review pages.

`tests/test_engine_sending.py` covers Phase 5b: the send-time checks, dry run and live, reconciliation, the limits
and duplicates shared with the legacy pipeline, typed addresses, replies, bounces, opt-outs, outcomes and the send
step on the page. The mailbox is a simulated one (`tests/helpers.py` `FakeTransport`); nothing is sent.

Every test uses mock providers with synthetic data and runs in the normal suite (`.venv/bin/python -m pytest`).

## Uploaded lists (D-068)

**D-088: the sheet is the research.** For an uploaded company, screening only checks the pain points' links and quotes
(no model call); `engine/sheet.py` then chooses the offer in code (the first evidenced pain point, else the first
Automation row, else "nothing to offer"), writes the research, claim, opportunity (`sheet_offer`), verification and
solution records, and queues the buyer step. Research, verification and the solution step do not run for it. An
automation offer is drafted at L1 with no claims (`CheckContext.offer`); the sheet's other columns
(`engine_company_notes.extra`) reach the drafts as the operator's context. Only Company is required in the sheet.
Company search is off (`sourcing.company_search: false`). Plan and details: `docs/plan-sheet-first.md`. Where the
older text below says an uploaded company is screened or researched, D-088 replaces it.

**D-089: every tab, and no stop.** `uploads.read_sheets` reads every tab of a workbook, each with its own header row;
`parse` ties rows to one company by Company ID, then website, then name. Proposed solution, Primary opportunity and
Task hypothesis columns count as Automation; the row's Primary metric and Validation question join its hint; a
Decision-maker or Professional email column feeds the contact. A Role with no person, a Company email and every other
unknown column are kept as context. `sheet.choose` always returns an offer: an evidenced pain point, else an
Automation row, else an unchecked pain point (asked), else `sheet_offer='general'` (migration 033), where the drafts
pick an automation that fits the business the sheet describes and ask whether it applies. "Nothing to offer" now only
appears on companies stopped before D-089.

**D-090: deleting companies.** On the list page, the ticked companies (Delete selected) or one row (its delete button)
are removed with `uploads.delete_companies`, whatever stage they reached; ticking them all, or the list's trash icon
(`delete_list`), removes the list too, so the sheet can be uploaded again. A company also in another list loses only
this list's rows (`LIST_ROWS`, deleted opportunities first). Each email that really went out stays in `outbox`,
detached from its deleted draft (migration 034 allows a row with no source), so bounces and opt-outs, matched by
recipient, still reach the suppression list; reconciliation skips detached rows. Spending stays, unlinked.

**D-091: uploading again.** A company the app already knows (same website, or without one the exact same name, city
and country) is reused and worked through afresh for the new list (`uploads._fresh_pass`: state back to new, identity
confirmed), unless someone there was contacted or another list is still working on it. Screening is queued once per
list (`sourcing.screen_if_ready`), not once ever. A similar name is a new company: uploads no longer ask whether two
names are the same business.

**D-092: the list page.** Every list, uploaded or not, has a Delete list button (`uploads.delete_list`). A company with
drafts shows Open drafts in its row. `board._no_contact` moves a company to the No contact found section by itself
once nobody can be reached there: no buyer was found, or the buyer has no LinkedIn route and no usable email, with no
LinkedIn check or email lookup still running.

**D-093: no semicolons on screen.** Page text uses separate sentences or comma lists. System messages (step details,
reasons, warnings, errors) go through the `prose` filter (`api/presentable.py`), which turns each "; " into a new
sentence. Drafts and the operator's sheet text are shown as written.

**D-094: companies without a website.** `email_lookup.match_member` matches a LinkedIn person by company website when
the company has one; without one, by the same company name (`same_company_name`: case, punctuation, "&" and legal
suffixes aside) and country. Both the email lookup and the LinkedIn check use it. A valid address found for a company
without a website is used, with a note that its domain was not checked.

**D-095: not found on LinkedIn.** `email_lookup.no_single_match` writes reasons starting "not found on LinkedIn:".
`linkedin.misses` collects them per contact (contacts with a profile link excluded). The company and draft pages show
`_ui.miss_warning` and `in_link(..., miss)` draws a crossed-out LinkedIn icon with the reason.

**D-096: the list page.** `CompanyStatus.queued_no`, `.active` and `.percent` drive "Queued, no. N" and the progress
ring (`_ui.ring`). `GET /engine/campaigns/{id}/progress?ids=...` returns each company's percent and whether work is
still running; `app.js` polls it every 5 seconds and reloads when a ring's work ends. (D-104: back to this list, after the D-101 lanes and the D-103 split view.)

**Pasted text (D-069).** Add companies opens on **Paste details** (`engine/paste.py`): free text about one company or
many, read by one model call into the same rows a file gives, then checked by `uploads.parse`. Values not written in
the text are dropped and listed on the check page (`/engine/paste/{campaign}`); nothing is written to companies or
contacts until **Start researching**. The pending list is a draft campaign hidden from Ranked opportunities; the read
is charged to its sourcing pool. **Upload a file** (`/engine/upload?mode=file`) is described below.

Ranked opportunities → **Add companies** (`/engine/upload`, `engine/uploads.py`) takes an .xlsx or .csv, one row per
contact; rows with the same website are one company, with up to four contacts. Headers are matched loosely (Company or
Name, Title or Role, LinkedIn or Profile…); the template's second sheet says what goes in each column.

- Each upload makes its own campaign, started at once, with a hard per-company budget (form field; default
  `engine.budgets.upload_company_usd`, $0.45). Rows that cannot be used are listed by row on the board; a file with no
  usable company creates nothing.
- Tables (migration 029): `engine_uploads` (file and report), `engine_company_notes` (the challenge per company and
  campaign), `engine_upload_contacts` (which contacts the upload gave, in order). Uploaded contacts are `engine_contacts`
  rows with anchor `operator_upload` and a `phone`; an uploaded email is an `engine_contact_emails` row with source
  `operator`.
- Screening still runs and records its score, but an uploaded company always goes on to research (only a permanently
  closed or identity-ambiguous one stops). The challenge link is fetched there and stored as `linked_page` evidence only
  when it names the company; LinkedIn links are not fetched.
- The challenge reaches research and the buyer step through `research.with_note` as a line labelled "a lead to check,
  not evidence". The draft writer never sees it.
- Buyer step: with uploaded contacts, no web search for people; the buyer model rates the uploaded people (one
  `operator_upload` source) and code chooses; nobody fitting → the first listed. Without, discovery as before.
- LinkedIn check: an uploaded profile is added by username (`import_usernames`), then the "posted recently" search sets
  `recent_activity`; the route is LinkedIn either way, shown as "LinkedIn DM, not active" when false.

For an upload campaign the Ranked opportunities page shows the **company board** (`engine/board.py`, read-only):
every company with its contact, channel, current step and cost. A company opens `/engine/companies/{id}?campaign=`:
the eight steps with their status and reason, your note, the contacts and the spend against the budget.

**Batches (D-071).** A list of any size is worked on `engine.budgets.upload_batch_size` (10) companies at a time, in
the order of the sheet or text (`engine_company_notes.position`; `released_at` marks the companies started). The upload
screens the first batch. When every company started so far is finished on the board (`uploads.batch_ready`), the board
shows **Start the next 10**; pressing it calls `uploads.release_next`. Nothing starts by itself. A company not started
yet shows "waiting its turn". Lists from before migration 030 count as fully started.

**Progress and what to do (D-070).** Only the company name is required: a missing country is left blank with a
warning; a company without a website is listed once as left out ("no website, so it cannot be researched"). While a
list has unfinished companies the board shows "N of M companies finished" with a bar, and refreshes itself every 30
seconds (`data-refresh`; skipped while you type or the tab is hidden). A company is finished when all eight steps are
done or its current step is stopped or waiting for you. Each working step says what is happening: running for how
long against the usual time (median of the last 14 days for that task kind), or its place in line and an estimated
start, or why it will not start (list paused, no worker). Each stopped or waiting step says what you can do; later
steps say "starts by itself after …". The board's **For you** column and the company page's **What you need to do**
box show the same. An identity question is answered there: **A different business** confirms and screens it, **The
same business** leaves it out as a duplicate (`POST /engine/companies/{id}/identity`, audited).
Screening a company from an uploaded list skips the Indeed and review pulls (D-079): your sheet carries the pain
points, so it reads the homepage, checks each pain point's link and quote, and makes one model call, in seconds. The
worker runs up to `engine.parallel_tasks` (4) tasks at once.
A step whose task failed shows **Try again** on the company page: a new task doing the same work (`tasks.retry`,
`POST /engine/campaigns/{id}/retry`, D-072). On the board, every company has a tick box and a play button at the end of its
row (D-081); **Select all** and **Run selected** do the same for many (`POST /engine/campaigns/{id}/run`,
D-078). Run tries every stopped step again, starts a company still waiting for its batch, and wakes the worker at
once. A refused action returns to its page with the message at the top (D-081). A research stop is one
short line; the model's longer reason is folded under **Why**.
The trash icon beside the title deletes an uploaded list after one confirmation: its companies (those in no other
list), research, drafts and tasks go, so the sheet can be uploaded again from scratch; spending rows stay, unlinked.
A list where anyone was already contacted cannot be deleted (`uploads.delete_list`, D-073).

**Pain points from the sheet, no web search (D-074).** Research no longer searches the web: the search ceilings for
screening, research, playbook and verification are 0, and only the buyer step keeps its one contact search. The operator
researches with another tool and uploads one row per pain point with the page's **Link** and a **Quote** copied from it
(`engine_pain_points`). Screening (`screening.collect_linked`) opens each linked page once and checks each quote with the
same normalised match research uses for citations: a found quote stores the passage around it as `linked_page` evidence;
a LinkedIn quote is stored as `operator_quote` evidence without opening the page. Research sees every pain point in the
payload, marked as evidence (cite its source) or as a lead (never a fact), plus the checked ones among its sources. The
company page lists each pain point with its check result.

**When verification does not start (D-075).** Only an enriched, enrichment-eligible or operator-exception opportunity is
verified. The board's "Opportunity verified" step says which case holds: a playbook testing a gap first (running, or
failed with Try again), or the best opportunity's score below `research.enrichment_threshold` (40 since D-076; it was
70), with a **Verify it anyway**
button (`/engine/opportunities/{id}/verify-anyway`, a reason required) that records the operator exception and routes the
company again.

## Email follow-ups (D-112)

- Settings: Mailboxes & controls, Email follow-ups. Per follow-up: a day (2 to 7 after the previous email, or Off) and a prompt. One shared prompt, added where ticked. Stored in `system_controls` key `email_followups`.
- Writing: the worker step `_followups` calls `followups.queue_due` every run. A follow-up due within five minutes gets a `followup_text` task (`prompts/engine_followup.md`, worker `engine_followup`). Rows live in `engine_followups` (writing, ready, sent, skipped, failed).
- Sending: the Follow-ups page (`/followups`). Send or Send all due; Regenerate rewrites; Skip drops one. Each send is an outbox row with `engine_followup_step` 1 to 4, a reply in the first email's thread.
- Stops on: a reply, bounce or opt-out on any email of the draft, suppression, a LinkedIn reply, or the opportunity leaving `sent`.
- Limit: a paused or stopped list writes no follow-ups (its budget refuses spending).

## Sent by hand, stage filter and Contacts (D-114)

- *Already sent* on the draft page, per channel. Email: `sending.mark_sent_by_hand` writes an outbox row with `manual=true`. LinkedIn: `linkedin_send.mark_sent_by_hand` (state `messaged`, `sent_by_hand`), `mark_replied_by_hand` for a reply.
- Follow-ups without a thread (no `provider_sent_uid` on the first email): `engine_followups.subject` (default 'Re: ...') and `ai_subject`.
- `CompanyStatus.bucket` drives the stage filter (`/engine?stage=`); `movable` decides what *Move to contacts* takes (`engine_campaign_companies.moved_at`). `/contacts` lists moved companies (`engine/contacts_book.py`).

## Operator pages

Shared display helpers live in `api/presentable.py` (filters `when`, `day`, `pb_title`, `pb_objective`, `scenarios`,
`words`, `qty`) and `api/readable.py` (`readable`: operator text as headings, points and short paragraphs). Dates are
shown in the server's local time ("Today, 15:22", "9 Dec, 13:45"). The stylesheet link carries the file's modification
time (`asset_v`), so a changed stylesheet is always reloaded.

**D-099: Regenerate.** `drafts.new_angle_brief` lists the draft's earlier versions and the company's sheet items and tells
the drafter to offer a different automation; a redraft must pass the offer check.

**D-100: today's limits.** `engine/limits.today(db, cfg, settings, dry_run=…)` counts each daily limit the way its sender
does and returns `Limit(used, cap, left, reached)` for `linkedin_requests`, `emails`, `linkedin_checks` and
`email_lookups`. The app's `limits_today()` counts in the mode Send would use (dry-run counters while live sending is off).

**D-101: the Kanban board** and **D-103: the split view** were withdrawn by D-104.

**D-102: drafts from the sheet.** `uploads.parse` reads `DRAFT_KEYS` (`email_subject`, `email_body`, `li_note`,
`li_message`) by exact header or `_draft_header`'s word rules, keeping paragraphs (`_para`); a long text in the Email or
LinkedIn column counts as a draft. Each row's texts go to `engine_sheet_drafts` with the row contact's `person_key`
(`contact_key`). `sheet.addressee` makes the buyer step choose the contact the drafts name; `sheet.draft_for` gives the
draft step that contact's texts (or the row with no contact), and `drafts.sheet_output` turns them into the first version
with no model call (`sheet.fill` fills [First name] and [Company]). `engine_drafts.sheet_email` and `sheet_linkedin` mark
the operator's own text: `drafts.problems` then blocks only on the opportunity's verdict, and
`linkedin_texts.problems` only on `hard_problems` (both texts present, note within `note_max_chars`); the rest comes from
`drafts.warnings` and shows as "From your sheet, word for word" beside the part. A full model regeneration of a part
clears its flag; with one LinkedIn text from the sheet, `queue_texts` asks the model for the other only (`only`), and its
semantic check judges only the new text.

**D-104: LinkedIn gets 24 hours before a paid email lookup; the plain list is back.** `buyers.record` queues a
ReachHunt lookup only for the buyer, and only when LinkedIn is not in use. With LinkedIn on, `linkedin.run_checks` runs
`email_lookup.retry_pending` (Reacher, then ReachHunt) for a buyer it sends to the email route, and
`linkedin_send._emailing` does the same when the email path starts after `accept_wait_hours` or `reply_wait_hours` (both 24).
`max_requests_per_day` is 25. The list page is the D-098 list with the D-100 limits; a draft or a company opens on its own
page.

## A new sheet joins the open list (D-115)

- An upload or pasted list goes into the list shown on Ranked opportunities: the newest running uploaded list with a company not yet moved to Contacts.
- New companies come after the existing ones, in the sheet's order, and wait their turn in the batches of 10.
- A company already in the list is updated from the new sheet (D-116); the upload banner names it.
- The budget grows by the companies added; the upload's per-company budget applies to the list from then on.
- With no open list (everything moved to Contacts, or the list paused or stopped), the sheet starts a new list.
- 20 companies a page.

## Uploading the sheet again updates its companies (D-116)

- A company already in the open list takes the new sheet's data: notes, pain points and automations, and its texts. Contacts are added or updated, never removed.
- Its drafts take the new texts as a new version, part by part:
  - email: unless it was sent or a send is being confirmed;
  - LinkedIn note and first message: unless LinkedIn was started (request sent, or sent by hand).
- A part whose text changed loses its approval, so it waits for your Send again.
- A pain point given again unchanged keeps its check; a new one is unchecked.
- A company already moved to Contacts is left as it is.
- The upload banner lists the companies updated and any part kept because it already went.
