# Pipeline engine (`src/dentrebair/engine/`)

Built inside the existing Python app (D-044). Since D-088 the operator's sheet is the research: each uploaded or pasted
company goes through the sheet check (`screen` task: the sheet's linked quotes checked against their pages, then the
offer, claims and readiness taken from the sheet), contacts (`buyer`), the LinkedIn check, the drafts (`draft`, images,
LinkedIn texts) and the operator's Send. D-118 removed the old pipeline (Campaigns, Approvals, Learning, Playbooks
pages) and the engine's own research machinery (Maps sourcing, screening scores, AI research, verification, solution
and playbook steps); their tables and rows stay in the database. Only `engine/sending.py` sends, one approved email
at a time when the operator clicks, and only when live sending is on.

## Layout

| Module | Role |
|---|---|
| `base.py` | `StrictModel`: Pydantic v2 with `strict=True` and `extra="forbid"`. Parse JSON with `parse_json`, so enums, dates and UUIDs arrive as JSON strings. |
| `enums.py` | Stages, task and company states, termination reasons, budget levels. A test pins them to the SQL CHECK lists. |
| `states.py` | The only code that changes a task or company state. Rejected and monitor need a reason, and every terminal task status needs a termination reason. |
| `budget.py` | Reservations on the existing `budget_ledger`, made before every paid call. |
| `gateway.py` | The single path to paid providers. Covers idempotency, bounded retries, alternatives, and "unavailable" when all fail. |
| `tasks.py` | Durable tasks: idempotent enqueue, leased claims, restart recovery, outcomes. |
| `untrusted.py` | Screens external text and wraps it as data before it reaches any prompt. |
| `llm.py` | Structured model calls through the existing OpenRouter gateway, charged to the engine budget. |
| `providers/` | The Search interface (Exa live adapter in `exa.py`, mock in `mocks.py`). |
| `identity.py`, `countries.py` | Canonical domains and duplicate lookups; country names to codes. |
| `evidence.py` | Evidence records, and homepage and sheet-link excerpts. |
| `uploads.py`, `paste.py`, `sheet.py`, `screening.py` | Sheet and pasted-text intake (D-068 onward), the list and batches; `screen` task: the sheet check and the opportunity taken from the sheet. |
| `sales.py` | Desire, Urgency and Trust, readiness gates (L1 to L3) and ranking. Code only, no model call. |
| `buyers.py` | `buyer` task: company pages and one search, people checked against their sources and anchored to the company, email verification. |
| `email_lookup.py` | D-062: when ReachHunt may look for a buyer's email, and the lookup steps (people search, add, email search); D-120: FullEnrich's search after ReachHunt. |
| `linkedin.py` | D-063: LinkedIn or email for each chosen buyer (people search, recent-activity filter, add, full-name check). |
| `linkedin_texts.py` | D-063: the LinkedIn connection note and first message: `linkedin_texts` task, checks, approval. |
| `linkedin_send.py` | D-063 L3: the connection request, the first message on acceptance, the email when LinkedIn gets no answer. |
| `drafts.py`, `text.py` | `draft` task, the text checks (AT-43), and review: edit, recipient, approve, reject, CSV export. |
| `images.py`, `image_files.py` | The workflow image for a draft, the logo strip and compression. |
| `sending.py`, `limits.py` | The email send (D-066), its checks and footer; today's daily limits. |
| `followups.py`, `dashboard.py`, `contacts_book.py` | Email follow-ups (D-112), the dashboard (D-113, D-117) and Contacts (D-114). |
| `board.py`, `plain_errors.py` | The Ranked opportunities list and progress; system errors in plain words (D-111). |
| `capabilities.yaml`, `capabilities.py` | Services and proof registry from dentrebair.com: case studies, guides, capabilities. |
| `runtime.py`, `cli.py` | Builds providers and handlers from settings; `dentrebair engine outreach / redraft / image / rank / work / emails / linkedin / status`. |
| `config.py`, `repo.py`, `context.py` | The `engine:` block of `config/default.yaml`, creating campaigns and companies, and the trace context. |

The web pages live in `src/dentrebair/api/`: `app.py` builds the app, `web.py` holds the shared request helpers
(templates, sign-in, CSRF, rendering) and `routes/` has one module per area (`auth`, `lists`, `drafts`, `outreach`,
`settings`).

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

