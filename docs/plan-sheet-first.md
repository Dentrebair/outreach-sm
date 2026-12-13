# The sheet carries the research; the app checks it, finds contacts and drafts (D-088)

Status: **built** 2026-12-13 (D-088 in `docs/decisions.md`). Replaces the D-087 plan (industry offers and estimates),
which the operator dropped: "I don't want you to implement that".

The aim (operator, 2026-12-13): the research is done in ChatGPT and arrives in the sheet: each company's pain points
with their evidence, and, where there is no evidence, the automations that fit its kind of business. The app "just
go[es] through, validate[s] it, and then move[s] it to finding the right contacts", then prepares the LinkedIn DM and
the email. "Just strip away everything else. Keep it simple." Later the same day: "no company search will be done by
app", "no need of chatgpt prompt", and "don't restrict on any columns or any data present in the column".

## The flow for an uploaded sheet

```
upload    only Company is required; any other column is kept as context for the drafts
  -> Evidence checked   open each pain point's link and look for its quote (no model, seconds)
                          quote found, or a LinkedIn quote you pasted  -> evidenced pain point
                          quote not found / page won't open / no quote -> not used
                        offer: the first evidenced pain point in your sheet's order;
                        none -> the first Automation row; neither -> stops: "nothing to offer"
  -> Contact chosen     your contacts first; the web only when none owns the problem (D-086)
  -> Channel decided    LinkedIn check, as before
  -> Drafts written     LinkedIn note, first message and email
  -> Sent               your Send (LinkedIn first, email after 3 hours with no answer)
```

Screening's scoring, research, verification and the solution step do not run for an uploaded company; the
"Evidence checked" step writes the records the contact and draft steps read (`engine/sheet.py`), in code. Playbooks
and ranking stay in the app; playbooks do not run on a sheet company.

The app never searches for companies: `sourcing.company_search` is off, which stops both the Maps search and the old
pipeline's web discovery. Turning it on brings them back.

## The sheet

- **Company** is the only required column. Rows with the same website are one company; rows without a website are
  grouped by name. A company without a website still goes through, but its email addresses cannot be looked up, so
  give its contacts' LinkedIn or email.
- A value the app cannot use (an unknown country, a LinkedIn link that is not a profile, an email that is not an
  address, a fifth contact) is a warning; the rest of the row is kept.
- **Automation** and **Why it fits**, on rows of their own: the offer when no pain point has evidence.
- Any other column (for example "Team size" or "Tools") is kept per company and given to the drafts as the operator's
  context, labelled as never to be stated as fact.

## What a message may say

- **Evidenced pain point**: drafted at L2. The checked quotes are approved claims; the message may refer to them and
  must cite at least one.
- **Automation offer**: drafted at L1, as a question. It cites no claim and states no fact about the company; it names
  the automation as common for businesses like theirs. "Why it fits" is a hint, not a fact.
- Numbers only when they appear in a cited quote; so an automation offer carries none.

## Ranking

Evidenced offers score 80 and automation offers 50, combined with buyer access as before.

## Cost and time per company

No research or verification calls. What remains: the buyer step (one model call; a second plus one search only when
none of your contacts owns the problem) and the drafts.
