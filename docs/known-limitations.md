# Known limitations and open items

## Needs the operator

- **Email finding in the new pipeline (D-062).** Outbound port 25 is blocked on the network used on 2026-12-10, so Reacher answers "could not connect" and ReachHunt is deliberately not used. After deploying where port 25 is open, run `dentrebair engine emails --retry`. KGRN's mail is on Microsoft 365, whose answers to these checks are often unclear; that counts as a real answer and moves the buyer on to ReachHunt. adamafm.com lists no mail server.
- **Email finding.** Reacher pattern guessing comes first and needs outbound port 25; on a catch-all domain it cannot confirm anything, so those people go to ReachHunt. ReachHunt's email find is started through the API and costs credits per email found; the find endpoints were built from ReachHunt's docs and have not yet been called with your key (run `dentrebair reachhunt check` and one real sync). Only VALID addresses are sent to.
- **Contacts need a LinkedIn profile URL** (found via the search index) to be sent to ReachHunt for email lookup.
- **LinkedIn DMs are outside the agent's control.** Your ReachHunt campaign sends them; the agent only decides who is on *Dentrebair – approved for DM* (operator-approved, not suppressed, live mode). Set the 25-per-day DM limit in ReachHunt (Connected accounts → Limits & warm-up), and use the campaign's exclusions. The agent doesn't read LinkedIn replies or opt-outs from ReachHunt yet, so if someone opts out on LinkedIn, also suppress them in the agent to stop emails. ReachHunt automates your own LinkedIn account through its browser extension, which LinkedIn's terms restrict.
- **Live credentials.** None of OpenRouter, Brave, Hostinger or Phoenix has been called with real credentials. Run the `dentrebair check …` commands and fix any field mapping they reveal before the first campaign.
- **Model quality is unmeasured.** The benchmark cases exist and the harness works, but no live run has been done. Model routing defaults are reasonable starting points, not benchmark winners.
- **Jurisdiction policy.** The per-country table in `config/default.yaml` is a conservative operating default, not legal advice. Have it reviewed, especially for the EU, UK, Canada and Australia.
- **Postal address.** `SENDER_POSTAL_ADDRESS` must be set before live sending.

## Design limits

- **Infographics.** Every outreach email carries one generated image. Images in first-touch cold emails raise spam risk; the image is compressed (about 120 KB), inline, with alt text and a plain-text part, but deliverability should be watched (bounce and reply rates per mailbox). Each generation costs about $0.07, with up to two attempts per email. The vision review is strict but can miss errors; you see and approve the exact image. If no image passes, you choose between regenerating and sending text-only.
- **Savings figures** are limited to the agent's own computed estimate (conservative-to-central scope applied to the remaining monthly manual workload), labelled "estimate". When the workload estimate isn't credible, no figure is offered at all.

- **Bounce detection** relies on parsing returned-mail notices, because Hostinger documents no bounce events. Soft bounces and unusual DSN formats may be missed. Hard bounces with standard `Final-Recipient`/`Status: 5.x.x` are handled.
- **Delivery is never confirmed.** `ACCEPTED` means Hostinger accepted the message; a later bounce is the only negative signal.
- **Reconciliation matches the sent copy by recipient, subject and the first 200 characters of the body.** Two identical messages to the same recipient on the same day could be confused. The duplicate checks prevent that case.
- **Web retrieval** supports HTML and plain text only (no PDF or JavaScript-rendered pages). DNS is checked before each request, but DNS rebinding between the check and the connection is not prevented.
- **Prompt-injection screening** is pattern-based and catches common forms only. The real protection is structural: workers have no side-effect tools, outputs are schema-validated, and decisions are made in code.
- **LinkedIn coverage depends on the search index.** Only profiles and posts the search engine has indexed are visible; many posts are not indexed, so `UNKNOWN` activity is common and means "not found", not "inactive". There is no LinkedIn messaging. Contact employment is `VERIFIED` only when the role appears on the company's own site.
- **Follow-ups** are supported end to end (same mailbox and thread, `inReplyTo`, counted in limits), but they are written by the operator. There is no automatic follow-up drafting.
- **Non-prompt improvement proposals** (research strategy, model routing, config) are recorded and gated, but deployed by editing `config/` under version control. Only prompt proposals have an automated evaluate-and-deploy path.
- **The operator UI has no login.** It listens only on 127.0.0.1 and answers only localhost Host headers; anyone with access to this computer can use it. Exposing it to a network needs a login and TLS in front.
- **Vector search** is not used. Knowledge retrieval is by structured query (kind and industry), per the spec, until a retrieval need is demonstrated.
- **Repository layout** uses `src/dentrebair/<module>` rather than a bare `src/<module>`, so the package is installable and importable without path hacks.
