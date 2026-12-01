# Integrations: verified facts and open dependencies

Each adapter was built from the provider's own documentation, read on 2026-11-30. Where a live response could not be pulled (no credentials in the build environment), this is stated, along with the command that verifies it.

## OpenRouter (model gateway)

These facts come from the docs and from a real `GET /api/v1/models` response:

- `POST https://openrouter.ai/api/v1/chat/completions` with a Bearer key.
- Structured output uses `response_format: {type: "json_schema", json_schema: {name, strict, schema}}`.
- Provider preferences `require_parameters: true` and `data_collection: "deny"` are sent with every request.
- Every response includes `usage.prompt_tokens`, `usage.completion_tokens` and `usage.cost`. The old `usage: {include: true}` flag is deprecated, so the client doesn't send it.
- `/models` returns `pricing.prompt` and `pricing.completion` (USD per token, as strings) and `supported_parameters`.
- The default models were confirmed present, with structured-output support:
  - `anthropic/claude-haiku-5.5`: light tier
  - `anthropic/claude-sonnet-5.5`: reasoning tier
  - `anthropic/claude-opus-5.5`: escalation
  - `openai/gpt-5.6-terra`: independent evaluator
- Strict mode is off by default (`strict: false`) because strict-mode schema support varies by provider. Every output is validated locally against Pydantic either way.

**To verify with a key:** `dentrebair check openrouter` checks the configured models and makes one call.

## OpenRouter Image API (workflow infographic)

Verified from OpenRouter's image-generation docs and one live call:
- `POST /api/v1/images {model, prompt, aspect_ratio, resolution, response_format: "b64_json"}` returns `{"data": [{"b64_json", "media_type"}], "usage": {"cost"}}`.
- Billing is all-or-nothing: a failed generation returns 502 and is not billed. A 402 means insufficient credits.
- Per-endpoint parameters come from `GET /api/v1/images/models/{id}/endpoints`. `google/gemini-3.1-flash-image` accepts `21:9` (the closest to a 2.5:1 email strip) and resolutions 512, 1K, 2K and 4K, but has no output-compression setting. The agent therefore compresses to JPEG itself with Pillow: 1200 px, at most 250 KB.
- **Minimum-balance hold.** Before generating, OpenRouter reserves the model's maximum possible cost against the account balance. With $2.87 left, `google/gemini-3.1-flash-image` was refused with 402 `limit_source=openrouter_credits`, while `google/gemini-3.1-flash-lite-image` ($0.034/image, also 21:9) went through. The agent tries Flash first, then Flash-Lite. Keeping a few dollars more in the account lets the higher-quality model run.
- The vision review sends the image as an `image_url` data-URL content part to the evaluator model (`openai/gpt-5.6-terra`, which accepts image input).

## Brave Search

- The docs confirm: `GET https://api.search.brave.com/res/v1/web/search`, header `X-Subscription-Token`, parameters `q`, `count`, `country` and `freshness`.
- **Not yet verified live:** the mapping of `web.results[].{title, url, description, page_age}`. Run `dentrebair check search` once with a key; it prints the real field names.
- Brave's per-query price isn't in config; set `budgets.search_cost_per_query` to your plan's price.

## Hostinger Mail API (sending and mailboxes)

Source: the official OpenAPI spec, `https://api.mail.hostinger.com/openapi/openapi.json` (v1.4.0).

**Authentication.** The API uses `Authorization: Bearer <Mail API token>`. Create the token in hPanel under Agentic Mail → API access. Hosting-API tokens do not work.

**Endpoints used:**

| Purpose | Call |
|---|---|
| Mailbox IDs | `GET /api/v1/me` |
| Send | `POST /api/v1/mailboxes/{id}/send` |
| Search a folder | `POST .../folders/{folder}/messages/search` |
| Message text | `GET .../messages/{uid}/text` |
| Raw source | `GET .../messages/{uid}/source` |
| Quota | `GET /api/v1/mailboxes/{id}/quota` |

**What the spec implies:**

- **Send returns `204` "accepted for delivery".** It returns no message ID and supports no idempotency key or custom headers. Delivery failures are not reported on this call. So `ACCEPTED` never means "delivered", and reconciliation finds the copy that Hostinger saves to `INBOX.Sent`.
- **Search filters `subject`, `from`, `to`, `cc` and `body` are OR-combined.** The client searches by `to` plus `since`, then matches subject and body locally.
- **Send can return 500, 502 or 504, which are treated as UNCERTAIN.** 401, 403 and 422 are definite failures, and 429 is retryable.
- **Follow-ups thread with `inReplyTo: {uid, folder}`,** which references the copy in the Sent folder.
- **No bounce endpoint or delivery event is documented.** Bounces are parsed from returned-mail notices in `INBOX` (RFC 3464).
- **Webhooks only offer `message.received`, and their signature scheme is unclear in the docs.** The monitor therefore polls; webhooks are not used.
- **An MCP server exists at `https://mcp.mail.hostinger.com/mcp`.** The app uses the REST API instead, because the running application must not depend on an MCP client.

