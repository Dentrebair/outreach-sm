# Deploying on Railway (D-065)

One GitHub repo, one Docker image, one Railway project with three parts:

| Part | What it runs | Public address |
|---|---|---|
| **web** | `dentrebair serve --host 0.0.0.0` (the review pages, behind the password login) | yes |
| **worker** | `dentrebair worker` (sending, mailbox checks, research tasks, the hourly LinkedIn step, the daily control tests) | no |
| **Postgres** | the database (`railway`) plus a test database (`dentrebair_test`) for the control tests | no |

## 1. Before you start

1. **Plan.** Reacher's free email checks need outbound port 25. Railway's community forum says this is open on Pro and
   above only. On Hobby, Reacher gets no answers and every address lookup falls through to ReachHunt (20,000 credits
   each). Check your plan's networking page before relying on Reacher.
2. **Password hash.** On your Mac, in the project folder: `.venv/bin/dentrebair hash-password`. Type a password of
   12 characters or more, twice. Copy the line it prints (it starts with `scrypt:`). Keep the password in your
   password manager; the hash is what Railway stores.

## 2. Create the project

1. Railway > New project > Deploy from GitHub repo > `Dentrebair/outreach-sm`, branch `evolve-python-pipeline`.
   Railway finds the `Dockerfile` and builds it. This first service becomes **web**.
2. In the project: New > Database > PostgreSQL.
3. New > GitHub repo > the same repo and branch again. This second service becomes **worker**.

## 3. Settings for each service

**web** (Settings):
- Start command: `dentrebair serve --host 0.0.0.0`
- Networking: Generate domain.
- Healthcheck path: `/healthz`

**worker** (Settings):
- Start command: `dentrebair worker`
- No domain.

## 4. Variables (both services)

In each service's Variables tab, add every line from your `.env.local` except the database ones, then:

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` |
| `TEST_DATABASE_URL` | the same address with `/railway` at the end changed to `/dentrebair_test` |
| `OPERATOR_PASSWORD_HASH` | the `scrypt:` line from step 1.2 |
| `SESSION_SECRET` | any long random string (keeps you signed in across restarts) |
| `LIVE_SENDING_ENABLED` | `false` for now |
| `REACHER_BINARY` | leave unset: the image sets it |

Type the values into Railway yourself; never paste them into a chat.

## 5. Move the data

1. On the Mac: stop the local hourly LinkedIn loop and the local server, so only one copy ever acts on a prospect.
2. Back up the local database: `pg_dump -Fc -d dentrebair -f dentrebair-for-railway.dump`.
3. In Railway, open Postgres > Connect and copy the **public** connection address.
4. Restore: `pg_restore --no-owner --no-acl -d "<public address>" dentrebair-for-railway.dump`.
5. Create the test database: `psql "<public address>" -c "CREATE DATABASE dentrebair_test"`.
6. Check the counts match (drafts, budget ledger, audit log) before going further.

## 6. First start and checks

1. Redeploy web and worker. Open the web domain: the sign-in page appears; sign in.
2. Mailboxes & controls > Mailbox health > Check now: every mailbox healthy.
3. The worker's log shows `controls PASSED` within a few minutes (the control tests against `dentrebair_test`).
4. Only then set `LIVE_SENDING_ENABLED=true` on the worker and the web service, and redeploy.

## 7. Stopping and starting

- Stop a service from its deployment menu; redeploy to start it again. The database keeps your data meanwhile.
- With the worker stopped nothing is sent, and LinkedIn waits that fall due are acted on when it runs again.
- Emergency stop (Mailboxes & controls) halts sending and research without stopping anything.

## Later

- ReachHunt webhooks (L4) need the web domain: Settings > Webhooks in ReachHunt, with a secret header.
