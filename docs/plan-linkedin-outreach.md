# Plan: LinkedIn first, email only when LinkedIn gets no answer (D-063)

Status: **approved** by the operator 2026-12-10. L1 (LinkedIn check and route) built 2026-12-10; L2 (note and first message) built 2026-12-11; L3 (request, first message, email when no answer) built 2026-12-11; L4 and L5 not yet.

The aim (operator, 2026-12-10): try LinkedIn first with prospects who are active there. Continue on LinkedIn while they
answer. Find their email address and send the email only when LinkedIn gets no answer in time.

## What stays the same

Sourcing, screening, research, playbooks, verification, reassessment, solution and buyer discovery are unchanged.
The buyer is still the person on the company's own pages who owns the problem (D-052, D-056). The email draft is
written and checked as today (D-064: image only when ticked; the signature links to the website).

## The flow after the buyer is chosen

```
buyer chosen
  -> LinkedIn check (ReachHunt people search, free)
       not on LinkedIn, unsure which profile, or no recent posts
           -> email only, as today
       one profile on the company's domain that posted recently
           -> 1. connection request with a note (text only)
              2. not accepted within 3 hours         -> find the email address, send the email
                 accepted within 3 hours             -> first LinkedIn message (text only)
              3. no reply to that message in 3 hours -> find the email address, send the email
                 they reply                          -> the conversation continues on LinkedIn; no email
```

The rule for every LinkedIn message: if it gets no answer within the wait, the email goes. A LinkedIn reply at any
point, even after the email went, moves the conversation to LinkedIn and stops further email.

## Steps

