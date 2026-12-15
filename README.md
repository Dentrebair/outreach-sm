# Dentrebair outreach agent

Takes a sheet of companies the operator researched (pain points, evidence links, automation ideas, contacts, ready
texts), checks it, finds the right contact, and prepares a LinkedIn connection request and an email for each. Nothing
goes out until the operator presses Send.

## How it works

| Step | What happens | Who decides |
|---|---|---|
| 1 Upload | An `.xlsx`/`.csv` sheet or pasted text is read into a list; uploading the same sheet again updates its companies | Operator |
| 2 Sheet check | Each pain point's quote is checked against its linked page; the offer comes from the sheet (an evidenced pain point, else an automation row) | Code |
| 3 Contacts | Contacts from the sheet, else company pages and one web search; emails checked with Reacher, else found with ReachHunt, then FullEnrich (for people not on LinkedIn) | Code checks every name against its source |
| 4 LinkedIn check | Whether the contact is active on LinkedIn (via ReachHunt); active contacts get LinkedIn first, the rest email | Code |
| 5 Drafts | The email, LinkedIn note and first message, taken from the sheet when it has them, else written by the model and checked | Operator edits, regenerates or rejects |
| 6 Send | One click per channel; the email waits for LinkedIn per the setting on Mailboxes & controls; follow-ups are drafted and sent on Send | Operator |

Details: [docs/engine.md](docs/engine.md). Decisions: [docs/decisions.md](docs/decisions.md).

## Quick start (development, dry run)

```bash
uv sync --python 3.12                     # or: python3.12 -m venv .venv && pip install -e .
createdb dentrebair && createdb dentrebair_test
cp .env.example .env                      # fill in what you have; keep LIVE_SENDING_ENABLED=false
.venv/bin/dentrebair init                 # migrations and the configured mailboxes
.venv/bin/python -m pytest                # the whole suite, against dentrebair_test
.venv/bin/dentrebair serve --with-worker  # http://127.0.0.1:8000 (no login, local only)
```

Open **Ranked opportunities**, upload a sheet (template at `/engine/upload-template.xlsx`) or paste text, check the
preview and start. Open a company to review its drafts and send.

## Pages

- **Ranked opportunities**: the open list, its progress, Run, Delete and Move to contacts.
- **Dashboard**: emails, follow-ups, LinkedIn and replies; send many unsent emails at once.
- **Follow-ups**: follow-ups waiting for Send.
- **Contacts**: finished companies and what was sent to them.
- **Mailboxes & controls**: mailboxes, the email wait after LinkedIn, follow-up days and prompts, emergency stop.
- **Usage**: spend per service, per email and per mailbox, with budget alerts.

## Commands

`dentrebair --help` lists everything: `init`, `serve`, `worker`, `poll`, `mailboxes`, `check <provider>`,
`hash-password`, `emergency-stop`, and `engine outreach / redraft / image / rank / work / emails / linkedin / status`.

## Deploying

Railway, one service running `dentrebair serve --with-worker`: [docs/deploy-railway.md](docs/deploy-railway.md).
