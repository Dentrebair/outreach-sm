# Plan: LinkedIn and email together, the prospect picks the channel (proposed D-063)

Status: **proposed**, awaiting the operator. Nothing here is built.

The aim (operator, 2026-12-10): reach each prospect where they appear first and continue wherever they reply first.

## What stays the same

Sourcing, screening, research, playbooks, verification, reassessment, solution and buyer discovery are unchanged.
The buyer is still the person on the company's own pages who owns the problem (D-052, D-056). The email draft is
written and checked as today.

## The flow after the buyer is chosen

```
buyer chosen
  -> LinkedIn check (ReachHunt people search, free)
       not on LinkedIn, unsure which profile, or no recent posts  -> email only (as today)
       one profile on the company's domain that posted recently   -> both channels:
            1. connection request with a note (text only)
            2. about 3 hours later: the email, unless they already replied on LinkedIn
            3. whichever channel they reply on is where the conversation continues
```

There is no fallback timer: the email goes a few hours after the request whether or not the request was accepted.
Only a LinkedIn reply before then cancels the email.

## Steps

1. **LinkedIn check.** Reuse the D-062 people search: exactly one LinkedIn member whose company website is the
   company's domain and whose first name matches; never a guess. Keep the search's `recentActivity` flag ("posted on
   LinkedIn recently"; ReachHunt does not say how recent). Only a match with recent posts gets the LinkedIn request.
   The person is added as a ReachHunt lead (1,000 credits) and the full name checked, as in D-062.
2. **Drafts.** The draft model also writes the connection note: plain text, at most 300 characters (Premium, checked
   2026-12-10), no image and no link. The email follows D-064 (image only when ticked; the signature links to the website). It gets the same code checks as the email (verified claims only, numbers from
   claims, no review sources, no urgency or ROI words unless evidenced).
3. **One approval for both.** The opportunity page shows the note above the email. Approving binds both texts
   (one hash), the recipient and the LinkedIn profile.
4. **Connection request.** ReachHunt's API sends connection requests only through campaigns, and campaign text can
   only fill in `{{firstName}}` and `{{company}}`. So each approved prospect gets a small campaign of their own: a lead
   list with that one person, one `connect` step with their note, withdraw after 21 days. The app creates and starts
   it, then stops and deletes it when it ends.
5. **The email, a few hours later.** `engine.linkedin.email_delay_hours` (default 3) after the request went out, the
   app sends the approved email, unless the person replied on LinkedIn in the meantime. Every send-time check runs
   again at that moment (suppression, limits, mailbox health, live switch). This is a scheduled send, which D-053
   does not allow today (the operator clicks each send), so it needs the operator's approval as part of D-063.
6. **Replies, on either channel.** LinkedIn replies arrive by webhook (`message.received`, once deployed with a public
   address) or by polling conversations every few minutes until then; email replies by the existing mailbox monitor.
   The first reply decides the channel: nothing further goes out on the other one. For each reply the app drafts an
   answer from the research and the conversation; the operator edits or approves it with one click; the app sends it
   on that channel. "Not interested" or "stop" on either channel suppresses the person everywhere.
7. **Limits.** At most 10 connection requests a day (setting), under ReachHunt's account limits, which should be
   lowered to about 60 to 70 a week (now 120). Emails keep their existing limits.

## Data (migration 025)

- `engine_linkedin_outreach`: one row per buyer and opportunity: member and lead ids, `recent_activity`, state
  (`planned`, `invited`, `accepted`, `replied`, `withdrawn`, `failed`), ReachHunt campaign and conversation ids,
  the note, `email_due_at`, `email_cancelled_reason`, timestamps.
- `engine_conversation_messages`: every message in and out on either channel, with the operator's approval for each
  one sent.
- The draft's approval hash also covers the note when there is one.

## Checks before building (no code)

1. ~~"Observe" mode.~~ Done 2026-12-10: it describes how the account is used (mostly reading, rarely posting), not a
   sending block; the operator has been sending DMs from it.
2. Create one campaign through the API as a draft (not started), read it back, delete it: proves the per-person
   campaign route.
3. ~~Send one connection request with a note by hand from LinkedIn.~~ Done 2026-12-10: Premium allowed a 300-character
   note with no warning.
4. Find where webhooks are registered (the API has no endpoint for it; probably ReachHunt's settings page).
5. Optional: ask ReachHunt support whether a per-lead text field can be used in a campaign. If yes, one shared campaign
   replaces the per-person campaigns.

## Phases

| Phase | Builds | Done when |
|---|---|---|
| L0 | the checks above | answered |
| L1 | LinkedIn check, channel choice, migration 025 | channel stored for every buyer; tests |
| L2 | the note: draft, checks, one approval for note and email | note passes the same checks as email |
| L3 | per-person campaign, scheduled email with cancel-on-reply | one live request plus email to a friendly contact |
| L4 | replies on both channels: drafted answer, approve, send, opt-out everywhere | one live reply answered |
| L5 | pilot: 5 prospects | acceptance, reply rate and the channel replied on, recorded |

## Open questions

1. **No image and no link**: for the LinkedIn note only, or for the first email too (the email has the workflow image
   and page link today)?
2. **When a request is accepted** but they have not replied: send nothing more on LinkedIn (recommended; the note and
   email already said it), or a short approved message?
3. **Business hours**: send the request and the email only during the prospect's working hours (09:00 to 18:00 in
   their country), so a 3-hour gap never lands at night? (Recommended.)

## Risks

- LinkedIn's User Agreement forbids automated messaging; the account could be restricted. Low volume, warm-up and
  close targeting lower the risk; they do not remove it.
- "Posted recently" misses people who read LinkedIn but never post; they get email only.
- A scheduled email is the first send that happens without a click at that moment; it is bound to the operator's
  earlier approval of the exact text and every check runs again before it goes.