1. **LinkedIn check.** Reuse the D-062 people search: exactly one LinkedIn member whose company website is the
   company's domain and whose first name matches; never a guess. Keep the search's `recentActivity` flag ("posted on
   LinkedIn recently"; ReachHunt does not say how recent). Only a match with recent posts takes the LinkedIn route.
   The person is added as a ReachHunt lead (1,000 credits) and the full name checked, as in D-062.
2. **Drafts.** The draft model writes three texts from the same verified claims:
   - the connection note: plain text, at most 300 characters (Premium, checked 2026-12-10), no image, no link;
   - the first LinkedIn message: plain text, no image, no link (a website link may be added later, operator undecided);
   - the email, as today.
   All three get the same code checks (verified claims only, numbers from claims, no review sources, no urgency or ROI
   words unless evidenced).
3. **Two approvals: the LinkedIn DM and the email** (operator, 2026-12-11; was one approval for all three). The
   opportunity page has a LinkedIn DM section (note and first message) and an Email section, each with a tick
   (approve), a cross (reject, with a reason) and a regenerate icon. The LinkedIn tick binds the note and the message
   (`linkedin_hash`); the email tick binds the email (`email_hash`). The connection request and first message need the
   LinkedIn approval; the email needs its own when it falls due. Rejecting a part stops that channel until a new version
   is approved, and its reason goes to the model on regenerate. "Reject this prospect" stops both channels; the contact
   stays on record. The email's recipient may not be known yet; see step 6.
4. **Connection request.** ReachHunt's API sends connection requests only through campaigns, and campaign text can
   only fill in `{{firstName}}` and `{{company}}`. So each approved prospect gets a small campaign of their own: a lead
   list with that one person, one `connect` step with their note, withdraw after 21 days. The app creates and starts
   it, then stops and deletes it when it ends (`DELETE /campaigns` with the campaign id).
   The campaign must be written in ReachHunt's `workflow` format: `{"id", "type": "connect", "note",
   "withdrawAfterDays"}`. In the older `sequence` format ReachHunt accepts the note and silently drops it (seen
   2026-12-10), so the app reads the campaign back and refuses to start it unless the note is there word for word.
   Campaign names are limited to 60 characters.
5. **Accepted within 3 hours** (4 until D-080). The app sends the approved first message through ReachHunt's conversation API as soon
   as it sees the acceptance, at any hour, not at the end of the wait (operator, 2026-12-11), and starts a second
   3-hour wait for a reply. Both waits are settings (`engine.linkedin.accept_wait_hours`,
   `engine.linkedin.reply_wait_hours`, 3 since D-080).
6. **No answer in time: find the address, then email.** Only now does the paid email search run:
   - the free steps (address on the website, Reacher patterns) already ran when the buyer was chosen, as today; if one
     of them found a confirmed address, it is used at once;
   - otherwise ReachHunt's email finder runs (D-062, 20,000 credits, charged only if found). It is asynchronous and
     can take hours; the email goes when the address arrives (`lead.email_found` webhook, or polling).

   The found address becomes the recipient only if it is rated valid and is on the company's domain, and the
   approved email then goes without a new click. Every send-time check runs again at that moment (suppression,
   limits, mailbox health, live switch). This needs two changes to existing rules, approved as part of D-063:
   - D-053: a send that happens without a click at that moment, bound to the earlier approval of the exact text;
   - the approval binds the texts, and the recipient is attached afterwards under the rule above. An address the
     operator types in by hand still needs a new approval, as today.

   If no address is found, the email stays unsent and the opportunity is marked "no address"; the LinkedIn request
   stays open until it is withdrawn.
7. **Replies, on either channel.** LinkedIn replies arrive by webhook (`message.received`) and, as a safety net, by
   polling the conversation every 2 minutes (`engine.linkedin.send.poll_minutes`, 2 since D-080; was 60), because ReachHunt only fires that webhook for messages under 10
   minutes old when it picks them up. The poll reads ReachHunt's stored copy of the conversation (its API returns a
   `syncedAt` time for its own last refresh from LinkedIn), so it adds no LinkedIn activity; it runs only for prospects
   inside a wait. Email replies arrive through the existing mailbox monitor. For each reply the
   app drafts an answer from the research and the conversation; the operator edits or approves it with one click;
   the app sends it on that channel. "Not interested" or "stop" on either channel suppresses the person everywhere.
8. **Limits.** At most 10 connection requests a day (setting), under ReachHunt's account limits, which should be
   lowered to about 60 to 70 a week (now 120). Since D-080 the request goes when the operator presses
   Send, at any hour; first messages and emails go as soon as they are due (the working-hours window is removed).

## Webhooks

Available in ReachHunt under Settings > Webhooks (operator confirmed 2026-12-10). From ReachHunt's webhook docs:

- **No signature.** ReachHunt does not sign requests. Authentication is a secret header the operator sets on the
  webhook (for example `X-Webhook-Secret` with a long random value); the app compares it in constant time and answers
  401 on a mismatch. The value lives in `.env.local` and Railway's variables, never in code or chat.
- **Delivery.** HTTPS only, public address, 10-second answer limit (answer 2xx first, then work), retries after 1 min,
  5 min, 30 min, 1 h, 6 h and 24 h. Events can repeat or arrive out of order: the app skips an event `id` it has
  already handled. A webhook that fails every retry, or gets a 404 or 410, is switched off by ReachHunt.
- **Events used:** `connection_request.accepted`, `message.received`, `lead.email_found`, `campaign.lead_failed`.
- **Timing caveat:** ReachHunt checks pending requests "from time to time", so an acceptance can be reported late.
  Before sending the email at the 4-hour mark, the app reads the campaign's target state once more. An acceptance
  reported after the email went still moves the conversation to LinkedIn if they reply there.
- Webhooks need the deployed app's public address. Until then the app polls.

## Data

- Migration 025 (L1, built): `engine_linkedin_outreach`, one row per buyer and opportunity: member and lead ids,
  `recent_activity`, state (`queued`, `adding`, `email_only`, `failed`, then `planned`, `invited`, `accepted`,
  `messaged`, `replied`, `emailed`, `withdrawn`), route (`linkedin` or `email`), reason, credits, timestamps.
- Migration 026 (L2, built): `linkedin_note`, `linkedin_message` and `linkedin_claims` on the draft (and the two texts
  on each version); they join the approval hash when present.
- Later migrations (L3, L4): ReachHunt campaign and conversation ids and the due times on the outreach row;
  `engine_conversation_messages` (every message in and out on either channel, with the operator's approval for each
  one sent); `engine_webhook_events` (event `id` unique, for skipping repeats).
- Migration 027 (L3, built): the campaign id, ReachHunt's invite state and every step's time on the outreach row
  (`inviting_at`, `invited_at`, `accept_due_at`, `accepted_at`, `messaged_at`, `reply_due_at`, `replied_at`,
  `emailing_at`, `emailed_at`, `waiting_for`); states `inviting`, `emailing` and `no_address` added; and
  `engine_drafts.recipient_bound`: false when a LinkedIn-route draft was approved without an address, so an address
  found later (valid, on the company's domain, not suppressed) joins the approved version without a new one.
- **Campaign format checked live** (2026-12-11, two more unstarted campaigns, each deleted at once): ReachHunt keeps the
  `workflow` note and echoes the one-lead selection (`{"mode": "include", "ids": [lead id]}`), but counts a draft
  campaign's audience as 0, even a whole list; targets are worked out when it starts. So the app checks the echoed note
  and selection before starting, and the campaign's targets right after (anyone but this one person: deleted). Its
  default sending settings: 10 an hour, 20 a day per account, Monday to Friday 09:00-18:00 in each lead's time zone.
  Since D-084 the app changes each new campaign's schedule to every day, 00:00-24:00, before starting it
  (`PATCH /campaigns/{id}` with the whole `send` object; ReachHunt accepts an `endHour` of 24); the limits stay.
- **Not yet seen live:** the value of `inviteState` once a request is accepted. The app treats `accepted` or `connected`
  as accepted and stores the raw value it reads (`invite_state`); the first live request (L3's "done when") shows it.
- **Activity filter** (checked live 2026-12-10): ReachHunt's `recentActivity` is a search filter, not a field on each
  result. A filtered search returns a subset of the plain one and the same answer on repeat; the `total` it reports is
  not narrowed, so the check compares member ids, never totals.
- **First run on real buyers** (2026-12-11): KGRN's Ravi Thanki took the LinkedIn route (1,000 credits); AlFares'
  Sami Albaroudi has no LinkedIn profile at the company's domain, so email. ADAMA has no buyer. Two matching fixes came
  out of it: search the company by its first word too ("KGRN" found him, "KGRN Chartered Accountants" did not), and
  accept a first-name field holding only a title ("CA"), leaving the decision to the full-name check. ReachHunt also
  answers 201 when it creates a lead list; the client now accepts that.

## Checks before building (no code)

1. ~~"Observe" mode.~~ Done 2026-12-10: it describes how the account is used (mostly reading, rarely posting), not a
   sending block; the operator has been sending DMs from it.
2. ~~Create one campaign through the API as a draft, read it back, delete it.~~ Done 2026-12-10 with the operator's OK:
   three unstarted campaigns with no audience on the connected LinkedIn account, each deleted at once and confirmed
   gone (none left). Create, read, edit and delete work; the note is kept only in the `workflow` format (step 4).
3. ~~Send one connection request with a note by hand from LinkedIn.~~ Done 2026-12-10: Premium allowed a 300-character
   note with no warning.
4. ~~Find where webhooks are registered.~~ Done 2026-12-10: ReachHunt Settings > Webhooks; set up after deployment.
5. Optional: ask ReachHunt support whether a per-lead text field can be used in a campaign. If yes, one shared campaign
   replaces the per-person campaigns.

## Phases

| Phase | Builds | Done when |
|---|---|---|
| L0 | check 2 | done 2026-12-10 |
| L1 | LinkedIn check, channel choice, migration 025 | built 2026-12-10: `engine/linkedin.py`, `dentrebair engine linkedin`, 18 tests |
| L2 | note and first message: drafts, checks, one approval for all three texts | built 2026-12-11: `engine/linkedin_texts.py`, migration 026, 12 tests |
| L3 | per-person campaign, the two 4-hour waits, find-then-email, working hours | built 2026-12-11: `engine/linkedin_send.py`, migration 027, 21 tests; done when one live request to a friendly contact goes through to the email |
| L4 | replies on both channels: drafted answer, approve, send, opt-out everywhere; webhook endpoint | one live reply answered |
| L5 | pilot: 5 prospects | acceptance within 4 hours, reply rate, channel replied on, credits per prospect, recorded |

## Open questions

1. ~~Wait after the first LinkedIn message.~~ Decided 2026-12-10: 4 hours, the same as the acceptance wait.
2. **Website link** in the first LinkedIn message: not for now (operator, 2026-12-10); revisit after the pilot.

## Risks

- **Most requests will not be accepted within 4 hours.** People often accept days later, so most LinkedIn prospects
  will also get the email. That is the intended behaviour; the pilot measures how many accept in time.
- **Credits.** The paid email search runs only when LinkedIn gets no answer, so a prospect who answers on LinkedIn
  costs 1,000 credits (the lead) instead of up to 21,000.
- LinkedIn's User Agreement forbids automated messaging; the account could be restricted. Low volume, warm-up,
  working hours and close targeting lower the risk; they do not remove it.
- "Posted recently" misses people who read LinkedIn but never post; they get email only.
- The webhook has no signature, only a secret header; anyone who learns the value could post fake events. The app
  re-reads state from ReachHunt's API before acting on an event that would send anything.
- An automatic email to an address found later is the first send without a click at that moment; it is bound to the
  operator's earlier approval of the exact text, and every check runs again before it goes.
