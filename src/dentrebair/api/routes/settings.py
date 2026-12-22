"""Usage, mailboxes and the sending controls."""
from __future__ import annotations


from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from dentrebair.execution import mailboxes as mbx
from dentrebair.engine.followups import DAY_CHOICES as FOLLOWUP_DAYS, settings as followup_settings
from dentrebair.telemetry import usage_report
from dentrebair.api.web import Web


def register(app: FastAPI, w: Web) -> None:
    # the shared helpers (api/web.py) under their usual names, so route bodies read as before the split
    (runtime, safe_next, operator, csrf, render, back, engine_cfg) = (
        w.runtime, w.safe_next, w.operator, w.csrf, w.render, w.back, w.engine_cfg)

    @app.get("/usage", response_class=HTMLResponse)
    def usage(request: Request, user: str = Depends(operator)):
        r = runtime()
        if r.usage is not None:
            r.usage.check_all()                  # raise any alert a live balance has crossed since the worker last looked
        emails = usage_report.per_email(r)
        return render(request, "usage.html", services=usage_report.service_summary(r), emails=emails,
                      misses=usage_report.per_company_without_email(r), mailboxes=usage_report.per_mailbox(r),
                      daily=usage_report.daily_spend(r), alerts=usage_report.recent_alerts(r),
                      step=r.policy.get("monitoring.alert_step_percent", 10),
                      totals={"emails": len(emails), "usd": sum(float(e["total_usd"]) for e in emails),
                              "sent": sum(1 for e in emails if e["sends"] and not e["dry"])})

    @app.post("/usage/alerts/ack", dependencies=[Depends(csrf)])
    def usage_ack(request: Request, user: str = Depends(operator)):
        runtime().db.run("UPDATE usage_alerts SET acknowledged_at=now(), acknowledged_by=%s WHERE acknowledged_at IS NULL", (user,))
        return back("/usage")

    @app.post("/usage/reset", dependencies=[Depends(csrf)])
    def usage_reset(request: Request, service: str = Form(...), user: str = Depends(operator)):
        r = runtime()
        if r.usage is None or service not in {k for k, _, _ in usage_report.SERVICES}:
            raise HTTPException(400, "unknown service")
        r.usage.reset(service, user)
        return back("/usage")

    @app.get("/mailboxes", response_class=HTMLResponse)
    def mailboxes(request: Request, user: str = Depends(operator)):
        from dentrebair.engine.followups import due_counts
        from dentrebair.engine.linkedin_send import EMAIL_WAIT_CHOICES, email_wait
        from dentrebair.engine.sending import EngineSender
        r = runtime()
        mbx.sync_mailboxes(r)
        day = mbx.sending_day(r.settings.sending_timezone)
        live, dry = mbx.counts_today(r.db, day, False), mbx.counts_today(r.db, day, True)
        rows = [dict(m, live_today=live.get(str(m["id"]), 0), dry_today=dry.get(str(m["id"]), 0)) for m in mbx.list_mailboxes(r.db)]
        return render(request, "mailboxes.html", rows=rows, day=day, global_limit=r.settings.daily_global_email_limit,
                      global_live=sum(live.values()),
                      email_wait=email_wait(r.db, engine_cfg()), email_wait_choices=EMAIL_WAIT_CHOICES,
                      followups=followup_settings(r.db), followup_days=FOLLOWUP_DAYS, saved=request.query_params.get("saved"),
                      fu_due=due_counts(r.db, EngineSender(r, engine_cfg())),
                      suppressions=r.db.all("SELECT * FROM suppressions ORDER BY created_at DESC LIMIT 100"))

    @app.post("/mailboxes/{mid}/action", dependencies=[Depends(csrf)])
    def mailbox_action(mid: str, action: str = Form(...), limit: int = Form(20), user: str = Depends(operator)):
        db = runtime().db
        if action == "authorise":
            mbx.authorise_mailbox(db, mid, user, True)
        elif action == "deauthorise":
            mbx.authorise_mailbox(db, mid, user, False)
        elif action == "pause":
            mbx.set_mailbox_status(db, mid, "PAUSED", "paused by operator", user)
        elif action == "activate":
            mbx.set_mailbox_status(db, mid, "ACTIVE", "activated by operator", user)
        elif action == "limit":
            mbx.set_daily_limit(db, mid, limit, user)
        else:
            raise HTTPException(400, "unknown action")
        return back("/mailboxes")

    @app.post("/controls", dependencies=[Depends(csrf)])
    def controls(action: str = Form(...), next: str = Form("/mailboxes"), hours: str = Form(""), user: str = Depends(operator)):
        r = runtime()
        if action == "emergency_stop":
            r.repo.set_control("emergency_stop", {"active": True}, user)
        elif action == "clear_emergency_stop":
            r.repo.set_control("emergency_stop", {"active": False}, user)
        elif action == "email_wait":                   # D-105: how long the email waits on LinkedIn
            from dentrebair.engine.linkedin_send import EMAIL_WAIT_CHOICES, EMAIL_WAIT_KEY
            if not hours.isdigit() or int(hours) not in EMAIL_WAIT_CHOICES:
                raise HTTPException(422, "pick Send now, 1 hour, 4 hours or 24 hours")
            r.repo.set_control(EMAIL_WAIT_KEY, {"hours": int(hours)}, user)
        elif action == "health_check":
            from dentrebair.execution.monitor import MailboxMonitor
            MailboxMonitor(r).check_health()
        else:
            raise HTTPException(400, "unknown action")
        return back(safe_next(next))
