# Design direction: the operator console

Read this before changing anything under `frontend/`. Changes keep to it, or change it here first with a reason.
The antislop audits in `anti-slop/` check the app against it.

## What it is

A working console for one operator at a desk. They review research, approve or reject outreach, and watch spend.
It is calm and plain on purpose: the operator's attention belongs on the evidence and the email, not on the frame.

Dial: ENERGY 1 / RHYTHM 1 / MOTION 1. The console is calm and its layout is uniform on purpose, so every page reads
the same way. The only motion is the hover and pressed feedback on controls.

## Identity

- **The email as it will be sent.** Drafts are shown on a paper sheet with a soft cast shadow, beside their checks.
  This is the one place with elevation, and it stays light in dark mode, because the recipient reads it on white.
- **Warm greys with one coral accent.** The greys are tinted warm (hue 40 to 70) so long sessions feel like paper, not
  a cold dashboard. Coral appears only in the text caret, text selection, link hover and the focus ring.
- **Status colours mean state, never decoration.** Amber is a warning, red an error or danger, green passed. Each
  one sits beside a word, so no state depends on colour alone.

## Type

- **General Sans** for all text. It is a plain grotesque with open shapes that stays readable in dense tables at 14px.
  It was picked with the Coral theme on 2026-12-08.
- **Geist Mono** only for figures: costs, counts, scores and hashes. Its fixed-width digits line up in table columns
  and make long numbers easy to compare. It is never used for headings or labels.

## Layout

- A left sidebar with the main pages, and the sending state at its foot. Under 60rem it becomes a top bar with a
  sideways row of links.
- Pages are a heading, then sections that are either a table (horizontal rules only) or a definition list. Wide
  tables scroll inside their own box.
- Spacing comes from the scale in `tokens.css`. Cards are 8px radius, fields 6px. The only pills are the alert count
  and the usage meter.

## Rules that keep it working

- Every control is at least 44px tall (`--control-h`), and every field has a label tied to it.
- Light and dark themes follow the system setting until the operator picks one with the "Dark mode" button. Every
  colour is a `light-dark()` token. Text is at least 4.5:1 and control edges and focus rings at least 3:1, in both
  themes.
- Slow actions show "Working…" and ignore a second click (`app.js`). Refusals show an error page inside the app with
  a way back.
- System codes are shown as words ("Approval required"). The exception is setting names the operator types into
  `.env`, such as `OUTREACH_MODE=AUTO_SEND`.
- No invented numbers, people or claims: every figure is a database value or a measured cost.

## The Hallmark stamp

The comment lines at the top of `frontend/static/app.css` record the Hallmark redesign of 2026-12-08. The first three
lines are the stamp Hallmark's checker reads, so they stay.
