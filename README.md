# Dentrebair — Business Opportunity Intelligence and Outreach Agent

Finds companies with consequential operational problems, investigates the process behind each problem, decides with transparent arithmetic whether Dentrebair can automate more than half of the remaining manual workload, and drafts evidence-backed outreach for operator approval.

Opportunity quality comes before volume: most prospects are expected to end as `REJECTED`, `REVIEW_REQUIRED` or `ALGORITHM_ONLY`, each with a recorded reason.

## How it works

| Stage | What happens | Who decides |
|---|---|---|
| 1 Discovery | Planned searches, candidate extraction, deduplication by domain/name, identity check against the company's own site | LLM extracts; code dedupes and verifies quotes |
| 2 Investigation | Sources fetched safely, evidence extracted with verbatim quotes, challenges and existing technology identified, process reconstructed (confirmed vs assumed) | LLM proposes; code verifies every quote against the source |
| 3 Qualification | ELIMINATE → SIMPLIFY → STANDARDISE → OPTIMISE → AUTOMATE; algorithm rubric; workload-based automation scope with conservative bound | **Deterministic**: 8 mandatory gates, strict `> 50%` conservative scope |
| 4 Contacts | Decision-makers matched to the problem; emails guessed by pattern and verified with Reacher, else found via ReachHunt (started by the agent) | Code checks names/roles appear verbatim in sources |
| 5 Outreach | 80–130-word HTML email in the operator's house style plus a generated workflow infographic; deterministic rules, an independent text evaluator and a vision review of the image; bounded revisions | Operator approves the exact text and image |
| 6 Execution | 12 pre-send checks, transactional outbox, idempotency ledger, 20/mailbox and 60/day ceilings, reconciliation of uncertain sends | **Deterministic** |
| 7 Learning | Operator corrections attributed to the earliest upstream failure; proposals benchmarked against the baseline before deployment | Operator approves; protected controls cannot change |

Details: [docs/architecture.md](docs/architecture.md).

## Quick start (development, dry run)

```bash
uv sync --python 3.12                     # or: python3.12 -m venv .venv && pip install -e .
createdb dentrebair && createdb dentrebair_test
cp .env.example .env                      # fill in what you have; keep LIVE_SENDING_ENABLED=false
.venv/bin/dentrebair init                 # migrations + register the three mailboxes
.venv/bin/python -m pytest                # 217 tests, ~14 s
.venv/bin/dentrebair verify-controls      # runs the 87 critical tests, records the attestation
.venv/bin/dentrebair serve                 # http://127.0.0.1:8000 (no login, local only)
```

**Upload companies and contacts (easiest):** open the UI, choose **New campaign**, attach an `.xlsx` or `.csv` (template at `/import-template.xlsx`: company name, website, country, industry, size, and optionally contact name, title, email, LinkedIn), keep "Start researching right away" ticked and create. The agent researches the uploaded companies one at a time in the background; the campaign page shows which company it is on. Contacts from the file are used instead of searching for people, and their emails are verified before anything is sent.

From the command line instead:

```bash
CID=$(.venv/bin/dentrebair campaign create --name "Benchmark" --params campaign.json)
.venv/bin/dentrebair import $CID prospects.xlsx      # or .csv
.venv/bin/dentrebair campaign start --id $CID
.venv/bin/dentrebair run $CID --no-discovery      # research the imported list only
.venv/bin/dentrebair export-excel $CID            # five-sheet workbook in exports/
```

Without `OPENROUTER_API_KEY` the orchestrator refuses to run rather than failing prospects. `SEARCH_PROVIDER=fixture` serves the labelled fixture corpus in `evals/fixtures/sources` (fictional companies) and never touches the live web.

## Commands

`dentrebair --help` lists everything. The main ones are `worker` (the loop that runs campaigns, sends due messages, reconciles and polls mailboxes), `send-due`, `poll`, `bench`, `learn`, `check <provider>`, `metrics`, `emergency-stop on|off`.

## Playbooks

The **Playbooks** page (`/playbooks`) changes what the agent proposes and how it writes. You write one instruction in plain words; the `playbook_builder` worker turns it into a playbook (a name, 3-6 scenarios for *when to use* it, and instructions for the automation scope, the email and the image), and nothing is saved until you confirm it. Anything in your instruction that code enforces otherwise (for example a longer email) is left out and listed. A playbook may set its own email length (within 40-160 words, checked by code) and a *research focus*; the research focus of every active playbook is given to research for each company, because the playbook is chosen only after research. Every researched company is labelled with the playbook that fits it, qualified or not (campaign page and the workbook's Companies sheet). The **master configuration** at the top of the page (countries, industries, company size, research timeframe, services offered, companies per campaign) prefills new campaigns and tells the builder and scope design what Dentrebair offers. After researching a company, the agent picks the active playbook that fits it best (a campaign can limit which ones it may use) and orders the company's challenges by fit. It then designs two different automation scopes (`qualification.scopes_per_company`), and the stronger qualifying one goes into the email. Each edit is a new version, and every opportunity records the version that shaped it. *Preview* re-runs scope design and drafting on an already-researched company without new searches and without creating a real email.

Playbooks add to the base prompts in `prompts/`; they never replace them. Qualification, evidence verification, the length check, approval and sending are code and do not read playbook text. Text that tries to switch them off is refused when saved.

## Usage and budgets

The **Usage** page (`/usage`) shows every external service (Exa, OpenRouter AI and images, Reacher, ReachHunt, Hostinger): calls, volume and spend today, this week and in total; what was spent on each drafted email; sends per mailbox against the 20/day limit; and the daily spend for the last 14 days. Every call is recorded in `service_usage`, tagged with its campaign, company and email.

Each time a service passes another 10 % of its budget (`monitoring.alert_step_percent`), an alert is shown on every page until acknowledged, and `dentrebair worker` prints it. Exa is measured against `monitoring.services.exa.budget_usd` (default $10) and stops cleanly at 100 %. Use "Reset after top-up" on the Usage page once you add credits. OpenRouter and ReachHunt are measured against their live balances.

## Status of integrations

| Integration | Status |
|---|---|
| OpenRouter | Implemented against the current docs; untested with a live key in this environment |
| Exa search (Brave as alternative) | Implemented from Exa's docs; needs one live check (`dentrebair check search`) |
| Hostinger Mail API | Implemented from the official OpenAPI spec v1.4.0; untested with a live token |
| ReachHunt | Implemented from the official OpenAPI spec; read-only calls verified with your key. Email lookup is started by you in the ReachHunt app; LinkedIn DMs run in your own ReachHunt campaign |
| LinkedIn | No LinkedIn API. Profiles and posts are taken from the web search index only; linkedin.com is never fetched |
| Phoenix | OTLP export implemented and tested in-memory; not yet pointed at a running Phoenix |

See [docs/integrations.md](docs/integrations.md), [docs/deployment.md](docs/deployment.md), [docs/evaluation-results.md](docs/evaluation-results.md) and [docs/known-limitations.md](docs/known-limitations.md).
