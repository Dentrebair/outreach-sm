# Plan: an industry offer when no pain point has evidence, with honest estimates (D-087)

Status: **superseded by D-088** (`docs/plan-sheet-first.md`): the operator dropped this plan on 2026-12-13 ("I don't want you to
implement that"); the sheet now carries the automation offers. Not built.

The aim (operator, 2026-12-13): when research finds no pain point with checked evidence, do not drop the company.
Understand its business and propose two high-leverage automations that firms of its kind can use. No invented
numbers: any hours or cost shown must come from the method in [manual-work-estimation.md](manual-work-estimation.md).

## What stays the same

- An evidenced pain point always wins. A company with a checked pain point (D-074) goes the way it does today.
- Verification, the solution step, the buyer step, LinkedIn first and then email, and your Send are unchanged.
- Industry context is never presented as a fact about the company (registry `basis: industry_assumption`, D-030).

## The two kinds of message

| | Evidenced (today) | Industry offer (new) |
|---|---|---|
| When | A pain point's quote was found on its page, or a LinkedIn quote you pasted | Research found nothing evidenced |
| Opens with | Their own words or post ("Saw you're hiring two people to reconcile…") | What is common in their industry, as a question ("Most firms like yours… Is that true for you?") |
| Company facts it may state | Anything with checked evidence | Only what their homepage or your sheet shows (services, location, size, tools with a source) |
| Board label | as today | "Industry offer: no evidenced pain point" |
| Ranking | first | after every evidenced company |

## Steps

**E1. The industry offer** (when research has nothing evidenced)
1. Research records "nothing evidenced" as today, then, for an uploaded company, creates one opportunity of kind
   `industry_offer` instead of stopping.
2. Its two automations come from a per-industry list you approve once (`engine/industry_offers.yaml`), keyed by the
   registry's industries (`registry.yaml`, 22 today). Each entry names the unit of work (for example "one client's
   year-end document set"), the O*NET task or work activity it maps to, and the occupation that usually does it.
   I draft lists for the industries you target; you edit and approve them. For an industry not on the list, the
   model proposes two, marked "not from your list", and the board says so.
3. Verification runs in an industry-offer mode: it fails the opportunity if the message states anything about the
   company beyond its homepage or your sheet, or any number not produced by E3.
4. The draft prompts (LinkedIn note, first message, email) get an industry-offer style: question-led, no claim that
   they have the problem.

**E2. Their tools, only when shown**
1. A new optional sheet column, **Tools**, with a link for each (ChatGPT fills it; the template and the ChatGPT
   prompt are updated).
2. The homepage read notes tools the page itself shows (partner badges, client-portal logins, "we use Xero").
3. A tool with no source is never stated. The message may say "if you're on Xero or QuickBooks…".

**E3. Estimates** (extends `engine/economics.py`, which already computes low / base / high in code from labelled
inputs and blocks unsupported ROI)
1. Every input is stored with `value`, `unit`, `source_url`, `quote`, `retrieved_at` and `kind`:
   `company_stated` | `official_statistic` | `first_party_benchmark` | `vendor_survey` | `assumption`.
2. Hours = volume × minutes per unit ÷ 60; cost = hours × loaded hourly rate (time-driven activity-based costing).
3. The hourly rate comes from a dated data file in the repo, with the source URL per row: BLS OEWS median wage for
   the mapped occupation (May 2025), loaded with the BLS ECEC ratio for the firm's size class (×1.35 for 1–49
   workers); UK from ONS ASHE. The HHS ×2 is the upper bound only. The ECEC ratio double-counts paid leave slightly;
   accepted and disclosed in the note (operator, 2026-12-13).
4. Each estimate gets a grade (manual-work-estimation.md §7):
   - **A** volume and minutes stated by the company: may be stated, with its basis.
   - **B** volume stated, minutes from a named first-party benchmark: may be stated, naming the publisher.
   - **C** volume from headcount or typical, minutes an assumption range: only as a question with the arithmetic.
   - **D** volume unknown: no number at all.
5. **No number** when: high ÷ low is above **10×**; the occupations that might do the work differ in median wage by
   more than **2×** and nothing says who does it; the only source for minutes is a vendor's claim; or any input
   would have to be made up. Both thresholds are design choices approved by the operator, not sourced figures.
6. **Cost only where official wage data exists** (US, UK). **UAE: hours only**, no cost. India: hours only until an
   official occupation wage is verified.
7. Never in a message: a saving stated as fact, a percentage from macro automation studies (McKinsey, Frey &
   Osborne, Eloundou et al.), a US or UK wage converted into local currency, figures to the dollar, or any source
   still marked "(via search summary)" in the note.

**E4. Check the flagged sources** (no code)
Read at the primary source every figure the note marks "(via search summary)" (McKinsey, APQC, OECD, the vendor
surveys, India's PLFS and ILOSTAT) before any of them can be used in a message.

## Phases

| Phase | Content | Done when |
|---|---|---|
| E1 | Industry offer opportunity, the per-industry list, verification mode, draft style, board label and ranking | An uploaded company with no evidenced pain point gets an industry-offer draft that states nothing beyond its homepage and sheet |
| E2 | Tools column and homepage tool notes | A tool appears in a draft only with its source |
| E3 | Estimate inputs with kinds, the wage data file, grades, no-number rules | Grade C and D estimates never appear as statements; UAE drafts show hours only |
| E4 | Source checks | No "(via search summary)" figure is used |

E1 can ship without E3: the industry offer then carries no numbers at all.

## Open questions

1. Which industries to draft automation lists for first. Seen so far: accounting, freight forwarding, healthcare
   operations.
2. Storing the minutes-per-unit figures prospects tell us in replies, to build our own benchmarks over time: a new
   data store, **not approved**; not part of this plan.

## Risks

- Industry offers get fewer replies than evidenced ones, so more messages go out; LinkedIn's limit (10 requests a
  day here, 20 in ReachHunt) and mailbox reputation matter more.
- An offer is only as good as its industry list.
- From outside, minutes per unit has no public source, so most estimates will be grade C (a question) or D (none).
