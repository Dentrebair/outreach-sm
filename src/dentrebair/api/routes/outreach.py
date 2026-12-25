"""After sending: Contacts (D-114), the dashboard (D-113, D-117) and email follow-ups (D-112)."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from dentrebair.engine.plain_errors import plain
from dentrebair.api.web import Web


def register(app: FastAPI, w: Web) -> None:
    # the shared helpers (api/web.py) under their usual names, so route bodies read as before the split
    (runtime, is_https, operator, csrf, render, back, engine_cfg, uid, send_email, safe_next) = (
        w.runtime, w.is_https, w.operator, w.csrf, w.render, w.back, w.engine_cfg, w.uid, w.send_email, w.safe_next)

    @app.get("/sent", response_class=HTMLResponse)
    def sent_page(request: Request, view: str = "linkedin", user: str = Depends(operator)):
        """D-132: what went, LinkedIn DMs and emails on one page with a switch; LinkedIn ones not emailed yet can be
        ticked and emailed."""
        from dentrebair.engine import dashboard as dash
        from dentrebair.engine.sending import EngineSender
        lists = dash.sent_lists(runtime().db, dry=EngineSender(runtime(), engine_cfg()).is_dry_run())
        view = view if view in lists else "linkedin"
        return render(request, "sent.html", view=view, lists=lists,
                      to_email=sum(1 for p in lists["linkedin"] if p["sendable"]))

    @app.get("/contacts", response_class=HTMLResponse)
    def contacts(request: Request, q: str = "", moved: int = 0, user: str = Depends(operator)):
        """D-114, D-138: the companies deleted from Ranked opportunities, labelled sent or not sent."""
        from dentrebair.engine.contacts_book import moved as moved_rows
        from dentrebair.engine.sending import EngineSender
        r = runtime()
        return render(request, "contacts.html", rows=moved_rows(r.db, q=q[:100], dry=EngineSender(r, engine_cfg()).is_dry_run()),
                      q=q[:100], moved=moved)

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page(request: Request, period: str = "all", view: str = "day", start: str = "", end: str = "",
                       user: str = Depends(operator)):
        """D-113: emails, follow-ups, LinkedIn and replies; everyone contacted, best reply first. D-145: one breakdown
        (by day, week, month or mailbox) and a From / To date range for the whole page; the period buttons fill it."""
        from dentrebair.engine import dashboard as dash
        from dentrebair.engine.sending import EngineSender
        db, tz = runtime().db, runtime().settings.sending_timezone
        view = view if view in dash.VIEWS else "day"
        win = dash.window(start=start, end=end, period=period, tz=tz)          # D-139: everything by default
        dry, since, until = EngineSender(runtime(), engine_cfg()).is_dry_run(), win["since"], win["until"]
        ppl = dash.people(db, dry=dry, since=since, until=until, include_earlier=True)   # D-139: every email the database holds
        boxes = dash.per_mailbox(db, ppl, dry=dry, since=since, until=until) if view == "mailbox" else []
        rows = [] if view == "mailbox" else dash.grouped(dash.per_day(db, dry=dry, tz=tz, since=since, until=until), view)
        return render(request, "dashboard.html", people=ppl, unsent=dash.unsent(db),
                      t=dash.totals(db, ppl, dry=dry, since=since, until=until), win=win, view=view, views=dash.VIEWS,
                      dry=dry, boxes=boxes, rows=rows, li_label=dash.DASH_LI)

    @app.post("/dashboard/send-emails", dependencies=[Depends(csrf)])
    async def dashboard_send_emails(request: Request, user: str = Depends(operator)):
        """D-117: Send on each ticked email, one after another, exactly as on its draft page; a summary comes back."""
        from dentrebair.engine.drafts import DraftError
        from dentrebair.engine.sending import SendError
        form = await request.form()
        ids = [uid(i) for i in form.getlist("drafts")][:100]
        if not ids:
            raise HTTPException(422, "tick at least one email to send")
        names = {str(r["id"]): (r["company"] or "").split("|")[0].strip() for r in runtime().db.all(
            "SELECT d.id, co.name AS company FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id "
            "WHERE d.id = ANY(%s::uuid[])", (ids,))}
        done = {"sent": 0, "dry_run": 0, "unconfirmed": 0, "queued": 0}
        refused: list[str] = []
        for did in ids:
            try:
                done[send_email(did, seen=str(form.get(f"seen_{did}") or ""), user=user)] += 1
            except (DraftError, SendError) as exc:
                refused.append(f"{names.get(did, 'a draft')}: {plain(str(exc)).removeprefix('not sent: ')}")
        words = {"sent": "sent", "dry_run": "recorded as a dry run (live sending is off)",
                 "unconfirmed": "being confirmed in the Sent folder", "queued": "waiting for LinkedIn"}
        parts = [f"{n} {words[k]}" for k, n in done.items() if n] + \
            ([f"{len(refused)} not sent: " + ". ".join(refused)] if refused else [])
        nxt = str(form.get("next") or "")
        resp = back(nxt if nxt and safe_next(nxt) == nxt else "/dashboard#not-emailed")
        resp.set_cookie("flash", quote((". ".join(parts) + ".")[:500]), max_age=60, httponly=True, samesite="strict",
                        secure=is_https(request))
        return resp

    @app.post("/followups/settings", dependencies=[Depends(csrf)])
    async def followups_save(request: Request, user: str = Depends(operator)):
        """D-112: the follow-up days and prompts (each follow-up its own; the shared rules added where ticked)."""
        from dentrebair.engine.followups import FollowupError
        f = await request.form()
        try:
            _save_followups(f, user)
        except FollowupError as exc:
            raise HTTPException(422, str(exc))
        show = str(f.get("show", ""))
        return back("/followups?saved=followups" + (f"&step={show}" if show.isdigit() else ""))

    def _save_followups(f, user: str) -> dict:
        from dentrebair.engine.followups import STEPS, save
        days = [int(d) if (d := str(f.get(f"day{i}", ""))).isdigit() else None for i in range(1, STEPS + 1)]
        return save(runtime().db, days, [str(f.get(f"prompt{i}", "")) for i in range(1, STEPS + 1)],
                    [f.get(f"shared{i}") == "on" for i in range(1, STEPS + 1)], str(f.get("shared", "")), actor=user)

    @app.post("/followups/send-selected", dependencies=[Depends(csrf)])
    async def followups_send_selected(request: Request, user: str = Depends(operator)):
        """D-141: follow-up N to the people ticked under it. The days and prompts on the page are saved first, so the AI
        writes from what is on screen; each goes as soon as it is written."""
        from dentrebair.engine import followups as fu
        from dentrebair.engine.sending import EngineSender
        from dentrebair.cli import wake_worker
        f = await request.form()
        step = int(s) if (s := str(f.get("step", ""))).isdigit() and 1 <= int(s) <= fu.STEPS else None
        if step is None:
            raise HTTPException(400, "pick a follow-up")
        picks = [uid(str(d)) for d in f.getlist(f"pick{step}")][:500]
        if not picks:
            return back(f"/followups?step={step}&done={quote(f'Tick the people to send follow-up {step} to first')}")
        try:
            conf = _save_followups(f, user)
        except fu.FollowupError as exc:
            return back(f"/followups?step={step}&done={quote(str(exc)[:300])}")
        st = conf["steps"][step - 1]
        if not st["prompt"] and not (st["shared"] and conf["shared"]):
            return back(f"/followups?step={step}&done={quote(f'Write the prompt for follow-up {step} first, then send')}")
        sender, n = EngineSender(runtime(), engine_cfg()), 0
        for did in picks:
            out = fu.send_now(runtime().db, sender, actor=user, draft_id=did, step=step)
            n += out["writing"] + out["sending"]
        wake_worker()
        skipped = len(picks) - n
        note = (f"Going: follow-up {step} to {n} {'person' if n == 1 else 'people'}. The AI writes each from its prompt and "
                "the app sends it in a minute or two. Each then shows under Sent follow-ups with the time it went"
                if n else f"Nothing new to send: follow-up {step} is already on its way or sent for the people ticked")
        if n and skipped:
            note += f". {skipped} ticked already had it on its way"
        return back(f"/followups?step={step}&done={quote(note)}")

    @app.get("/followups", response_class=HTMLResponse)
    def followups_page(request: Request, user: str = Depends(operator)):
        """D-112: the follow-ups the AI wrote, waiting for the operator's Send."""
        from dentrebair.engine.followups import (DAY_CHOICES, STEPS, body_hash, by_step, history, overview, ready, sent_counts,
                                                 settings as fs)
        from dentrebair.engine.sending import EngineSender
        db = runtime().db
        sender = EngineSender(runtime(), engine_cfg())
        dry = sender.is_dry_run()
        rows = [dict(r, seen=body_hash(r["body"] or ""), words=len((r["body"] or "").split())) for r in ready(db)]
        later, held = overview(db, sender)
        steps = by_step(db, sender, rows)
        # D-142: one follow-up shown at a time, picked from a dropdown; by default the first one somebody is due
        q = request.query_params.get("step", "")
        show = int(q) if q.isdigit() and 1 <= int(q) <= STEPS else next((k for k in steps if steps[k]), 1)
        return render(request, "followups.html", rows=rows, conf=fs(db), done=request.query_params.get("done"), later=later,
                      held=held, sent_log=history(db, dry), followup_days=DAY_CHOICES, steps=steps, show=show,
                      counts=sent_counts(db, dry),
                      saved=request.query_params.get("saved"),
                      all_now=len(later) + sum(1 for r in rows if r["status"] in ("ready", "writing", "failed") and not r["send_now"]),
                      due_now=sum(1 for r in rows if r["status"] == "ready" and r["due_at"] <= datetime.now(timezone.utc)))

    @app.post("/followups/{fid}/action", dependencies=[Depends(csrf)])
    def followup_action(fid: str, action: str = Form(...), body: str = Form(""), seen: str = Form(""), subject: str | None = Form(None),
                        user: str = Depends(operator)):
        from dentrebair.engine import followups as fu
        from dentrebair.engine.sending import EngineSender
        db = runtime().db
        try:
            if action == "send":
                said = fu.send(db, EngineSender(runtime(), engine_cfg()), fid, body=body, seen=seen, actor=user, subject=subject)
                if said.startswith("not sent"):
                    raise fu.FollowupError(said)
                return back(f"/followups?done={quote(said)}")
            if action == "skip":
                fu.skip(db, fid, actor=user)
                return back("/followups?done=skipped")
            if action == "regenerate":
                row = db.one("SELECT f.*, d.campaign_id, d.company_id FROM engine_followups f JOIN engine_drafts d ON d.id=f.draft_id "
                             "WHERE f.id=%s", (fid,))
                if row is None or row["status"] == "sent":
                    raise fu.FollowupError("that follow-up was already sent or no longer exists")
                fu.queue_text(db, {"id": row["draft_id"], "campaign_id": row["campaign_id"], "company_id": row["company_id"]},
                              row["step"], row["due_at"], again=True, actor=user)
                return back("/followups?done=rewriting")
        except fu.FollowupError as exc:
            raise HTTPException(409, str(exc))
        raise HTTPException(400, "unknown action")

    @app.post("/followups/send-now", dependencies=[Depends(csrf)])
    def followups_send_now(draft: str = Form(""), step: str = Form(""), user: str = Depends(operator)):
        """D-124: Send now for one person (`draft`), one follow-up number (`step`, D-128) or Send all now: written at once
        from the prompts, sent once written."""
        from dentrebair.engine import followups as fu
        from dentrebair.engine.sending import EngineSender
        from dentrebair.cli import wake_worker
        k = int(step) if step.isdigit() and 1 <= int(step) <= fu.STEPS else None
        out = fu.send_now(runtime().db, EngineSender(runtime(), engine_cfg()), actor=user, draft_id=uid(draft) if draft else None,
                          step=k)
        n = out["writing"] + out["sending"]
        wake_worker()
        # D-140: say which follow-up, to whom, and where to see that it went
        what = f"follow-up {k}" if k else "the next follow-up"
        if draft:
            who = runtime().db.one("SELECT ct.full_name, d.recipient FROM engine_drafts d LEFT JOIN engine_contacts ct "
                                   "ON ct.id=d.contact_id WHERE d.id=%s", (uid(draft),))
            whom = (who or {}).get("full_name") or (who or {}).get("recipient") or "this person"
            note = (f"Going: {what} to {whom}. The AI writes it and the app sends it in a minute or two. It then shows "
                    "under Sent follow-ups with the time it went" if n else
                    f"Nothing new to send to {whom}: their next follow-up is already on its way, or none is due")
        else:
            note = (f"Going: {what} to {n} {'person' if n == 1 else 'people'}. The AI writes each and the app sends it in a "
                    "minute or two. Each then shows under Sent follow-ups with the time it went" if n else
                    f"Nothing new to send: {what} is already on its way or sent for everyone due it")
        return back(f"/followups?done={quote(note)}")

    @app.post("/followups/send-all", dependencies=[Depends(csrf)])
    async def followups_send_all(request: Request, user: str = Depends(operator)):
        """Send every follow-up shown as due, each exactly as it was on the page (its seen hash)."""
        from dentrebair.engine import followups as fu
        from dentrebair.engine.sending import EngineSender
        db, f = runtime().db, await request.form()
        sender, sent, held = EngineSender(runtime(), engine_cfg()), 0, []
        for fid in f.getlist("fid"):
            row = db.one("SELECT body FROM engine_followups WHERE id=%s", (str(fid),))
            try:
                said = fu.send(db, sender, str(fid), body=(row or {}).get("body") or "", seen=str(f.get(f"seen_{fid}", "")), actor=user)
                if said.startswith("not sent"):
                    held.append(said)
                    if "limit" in said:
                        break
                else:
                    sent += 1
            except fu.FollowupError as exc:
                held.append(str(exc))
        note = f"{sent} sent" + (f", {len(held)} held: {held[0]}" if held else "")
        return back(f"/followups?done={quote(note)}")
