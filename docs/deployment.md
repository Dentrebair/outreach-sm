# Deployment guide

A single host is enough: PostgreSQL, one `dentrebair worker` process, the operator UI, and a self-hosted Phoenix.

## 1. Install

```bash
uv sync --python 3.12          # or a 3.12 venv + pip install -e .
createdb dentrebair            # production database
createdb dentrebair_test       # used by `verify-controls`; must contain "test" in its name
cp .env.example .env && chmod 600 .env
```

Secrets live only in `.env` or the process environment; `.env` is git-ignored. Settings refuse to start if mailbox or global limits exceed 20/60, or if the threshold is below 50.

## 2. Telemetry

```bash
uvx arize-phoenix serve        # UI and OTLP on http://localhost:6006
```

Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006/v1/traces` and `PHOENIX_UI_URL=http://localhost:6006`. Leave `TELEMETRY_LOG_PAYLOADS=false` unless you are debugging on a trusted instance.

## 3. Initialise and verify the providers

```bash
dentrebair init                       # migrations + mailbox rows
dentrebair check openrouter           # models available with structured output; usage fields
dentrebair check search               # Exa response fields (confirm the mapping)
dentrebair mailboxes discover         # Hostinger mailbox IDs -> put into .env
dentrebair check hostinger
dentrebair mailboxes health
```

## 4. Authorise mailboxes and run in dry run

1. In the UI under Mailboxes, authorise `info@`, `deepak@` and `outcome@`. Each authorisation is audited.
2. Keep `LIVE_SENDING_ENABLED=false`.
3. Run a campaign end to end, review drafts and approve some. "Send now" records a dry-run send without contacting anyone.

```bash
dentrebair serve --port 8000          # no login: listens on 127.0.0.1 only
dentrebair worker --interval 120
```

## 5. Enable live sending (operator decision)

All of these must be true:

1. `ENRICHMENT_PROVIDER=reachhunt` with `REACHHUNT_API_KEY`, and `dentrebair reachhunt check` passes. Mock-verified addresses are refused for live sending.
2. `SENDER_POSTAL_ADDRESS` is set. It appears in every footer, and live sending refuses without it.
3. `dentrebair verify-controls` passes. It records the attestation that live sending and AUTO_SEND require.
4. `LIVE_SENDING_ENABLED=true` is set and the worker restarted.
5. Mailbox health checks pass (the worker runs them hourly).

Start with lower limits (Mailboxes → Set limit) and `APPROVAL_REQUIRED`.

AUTO_SEND additionally requires `OUTREACH_MODE=AUTO_SEND`, campaign mode `AUTO_SEND`, and activation in the UI. Even then, only recipients in countries whose policy is `allow` are auto-approved.

## Operations

| Task | How |
|---|---|
| Emergency stop | UI button, or `dentrebair emergency-stop on`. Stops sending and campaign processing immediately |
| Pause a campaign | UI, or `dentrebair campaign pause --id ...`. In-flight stages return to their checkpoint |
| Resume an interrupted prospect | Prospect page → Resume from checkpoint |
| Back up | `pg_dump dentrebair`. PostgreSQL is authoritative; Excel exports are copies |
| Benchmark | `dentrebair bench --models a,b --datasets dev,heldout` |

Re-run `verify-controls` after every code change. The attestation expires after 1 day; `dentrebair worker` re-runs the critical tests automatically about every 20 hours (hourly after a failure), and sending pauses while they fail.