**To verify with a token:**

- `dentrebair mailboxes discover` lists the mailbox IDs to put in `.env`.
- `dentrebair check hostinger` prints the real response field names.
- `dentrebair mailboxes health` runs the health check.

## ReachHunt (email lookup and the LinkedIn DM audience)

Source: the official OpenAPI spec `https://docs.reachhunt.ai/openapi.json` (v1.0.0), checked with read-only calls using your key (`GET /accounts`, `/accounts/{id}/limits`, `/leads`, `/leads/{id}/prospects`, `/credits/info`, `/credits/operations`).

**Basics.**
- Base URL `https://api.reachhunt.ai/api/v1`, header `Authorization: Bearer <key>`.
- Responses use the envelope `{status, data, error}`. A refusal can arrive as HTTP 200 with `status: false`.
- 429 means an account limit was hit and is retried.
- Your workspace has one connected LinkedIn account, and your credits include `emailFindCredits` and `emailVerifyCredits`.

**Email lookup is asynchronous and operator-triggered.** The API documents no email endpoints, and live lead records carry `foundEmail`, `emailStatus` (`valid` observed), `emailCheckedAt` and `linkedinEmail`. The flow:
1. Stage 4 queues each contact's LinkedIn handle with `POST /leads/{enrichListId}/import {sourceType: plain_text, content: "<handle per line>", accountId}` and moves the prospect to `AWAITING_ENRICHMENT`.
2. You select the new leads in ReachHunt and run **Enrich email**.
3. `dentrebair worker` (or `dentrebair reachhunt sync`) reads `GET /leads/{enrichListId}/prospects`, matches leads by handle and stores the email:
   - `valid` → VALID
   - `catch_all` → ACCEPT_ALL
   - `invalid` → INVALID
   - anything else → UNKNOWN

   Only VALID is eligible. A prospect then moves to `CONTACTS_READY`, or to `NO_ELIGIBLE_CONTACT` if nothing usable was found.

**DM audience.** The agent does not send LinkedIn messages. After you approve someone's outreach in the agent, it adds them with `POST /leads/{dmListId}/prospects {platformIds}` to *Dentrebair – approved for DM*. That only happens when live sending is on, the campaign is running and there is no emergency stop. Point your ReachHunt campaign at that list. Suppressed people (opt-outs, hard bounces, operator) are removed from both lists with `DELETE /leads/{id}/prospects {ids}`.

**Lists.** Both lists are created on first use. They're found by name if they already exist, and the IDs are remembered. Set `REACHHUNT_ENRICH_LIST_ID` / `REACHHUNT_DM_LIST_ID` to use existing lists instead.

**Permissions.** Queueing lookups and reading results belong to the contacts principal. Changing the DM list belongs to the execution service only.

**Commands.** `dentrebair reachhunt check` (read-only), `status` (read-only) and `sync`.

## LinkedIn: via the web search index only

There is no LinkedIn integration. LinkedIn data reaches the agent only as search results from the configured search provider; `linkedin.com` stays on the no-fetch list, so no LinkedIn page is ever requested (`agents/contacts/indexed_profiles.py`).

- **Profiles.** Contact research runs `site:linkedin.com/in "<company>" ...` queries. The contact identifier may use a profile result's title or snippet ("Name - Role - Company | LinkedIn") as the verbatim role excerpt, and a profile URL is stored only if it appeared in the results. Roles found this way stay `UNVERIFIED` because index snippets can be stale; `VERIFIED` still requires the company's own site.
- **Recent activity.** For up to `contacts.max_activity_lookups` contacts (default 2), one query `site:linkedin.com/posts "<name>" "<company>"` finds indexed posts. A post counts only if its result names every token of the person's name. A dated post within 7/30/90 days marks that window `ACTIVE`. No dated post means `UNKNOWN`, never inactive. Posts sharing at least `contacts.activity_relevance_min_terms` keywords with the challenge are marked relevant.
- **Ranking.** Among contacts of the same seniority, one with a recent relevant post is preferred.
- **Dates.** Taken from the search result's age field: ISO dates or relative ages such as "3 days ago". Whether Brave returns `page_age`, `age` or both for LinkedIn results should be confirmed with `dentrebair check search --query 'site:linkedin.com/posts dentrebair'`.
- **Suppression** still matches the stored profile URL, so an opted-out person is suppressed however they are found later.

## Telemetry (licences checked)

| Project | Licence |
|---|---|
| OpenTelemetry Python | Apache-2.0 |
| OpenInference | Apache-2.0 |
| Arize Phoenix | Elastic License 2.0 |

Elastic License 2.0 permits self-hosting for internal use but not offering Phoenix to third parties as a managed service. Self-hosted Phoenix accepts OTLP over HTTP at `http://<host>:6006/v1/traces`. The project name is sent as the resource attribute `openinference.project.name`.