**FullEnrich, the fourth way** (D-120, `integrations/fullenrich/`, migration 038). FullEnrich finds a work email from the
person's first and last name and the company (domain and name; the LinkedIn profile too when known), so it reaches people
who are not on LinkedIn. It runs when `FULLENRICH_API_KEY` is set and `engine.buyers.fullenrich.enabled`: after a ReachHunt
lookup ends without an email (`not_found` or `failed`), or straight away when ReachHunt is not set up (queued ReachHunt
lookups are handed over). Its lookup is a second `engine_email_lookups` row (`provider='fullenrich'`, `job_id` holds the
enrichment id): `queued`, then `finding` (the search is started), then `found`, `not_found` or `failed`. The worker checks a
running search at most every `poll_minutes` (5, as FullEnrich's docs ask) and gives up after `wait_hours` (24). Only
`use_statuses` (DELIVERABLE and HIGH_PROBABILITY, about 2% and 9% bounce) become the recipient; CATCH_ALL and others are
kept, shown, and usable by editing the email. A work email costs 1 credit and a miss costs nothing; credits are kept on
the lookup row. Find email goes to FullEnrich directly when ReachHunt already ended without an email, so the click does not
pay ReachHunt again first. `dentrebair check fullenrich` enriches FullEnrich's free test contact to confirm the key and the
response shape. **Find emails** on Ranked opportunities (D-121, `find_not_on_linkedin`) sends everyone in the list who is
known not to be on LinkedIn (the LinkedIn check or ReachHunt found nobody), has no address and has not been looked for on
FullEnrich yet straight to FullEnrich, starting their searches at once; a ReachHunt lookup still waiting for them closes.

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
across the authorised, active mailboxes (least recently used first), skipping any mailbox already at its daily limit
(D-125); follow-ups always go from the first email's mailbox.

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

`tests/test_engine_foundation.py` covers acceptance tests AT-49 to AT-53 and AT-55 to AT-58, plus:
- the state guards;
- strict-schema behaviour;
- concurrent reservations.

`tests/engine_kit.py` is the shared kit: a scripted engine, the synthetic sheet, and the `outreach` fixture that runs
upload, sheet check, buyer and draft.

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
once; it never sends. **Send selected** (D-131, `POST /engine/campaigns/{id}/send`) sends the ticked companies' drafts on
the chosen channels (LinkedIn DM, Email or both) exactly as each draft page's Send would, using the content hashes
rendered on the list page. D-135: the click approves those versions and records a send batch
(`engine_send_batches` / `engine_send_batch_items`, `engine/send_batches.py`); the LinkedIn request goes as before
(D-133, one by one), an email waiting for LinkedIn is queued per the wait setting, and every other email is handled by
the worker on each pass (`send_batches.run`) in two phases per batch. **Enriching:** every email with no address is
approved with its text bound (as on the LinkedIn route, D-063) and the worker runs Find email for the buyer
(`find_now`: published address and patterns, then ReachHunt, then FullEnrich, at most two searches); an address is
attached only when rated valid, on the company's domain and not suppressed, and when every search ended without one the
item is "no address". Nothing in the batch is sent while any of its emails is still being looked up. **Sending:** then
each email with an address goes through the normal sender. A large ring at the top of the list shows the phase:
addresses checked / emails while enriching, then sent / total, with what the rest wait on and one line per company; it
updates every 5 seconds while the batch is busy (`GET /engine/campaigns/{id}/send-progress`) and can be hidden once
finished.
A refused action returns to its page with the message at the top (D-081). A research stop is one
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

- Settings: Follow-ups, Days and prompts (D-140; was Mailboxes & controls). Per follow-up: a day (2 to 7 after the previous email, or Off) and a prompt. One shared prompt, added where ticked. Stored in `system_controls` key `email_followups`.
- Send now (D-124): the Follow-ups page lists each person's next follow-up not written yet (Upcoming, `followups.upcoming`). Send now on a row, or Send all now, calls `followups.send_now`: the follow-up is written at once (due now, `send_now` set, migration 039) and `followups.send_flagged`, run by `_followups` every worker pass, sends it once written with the same checks as Send. One that fails a check or is refused stays on the page with the reason; the daily limit keeps it flagged for a later run.
- D-126: Send now also covers a follow-up the AI failed to write (written again, sent when written). `followups.overview` returns the Upcoming rows and the held ones; the page lists everyone emailed who gets no follow-up, with the reason from `plan` / `stop_reason`.
- D-127: follow-up writing (`tasks.AFTER_SEND_KINDS`) is claimed and may reserve budget whatever the list's status (`Spend.after_send`), so follow-ups go on after a list is stopped or finished. Send now on a card still being written marks it to go when written, and rewrites it if its task ended without a text.
- D-128: each step on Mailboxes & controls has Send now (N) (`followups.send_now(step=N)`, counts from `followups.due_counts`): follow-up N goes at once to everyone it is next for.
- D-130: Send now ignores the on/off switch and the days (`plan(..., manual=True)`); only the automatic sequence (`queue_due`) needs them.
- D-132: `/sent` (`dashboard.sent_lists`) shows what went, LinkedIn DMs or Emails by a switch; LinkedIn ones not emailed can be ticked and sent through `POST /dashboard/send-emails` (its `next` field returns to the page).
- D-133: `linkedin_send._planned` sends a connection request only `request_gap` (10 to 17 minutes, by row id) after the latest `inviting_at`; until then the row stays `planned` with `waiting_for` starting `QUEUED`, under `_REQUEST_LOCK`. `board.CompanyStatus.bucket` is `sent` once `went_out` (LinkedIn state in `board.SENT_LI` or the draft sent), the same test as `/sent`; `movable` keeps its own test.
- D-134: `uploads._country` uses `countries.COUNTRY_CODES` (one list); `_draft_header` reads a bare `Body` column as `email_body`; subject/body mismatches are one grouped warning (`_few`) naming the unread columns (`Company.extra`).
- D-136: `retry_pending` passes the contact's `anchor` to `_verify_email`; `send_batches._enrich` catches a Find email error per item (outcome `refused`); `progress` adds `title`, `step` and `points` (replacing the dot-joined `summary`).
- D-137: `send_batches.run` sends every item with a recipient on each pass (no batch-wide enriching gate); `_still_searching` releases a held queued lookup (reason prefixed `ASKED`) and closes any open lookup older than `LOOKUP_WAIT` (1 hour) measured from the later of Send and the lookup's start.
- D-138: `uploads.move_to_contacts(db, cid, ids|None, actor)` replaces the hard delete for both delete routes (`/engine/campaigns/{id}/delete`, `/companies/delete`): sets `engine_campaign_companies.moved_at`, cancels queued tasks outside `tasks.AFTER_SEND_KINDS`, withdraws `planned` LinkedIn rows, closes open `engine_send_batch_items`; `uploads.ON_BOARD` keeps moved companies out of `batches`, `batch_ready` and `release_next`. `contacts_book.moved` adds `outcome` (Replied / Sent / Not sent). Live updates: elements with `id` and `data-live="<seconds>"` (`live-status`, `live-send`, `live-board` on the list page, `live-pipe` on the company page, `live-dash` on the Dashboard) are refreshed by `app.js` from a background fetch of the same URL; `data-refresh` and the reloading pollers are gone. `limits.Limit` gained `short` and `since`.
- D-139: `dashboard.earlier(db, dry, known)` reads outbox rows with no `engine_draft_id` (named through `messages` → `contacts` → `companies` when `message_id` is set), one row per lower-cased recipient not in `known`; `people(..., include_earlier=True)` adds them for the Dashboard only (`key` is the draft id, or `r:<address>` for these). `totals` and `per_mailbox` count every live (or dry) outbox row, whichever app sent it; `per_mailbox` matches replies by the same key. `dashboard.DASH_LI` labels every LinkedIn state. The Dashboard's default period is `all`.
- D-140: `engine_send_batch_items.outcome` gains `earlier` (migration 041): Send selected adds one for a part already done (`lists._linkedin_done`, `lists._email_done`) with its detail, and `send_batches.progress` keeps them out of the ring's total (`counts['earlier']`, headline "Nothing new to send" when nothing else). `engine_draft_approvals.jurisdiction_ack` keeps the Send tick (`drafts.approve_seen(..., jurisdiction_ack=)`); `EngineSender._send` reads it when no tick is passed. `countries.send_rules` lists the review and blocked countries for the Send box. `dashboard.per_day` groups outbox rows, replies and LinkedIn requests by day in the sending time zone. `followups.history` and `followups.last_sent` feed the Follow-ups page, which now holds the settings form (`#fu-settings`) and one Send now per follow-up number. Live sections (`app.js`) are held only while a field differs from its loaded value.
- D-141: `followups.by_step(db, sender, rows)` lists, per follow-up number, the people it is next for (from `upcoming` and the page's written/writing/failed rows) with `sends_by_draft` (every email that went, with its time). `POST /followups/send-selected` saves the page's days and prompts (`_save_followups`), refuses a follow-up with no prompt, then calls `send_now(draft_id=, step=)` for each ticked `pick{N}`.
- D-142: `followups.sent_counts(db, dry)` counts outbox emails of engine drafts per follow-up number (`None` = first email). `/followups?step=N` picks the panel shown (default: the first with people); the others render `hidden` so Save still posts every day and prompt; `app.js` switches panels on `[data-step-select]` and keeps `?step=` in the address.
- D-143: `engine/send_selected.py` holds Send selected's per-company send (`send_company`, shared by the list page and the worker), `can_draft`/`start`/`wait_for_drafts` for ticked companies without drafts, and `advance_waits`, run each pass by `engine.cli._send_waits` before `_send_batches`: a waiting company with drafts and nothing running is sent with its drafts' current content hash as the approved version and the batch creator as the approver. `send_batches.progress` adds one `drafting` (or `failed`) line per channel for each wait not yet handed. `EngineLoop(background=True)` (the web worker) runs the pass of tasks on a single extra thread and reports its lines on the next pass; `dentrebair worker` keeps running them inline.
- D-144: `EngineLoop.tick` builds an email lane (`_send_waits`, `_send_batches`) and, every `poll_minutes`, a LinkedIn lane (`_linkedin_checks`, `_lookups`, `_outreach`, `_followups`); with `background=True` both run on a two-thread pool and a failing lane is reported without stopping the other. `linkedin_send._one_request_at_a_time(db)` holds `_REQUEST_LOCK` and `pg_advisory_xact_lock(hashtext('engine-linkedin-request'))` while a planned row is stepped; `run_outreach` re-reads `state, rh_campaign_id, lead_id` under it and skips a row no longer planned.
- D-145: `dashboard.window(start=, end=, period=, tz=)` turns the From / To dates (or a period button) into `since` / `until` (until exclusive) in the sending time zone; `people`, `totals`, `per_day` and `per_mailbox` take both. `dashboard.grouped(days, 'week'|'month')` adds `per_day`'s rows up by Monday-start week or month with a label. `/dashboard?view=day|week|month|mailbox&start=&end=&period=`.
- D-146: `send_batches.progress` adds `failed` and `fail_percent` (the ring's red arc, drawn after the green one) and counts reasons with `_why_not_sent`; `_headline(..., failed)` names both. `_no_address_detail` lists each provider's answer through `_short_reason` (plain words, first sentence, at most 90 characters; a ReachHunt `EmailStatus=` rating becomes "rated <status>"). `suppression.suppress` only records the suppression.
- D-147: `presentable.tone(label)` (template filter `tone`) maps a status label to a stage colour; tables show statuses with `stage(label|tone, label)`. `/sent/send-emails` replaces `/dashboard/send-emails`. Removed: `sending.record_outcome`, `drafts.export` and `drafts.cell`, the outcome and CSV routes, `/followups/send-all`, and `usage_report.per_email`, `per_company_without_email`, `per_mailbox`, `daily_spend` and `recent_alerts`.
- D-148: `followups.on_calendar(people, tz)` sets each person's `last_day` (their latest send, in the sending time zone) and returns month grids with a count per day; the Follow-ups page draws one per follow-up, and app.js hides and unticks the rows of days not picked.
- D-149: `followups.html` shows one tile per step (`steps[n]|length` to send, `counts[none]` or `counts[n-1]` before it, `counts[n]` sent); a tile (`data-step-tab`) shows its section in place. Written follow-ups are `<details class="fu-card">` rows, closed by default.
- D-150: `_ui.html` `progress_bar(key, total, sent, failed, label)` is the shared bar (`data-bar` segments; app.js carries the old width across a live refresh so it moves, not jumps). `followups.send_now(..., touched=[])` collects each (draft, step) it set going; `start_batch` stores them in `engine_followup_batches` / `_items`; `batch_progress` reads each item's state from `engine_followups` (sent, failed, writing, sending). `dismiss_batch` closes a finished bar.
- D-151: `plain_errors.plain` shows an OpenRouter 403 with OpenRouter's own reason (`_OR_403`) and a hint: raise the key's credit limit when the reason mentions a limit, otherwise check the key and account settings.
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

## Sending many emails from the dashboard (D-117)

- *Not emailed yet* on the Dashboard: every draft whose email has not gone, whatever LinkedIn did, including companies in Contacts.
- A row with an address that passes its checks has a tick box; the others say why (no address yet, or the failing check).
- *Send selected* presses Send on each ticked email in turn, the same as on its draft page:
  - sent at once with Send now, otherwise queued until the LinkedIn wait ends;
  - refused if it changed since the page loaded, or if a limit or check stops it.
- A summary (sent, waiting for LinkedIn, not sent with reasons) shows at the top. Up to 100 at a time.
