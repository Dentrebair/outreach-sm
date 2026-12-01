"""Operator interface (server-rendered). Long-running work happens in `dentrebair worker`, never in a request.

Security: no login; the UI is for the local machine only. `dentrebair serve` binds to loopback, requests whose Host
is not localhost are refused (blocks DNS rebinding), and every POST needs a CSRF double-submit token (blocks other
websites from triggering actions). Every action is audited under OPERATOR_USERNAME.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dentrebair.agents.learning.attribution import CATEGORY_CHAINS, FAILURE_POINTS
from dentrebair.agents.learning.loop import (ProtectedChangeError, decide_proposal, deploy_proposal, evaluate_proposal, failure_summary,
                                             record_feedback)
from dentrebair.config import ROOT, OutreachMode, automation_threshold
from dentrebair.execution import mailboxes as mbx
from dentrebair.execution import messages as msg
from dentrebair.execution.service import ExecutionService
from dentrebair.orchestrator import operator as ops
from dentrebair.orchestrator.runtime import Runtime, build_runtime
from dentrebair.execution.render import render as render_email
from dentrebair.api.background import CampaignRunner
from dentrebair.persistence.excel import workbook_bytes
from dentrebair.persistence.importer import import_file, template_bytes
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.telemetry.metrics import compute

FRONTEND = ROOT / "frontend"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
FEEDBACK_CATEGORIES = sorted(set(CATEGORY_CHAINS) | {"QUALIFIED_CONVERSATION", "MEETING", "VALIDATED_OPPORTUNITY", "OTHER"})


def create_app(rt: Runtime | None = None) -> FastAPI:
    app = FastAPI(title="Dentrebair operator", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.rt = rt
    templates = Jinja2Templates(directory=str(FRONTEND / "templates"))
    app.mount("/static", StaticFiles(directory=str(FRONTEND / "static")), name="static")

    def runtime() -> Runtime:
        if app.state.rt is None:
            app.state.rt = build_runtime()
        return app.state.rt

    runner = CampaignRunner(runtime)
    app.state.runner = runner

    async def read_upload(file: UploadFile) -> bytes:
        data = await file.read()
        if len(data) > 10_000_000:
            raise HTTPException(413, "file too large (max 10 MB)")
        if not (file.filename or "").lower().endswith((".xlsx", ".csv")):
            raise HTTPException(400, "upload an .xlsx or .csv file")
        return data

    def start_campaign(cid: str, user: str) -> None:
        r = runtime()
        if r.repo.get_campaign(cid)["status"] != "RUNNING":
            r.repo.set_campaign_status(cid, "RUNNING", user)
        runner.start(cid)

    def operator(request: Request) -> str:
        """No login. Only local requests are served; the name is used for the audit trail."""
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in LOCAL_HOSTS:
            raise HTTPException(403, "the operator UI only answers on localhost")
        return runtime().settings.operator_username

    async def csrf(request: Request) -> None:
        form = await request.form()
        token = request.cookies.get("csrf")
        if not token or not secrets.compare_digest(token, str(form.get("csrf", ""))):
            raise HTTPException(403, "CSRF token missing or invalid; reload the page")

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        token = request.cookies.get("csrf") or secrets.token_urlsafe(24)
        r = runtime()
        ctx.update(request=request, csrf=token, phoenix=r.settings.phoenix_ui_url, now=datetime.now(timezone.utc),
                   emergency=r.repo.emergency_stopped(), live=r.settings.live_sending_enabled, env_mode=r.settings.outreach_mode.value)
        resp = templates.TemplateResponse(request, name, ctx)
        resp.set_cookie("csrf", token, httponly=True, samesite="strict")
        return resp

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    # ------------------------------------------------------------------ dashboard & campaigns
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, user: str = Depends(operator)):
        r = runtime()
        campaigns = r.db.all("SELECT c.*, (SELECT COUNT(*) FROM prospects p WHERE p.campaign_id=c.id) AS prospects, "
                             "(SELECT COUNT(*) FROM prospects p WHERE p.campaign_id=c.id AND p.state='AWAITING_APPROVAL') AS awaiting "
                             "FROM campaigns c WHERE c.name NOT LIKE 'bench:%%' ORDER BY created_at DESC")
        pending = r.db.one("SELECT COUNT(*) AS n FROM messages WHERE status IN ('APPROVAL_REQUIRED','NEEDS_OPERATOR')")["n"]
        att = r.repo.get_control("controls_attestation")
        auto = r.repo.get_control("auto_send_activation")
        return render(request, "home.html", campaigns=campaigns, pending=pending, attestation=att, auto=auto)

    @app.get("/campaigns/new", response_class=HTMLResponse)
    def new_campaign(request: Request, user: str = Depends(operator)):
        return render(request, "campaign_new.html", modes=[m.value for m in OutreachMode])

    @app.post("/campaigns", dependencies=[Depends(csrf)])
    async def create_campaign(request: Request, name: str = Form(...), industry: str = Form(...), business_category: str = Form(""),
                        geography: str = Form(""), company_size: str = Form(""), business_maturity: str = Form(""),
                        target_opportunity: str = Form(""), seasonal_event: str = Form(""), prospect_count: int = Form(20),
                        evidence_recency_days: int = Form(365), max_research_cost_per_prospect: float = Form(1.5),
                        max_campaign_cost: float = Form(40), sending_mode: str = Form("APPROVAL_REQUIRED"), daily_send_limit: int = Form(60),
                        file: UploadFile | None = File(None), start_now: bool = Form(False), user: str = Depends(operator)):
        data = await read_upload(file) if file is not None and file.filename else None
        params = CampaignParams(industry=industry, business_category=business_category, geography=geography, company_size=company_size,
                                business_maturity=business_maturity, target_opportunity=target_opportunity, seasonal_event=seasonal_event,
                                prospect_count=prospect_count, evidence_recency_days=evidence_recency_days,
                                max_research_cost_per_prospect=max_research_cost_per_prospect, max_campaign_cost=max_campaign_cost,
                                sending_mode=sending_mode, daily_send_limit=daily_send_limit,
                                discover_new_companies=data is None)
        r = runtime()
        cid = r.repo.create_campaign(name, params.model_dump(mode="json"), params.sending_mode.value, params.daily_send_limit)
        r.repo.audit(user, "campaign:create", "campaign", cid)
        if data is not None:
            try:
                import_file(r, cid, data, file.filename, actor=user)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        if start_now:
            start_campaign(cid, user)
        return back(f"/campaigns/{cid}")

    @app.get("/campaigns/{cid}", response_class=HTMLResponse)
    def campaign(request: Request, cid: str, state: str | None = None, user: str = Depends(operator)):
        r = runtime()
        c = r.repo.get_campaign(cid) or _404()
        counts = r.db.all("SELECT state, COUNT(*) AS n FROM prospects WHERE campaign_id=%s GROUP BY state ORDER BY state", (cid,))
        prospects = r.repo.list_prospects(cid, [state] if state else None)
        spend = r.db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE campaign_id=%s AND kind='cost_usd'", (cid,))["s"]
        current = r.db.one("SELECT c.name, p.state FROM prospects p JOIN companies c ON c.id=p.company_id WHERE p.campaign_id=%s "
                           "AND p.state IN ('INVESTIGATING','QUALIFYING','CONTACT_RESEARCH','DRAFTING') ORDER BY p.updated_at DESC LIMIT 1", (cid,))
        last_import = r.db.one("SELECT details, at FROM audit_log WHERE action='file:import' AND target_id=%s ORDER BY at DESC LIMIT 1", (cid,))
        waiting = r.db.one("SELECT COUNT(*) AS n FROM prospects WHERE campaign_id=%s AND state IN ('NEW','VERIFIED','INVESTIGATED','QUALIFIED','CONTACTS_READY')",
                           (cid,))["n"]
        return render(request, "campaign.html", c=c, counts=counts, prospects=prospects, spend=float(spend), filter_state=state,
                      run=runner.status(cid), running=runner.is_running(cid), current=current, last_import=last_import, waiting=waiting,
                      has_llm=r.llm is not None)

    @app.post("/campaigns/{cid}/status", dependencies=[Depends(csrf)])
    def campaign_status(cid: str, status: str = Form(...), user: str = Depends(operator)):
        if status not in ("RUNNING", "PAUSED", "STOPPED", "COMPLETED"):
            raise HTTPException(400, "bad status")
        if status == "RUNNING":
            start_campaign(cid, user)          # also starts researching, one company at a time
        else:
            runtime().repo.set_campaign_status(cid, status, user)
        return back(f"/campaigns/{cid}")

    @app.post("/campaigns/{cid}/import", dependencies=[Depends(csrf)])
    async def campaign_import(cid: str, file: UploadFile = File(...), start_now: bool = Form(False), user: str = Depends(operator)):
        data = await read_upload(file)
        try:
            import_file(runtime(), cid, data, file.filename, actor=user)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if start_now or runtime().repo.get_campaign(cid)["status"] == "RUNNING":
            start_campaign(cid, user)
        return back(f"/campaigns/{cid}")

    @app.get("/import-template.xlsx")
    def import_template(user: str = Depends(operator)):
        return Response(template_bytes(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="dentrebair-import-template.xlsx"'})

    @app.get("/campaigns/{cid}/export")
    def campaign_export(cid: str, user: str = Depends(operator)):
        r = runtime()
        c = r.repo.get_campaign(cid) or _404()
        return Response(workbook_bytes(r, cid), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="campaign-{str(c["id"])[:8]}.xlsx"'})

    # ------------------------------------------------------------------ prospects & opportunities
    @app.get("/prospects/{pid}", response_class=HTMLResponse)
    def prospect(request: Request, pid: str, user: str = Depends(operator)):
        r = runtime()
        p = r.repo.get_prospect(pid) or _404()
        inv = r.repo.latest_artifact(pid, "investigation")
        opps = []
        for o in r.repo.opportunities_for(pid):
            opps.append({"o": o, "process": r.repo.get_artifact(str(o["process_artifact_id"]))["payload"] if o["process_artifact_id"] else {},
                         "solution": r.repo.get_artifact(str(o["solution_artifact_id"]))["payload"] if o["solution_artifact_id"] else {},
                         "qual": r.repo.get_artifact(str(o["qualification_artifact_id"]))["payload"] if o["qualification_artifact_id"] else {}})
        return render(request, "prospect.html", p=p, evidence=r.repo.list_evidence(pid), inv=inv["payload"] if inv else None, opps=opps,
                      contacts=r.repo.contacts_for_company(str(p["company_id"])),
                      messages=r.db.all("SELECT m.* FROM messages m JOIN opportunities o ON o.id=m.opportunity_id WHERE o.prospect_id=%s "
                                        "ORDER BY m.created_at", (pid,)),
                      events=r.db.all("SELECT * FROM workflow_events WHERE prospect_id=%s ORDER BY at", (pid,)),
                      runs=r.db.all("SELECT * FROM workflow_runs WHERE prospect_id=%s ORDER BY started_at", (pid,)),
                      threshold=automation_threshold(r.settings, r.policy), categories=FEEDBACK_CATEGORIES,
                      points=[k for k, _, _ in FAILURE_POINTS])

    @app.post("/prospects/{pid}/action", dependencies=[Depends(csrf)])
    def prospect_action(pid: str, action: str = Form(...), note: str = Form(""), category: str = Form("OTHER"), user: str = Depends(operator)):
        r = runtime()
        try:
            if action == "research":
                ops.request_more_research(r, pid, user, note or "operator request")
            elif action == "reject":
                ops.reject_prospect(r, pid, user, note or "operator rejected", category)
            elif action == "resume":
                ops.resume_prospect(r, pid, user)
            elif action == "retry_contacts":
                ops.retry_contacts(r, pid, user)
            elif action == "close":
                ops.close_prospect(r, pid, user, note or "closed")
            else:
                raise HTTPException(400, "unknown action")
        except Exception as exc:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(409, str(exc))
        return back(f"/prospects/{pid}")

    @app.post("/feedback", dependencies=[Depends(csrf)])
    async def feedback(request: Request, user: str = Depends(operator)):
        form = await request.form()
        record_feedback(runtime(), target_type=str(form["target_type"]), target_id=str(form["target_id"]), category=str(form["category"]),
                        comment=str(form.get("comment", "")), actor=user, marked_points=form.getlist("points"))
        return back(str(form.get("next", "/")))

    # ------------------------------------------------------------------ contacts & outreach
    @app.get("/contacts", response_class=HTMLResponse)
    def contacts(request: Request, user: str = Depends(operator)):
        rows = runtime().db.all(
            "SELECT c.*, co.name AS company, ce.email, ce.verification_status, ce.verified_at, ce.provider, ce.is_mock FROM contacts c "
            "JOIN companies co ON co.id=c.company_id LEFT JOIN LATERAL (SELECT * FROM contact_emails e WHERE e.contact_id=c.id "
            "ORDER BY e.created_at DESC LIMIT 1) ce ON true ORDER BY c.created_at DESC LIMIT 500")
        r = runtime()
        waiting = r.db.one("SELECT COUNT(*) AS n FROM prospects WHERE state='AWAITING_ENRICHMENT'")["n"]
        return render(request, "contacts.html", rows=rows, reachhunt=r.enrichment.asynchronous, waiting=waiting)

    @app.get("/outreach", response_class=HTMLResponse)
    def outreach(request: Request, status: str | None = None, user: str = Depends(operator)):
        sql = ("SELECT m.*, co.name AS company, ct.full_name, mb.address AS sender FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
               "JOIN companies co ON co.id=ct.company_id JOIN mailboxes mb ON mb.id=m.mailbox_id")
        rows = runtime().db.all(sql + (" WHERE m.status=%s" if status else "") + " ORDER BY m.updated_at DESC LIMIT 300",
                                [status] if status else [])
        return render(request, "outreach.html", rows=rows, filter_status=status)

    @app.get("/messages/{mid}", response_class=HTMLResponse)
    def message(request: Request, mid: str, user: str = Depends(operator)):
        r = runtime()
        m = r.db.one("SELECT m.*, mb.address AS sender, ct.full_name, ct.role, ct.country, co.name AS company, o.prospect_id "
                     "FROM messages m JOIN mailboxes mb ON mb.id=m.mailbox_id JOIN contacts ct ON ct.id=m.contact_id "
                     "JOIN companies co ON co.id=ct.company_id JOIN opportunities o ON o.id=m.opportunity_id WHERE m.id=%s", (mid,)) or _404()
        ex = ExecutionService(r)
        checks = ex.checks(mid)
        asset = msg.active_asset(r.db, mid)
        html_doc, _ = render_email(m["body"], m["signature"], m["footer"], image_cid=asset["cid"] if asset else None,
                                   image_alt=asset["alt_text"] if asset else "")
        preview = re.sub(r"^.*?<body[^>]*>|</body></html>$", "", html_doc, flags=re.S)
        if asset:
            preview = preview.replace(f'src="cid:{asset["cid"]}"', f'src="/messages/{mid}/image?asset={asset["id"]}"')
        attempts = r.db.all("SELECT id, status, passed, evaluation, model, cost_usd, length(bytes) AS size, created_at FROM message_assets "
                            "WHERE message_id=%s ORDER BY created_at", (mid,))
        return render(request, "message.html", m=m, checks=checks, approval=msg.active_approval(r.db, mid), preview=preview,
                      attempts=attempts, infographic_enabled=bool((r.policy.get("outreach.infographic") or {}).get("enabled")),
                      versions=r.db.all("SELECT * FROM message_versions WHERE message_id=%s ORDER BY version", (mid,)),
                      outbox=r.db.all("SELECT * FROM outbox WHERE message_id=%s ORDER BY created_at", (mid,)),
                      dry=ex.is_dry_run(ex._campaign_for_message(mid)), categories=FEEDBACK_CATEGORIES)

    @app.get("/messages/{mid}/image")
    def message_image(mid: str, asset: str, user: str = Depends(operator)):
        row = runtime().db.one("SELECT bytes, media_type FROM message_assets WHERE id=%s AND message_id=%s", (asset, mid)) or _404()
        return Response(bytes(row["bytes"]), media_type=row["media_type"], headers={"Cache-Control": "private, max-age=300"})

    @app.post("/messages/{mid}/action", dependencies=[Depends(csrf)])
    def message_action(mid: str, action: str = Form(...), subject: str = Form(""), body: str = Form(""), note: str = Form(""),
                       jurisdiction_ack: bool = Form(False), user: str = Depends(operator)):
        r = runtime()
        m = r.db.one("SELECT m.*, o.prospect_id FROM messages m JOIN opportunities o ON o.id=m.opportunity_id WHERE m.id=%s", (mid,)) or _404()
        try:
            if action == "edit":
                msg.edit_message(r.db, mid, subject=subject.strip(), body=body.strip(), actor=user)
                # The edited version stays DRAFT (not approvable) until it passes the independent evaluation.
                if r.llm is not None:
                    from dentrebair.agents.outreach.stage import reevaluate_message
                    try:
                        if reevaluate_message(r, mid).passed:
                            ops.message_ready_for_approval(r, str(m["prospect_id"]), user)
                    except Exception as exc:
                        r.repo.audit(user, "message:reevaluate_failed", "message", mid, {"error": str(exc)[:500]})
            elif action == "approve":
                msg.approve(r.db, mid, user, jurisdiction_ack=jurisdiction_ack)
            elif action == "reject":
                msg.reject(r.db, mid, user, note or "rejected by operator")
            elif action == "research":
                ops.request_more_research(r, str(m["prospect_id"]), user, note or "more research requested from message review")
            elif action in ("regenerate_image", "remove_image"):
                from dentrebair.agents.outreach.stage import OutreachContext, reevaluate_message
                if action == "regenerate_image":
                    from dentrebair.agents.investigation.stage import prospect_budget
                    from dentrebair.agents.outreach.infographic import build_infographic
                    opp = r.repo.get_opportunity(str(m["opportunity_id"]))
                    prospect = r.repo.get_prospect(str(opp["prospect_id"]))
                    params = CampaignParams(**r.repo.get_campaign(str(prospect["campaign_id"]))["params"])
                    asset_id, ok, _ = build_infographic(r, OutreachContext(r, prospect, opp), mid, prospect_budget(r, prospect, params))
                    if asset_id and ok:
                        msg.set_image(r.db, mid, asset_id, user)
                else:
                    msg.set_image(r.db, mid, None, user)
                if reevaluate_message(r, mid).passed and r.db.one("SELECT evaluation_passed FROM messages WHERE id=%s", (mid,))["evaluation_passed"]:
                    ops.message_ready_for_approval(r, str(m["prospect_id"]), user)
            elif action == "send":
                rep = ExecutionService(r).send(mid, user)
                r.repo.audit(user, "ui:send", "message", mid, {"status": rep.status, "detail": rep.detail[:300]})
            else:
                raise HTTPException(400, "unknown action")
        except msg.MessageStateError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/messages/{mid}")

    # ------------------------------------------------------------------ mailboxes & controls
    @app.get("/mailboxes", response_class=HTMLResponse)
    def mailboxes(request: Request, user: str = Depends(operator)):
        r = runtime()
        mbx.sync_mailboxes(r)
        day = mbx.sending_day(r.settings.sending_timezone)
        live, dry = mbx.counts_today(r.db, day, False), mbx.counts_today(r.db, day, True)
        rows = [dict(m, live_today=live.get(str(m["id"]), 0), dry_today=dry.get(str(m["id"]), 0)) for m in mbx.list_mailboxes(r.db)]
        return render(request, "mailboxes.html", rows=rows, day=day, global_limit=r.settings.daily_global_email_limit,
                      global_live=sum(live.values()), attestation=r.repo.get_control("controls_attestation"),
                      auto=r.repo.get_control("auto_send_activation"),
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
    def controls(action: str = Form(...), next: str = Form("/mailboxes"), user: str = Depends(operator)):
        r = runtime()
        if action == "emergency_stop":
            r.repo.set_control("emergency_stop", {"active": True}, user)
        elif action == "clear_emergency_stop":
            r.repo.set_control("emergency_stop", {"active": False}, user)
        elif action == "activate_auto_send":
            r.repo.set_control("auto_send_activation", {"active": True}, user)
        elif action == "deactivate_auto_send":
            r.repo.set_control("auto_send_activation", {"active": False}, user)
        elif action == "reachhunt_sync":
            if r.enrichment.asynchronous:
                from dentrebair.execution.reachhunt_sync import sync_all
                r.repo.audit(user, "ui:reachhunt_sync", "reachhunt", None, sync_all(r, user))
                # prospects whose emails just arrived continue to drafting
                for c in r.db.all("SELECT DISTINCT campaign_id FROM prospects p JOIN campaigns c ON c.id=p.campaign_id "
                                  "WHERE p.state='CONTACTS_READY' AND c.status='RUNNING'"):
                    runner.start(str(c["campaign_id"]))
        elif action == "health_check":
            from dentrebair.execution.monitor import MailboxMonitor
            MailboxMonitor(r).check_health()
        else:
            raise HTTPException(400, "unknown action")
        return back(next if next.startswith("/") else "/")

    # ------------------------------------------------------------------ learning
    @app.get("/learning", response_class=HTMLResponse)
    def learning(request: Request, campaign: str | None = None, user: str = Depends(operator)):
        r = runtime()
        return render(request, "learning.html", metrics=compute(r.db, campaign), summary=failure_summary(r),
                      proposals=r.db.all("SELECT * FROM improvement_proposals ORDER BY created_at DESC LIMIT 100"),
                      evals=r.db.all("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 30"),
                      feedback=r.repo.list_feedback(100),
                      prompts=r.db.all("SELECT worker, version, status, created_by, created_at FROM prompt_versions ORDER BY worker, created_at"),
                      knowledge=r.db.all("SELECT * FROM knowledge_items ORDER BY created_at DESC LIMIT 100"))

    @app.post("/proposals/{pid}/action", dependencies=[Depends(csrf)])
    def proposal_action(pid: str, action: str = Form(...), user: str = Depends(operator)):
        r = runtime()
        try:
            if action == "evaluate":
                evaluate_proposal(r, pid, actor=user)
            elif action in ("approve", "reject"):
                decide_proposal(r, pid, action == "approve", user)
            elif action == "deploy":
                deploy_proposal(r, pid, user)
            else:
                raise HTTPException(400, "unknown action")
        except (ProtectedChangeError, RuntimeError) as exc:
            raise HTTPException(409, str(exc))
        return back("/learning")

    @app.post("/knowledge", dependencies=[Depends(csrf)])
    def add_knowledge(kind: str = Form(...), industry: str = Form(""), title: str = Form(...), summary: str = Form(...),
                      user: str = Depends(operator)):
        runtime().repo.add_knowledge(kind=kind, industry=industry or None, title=title, body={"summary": summary}, validated=True,
                                     validated_by=user)
        return back("/learning")

    return app


def _404():
    raise HTTPException(404, "not found")
