# Deploying on Railway (D-065, D-070)

One GitHub repo, one Docker image, one Railway project with two parts:

| Part | What it runs | Public address |
|---|---|---|
| **web** | `dentrebair serve --host 0.0.0.0 --with-worker` (the Dockerfile's command): the review pages behind the password login, plus the worker in the background (sending, mailbox checks, research tasks, the hourly LinkedIn step, the daily control tests), which takes work from the queue every 2 minutes | yes |
| **Postgres** | the database (`railway`) plus a test database (`dentrebair_test`) for the control tests | no |

There is no separate worker service (D-070). Run only one copy of the web service: two copies would each take
work from the queue. The queue's leases keep a task from running twice, but sending and LinkedIn steps are meant to
have one owner.

## 1. Before you start

1. **Plan.** Reacher's free email checks need outbound port 25. Railway's community forum says this is open on Pro and
   above only. On Hobby, Reacher gets no answers and every address lookup falls through to ReachHunt (20,000 credits
   each). Check your plan's networking page before relying on Reacher.
2. **Password hash.** On your Mac, in the project folder: `.venv/bin/dentrebair hash-password`. Type a password of
   12 characters or more, twice. Copy the line it prints (it starts with `scrypt:`). Keep the password in your
   password manager; the hash is what Railway stores.

## 2. Create the project

1. Railway > New project > Deploy from GitHub repo > `Dentrebair/outreach-sm`, branch `main`.
   Railway finds the `Dockerfile` and builds it. This service is **web**.
2. In the project: New > Database > PostgreSQL.

## 3. Web service settings

- **Custom Start Command: leave empty.** The Dockerfile's command starts the pages and the worker together; a start
  command here replaces it (and a migration command here would run and then stop the service).
- **Pre-deploy Command** (runs new database migrations before each deploy):
  `python -c "from dentrebair.persistence.db import get_db; print('applied migrations:', get_db().migrate())"`
- Networking: Generate domain.
- Healthcheck path: `/healthz`

## 4. Variables (web service)

In the web service's Variables tab, add every line from your `.env.local` except the database ones, then:

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (use the Postgres service's real name if Railway gave it a suffix) |
| `TEST_DATABASE_URL` | the same address with `/railway` at the end changed to `/dentrebair_test` |
| `OPERATOR_PASSWORD_HASH` | the `scrypt:` line from step 1.2, never the password itself |
| `SESSION_SECRET` | any long random string (keeps you signed in across restarts) |
| `LIVE_SENDING_ENABLED` | `false` for now |
| `REACHER_BINARY` | leave unset: the image sets it |

Type the values into Railway yourself; never paste them into a chat.

## 5. Move the data

1. On the Mac: stop the local hourly LinkedIn loop and the local server, so only one copy ever acts on a prospect.
2. Back up the local database: `pg_dump -Fc -d dentrebair -f dentrebair-for-railway.dump`.
3. In Railway, open Postgres > Connect > Public Network and copy the connection address (it must show a real
   `….proxy.rlwy.net:<port>`, not `${{…}}`).
4. Restore: `pg_restore --no-owner --no-acl -d "<public address>" dentrebair-for-railway.dump`.
5. Create the test database: `psql "<public address>" -c "CREATE DATABASE dentrebair_test"`.
6. Check the counts match (drafts, budget ledger, audit log) before going further.
7. Remove the Postgres public address again (Settings > Networking). The app uses the private network.

## 6. First start and checks

1. Deploy. The log shows `applied migrations: […]`, then `Uvicorn running on http://0.0.0.0:8080`. Open the web
   domain: the sign-in page appears; sign in.
2. Ranked opportunities shows no "Nothing is taking work from the queue" notice within a few minutes of starting.
3. Mailboxes & controls > Mailbox health > Check now: every mailbox healthy.
4. The log shows `controls PASSED` within a few minutes (the control tests against `dentrebair_test`).
5. Only then set `LIVE_SENDING_ENABLED=true` on the web service, and redeploy.

## 7. Stopping and starting

- Stop the web service from its deployment menu; redeploy to start it again. The database keeps your data meanwhile.
- While it is stopped nothing is sent and nothing is researched; LinkedIn waits that fall due are acted on when it
  runs again.
- Emergency stop (Mailboxes & controls) halts sending and research without stopping anything.

## Later

- ReachHunt webhooks (L4) need the web domain: Settings > Webhooks in ReachHunt, with a secret header.
