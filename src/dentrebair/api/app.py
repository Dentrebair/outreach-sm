"""Operator interface (server-rendered). Long-running work happens in `dentrebair worker`, never in a request.

Security: without OPERATOR_PASSWORD_HASH the UI is for the local machine only: `dentrebair serve` binds to loopback
and requests whose Host is not localhost are refused (blocks DNS rebinding). With it (D-065, Railway) every page
needs a password login (api/auth.py) and the public hostname is also accepted. Every POST needs a CSRF
double-submit token (blocks other websites from triggering actions). Every action is audited under OPERATOR_USERNAME.
"""
from __future__ import annotations

import os
import re
import secrets
import socket
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote, unquote

import psycopg
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from dentrebair.agents.learning.attribution import CATEGORY_CHAINS, FAILURE_POINTS
from dentrebair.agents.learning.loop import (ProtectedChangeError, decide_proposal, deploy_proposal, evaluate_proposal, failure_summary,
                                             record_feedback)
from dentrebair.config import ROOT, OutreachMode, automation_threshold
from dentrebair.execution import mailboxes as mbx
from dentrebair.execution.brand import signature_logo
from dentrebair.execution import messages as msg
from dentrebair.execution.service import ExecutionService
from dentrebair.orchestrator import master_config
from dentrebair.orchestrator import operator as ops
from dentrebair.orchestrator.runtime import Runtime, build_runtime
from dentrebair.execution.render import render as render_email
from dentrebair.agents import playbook_preview
from dentrebair.agents.llm import WorkerFailed
from dentrebair.agents import playbooks as pbk
from dentrebair.api import auth as login
from dentrebair.api.background import CampaignRunner, start_preview
from dentrebair.engine import board, uploads
from dentrebair.engine.plain_errors import plain
from dentrebair.engine.followups import DAY_CHOICES as FOLLOWUP_DAYS, settings as followup_settings
from dentrebair.engine.uploads import batches, is_upload_campaign
from dentrebair.policies.outreach_rules import build_footer
from dentrebair.persistence.excel import workbook_bytes
from dentrebair.persistence.importer import import_file, template_bytes
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.telemetry import usage_report
from dentrebair.telemetry.metrics import compute
from dentrebair.telemetry.usage import open_alerts

FRONTEND = ROOT / "frontend"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
FEEDBACK_CATEGORIES = sorted(set(CATEGORY_CHAINS) | {"QUALIFIED_CONVERSATION", "MEETING", "VALIDATED_OPPORTUNITY", "OTHER"})
HOST_REFUSED = "the operator UI only answers on localhost"
PER_PAGE = 20                                   # D-096: companies per page on the list page
ERROR_TITLES = {400: "Check the form", 403: "Not allowed", 404: "Page not found", 409: "Not done", 413: "File too large",
                422: "Check the form"}
REVIEW_NOTICES = {     # D-066: what a Send that did not send right away did, shown on the review page it returns to
    "email_queued": "Approved. The email goes on its own if LinkedIn gets no answer in time, and not at all if they reply there."}
_phoenix_seen: dict[str, tuple[float, bool]] = {}


def phoenix_up(url: str, ttl: float = 30.0) -> bool:
    """Whether the Phoenix trace UI answers, cached for `ttl` seconds, so the sidebar never links to a dead page."""
    seen = _phoenix_seen.get(url)
    if seen and time.monotonic() - seen[0] < ttl:
        return seen[1]
    m = re.match(r"https?://([^/:]+)(?::(\d+))?", url or "")
    ok = False
    if m:
        try:
            with socket.create_connection((m.group(1), int(m.group(2) or 80)), timeout=0.3):
                ok = True
        except OSError:
            ok = False
    _phoenix_seen[url] = (time.monotonic(), ok)
    return ok


def create_app(rt: Runtime | None = None) -> FastAPI:
    app = FastAPI(title="Dentrebair operator", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.rt = rt
    app.state.engine = None          # the engine runtime (model gateway and task handlers), built on first use
    app.state.outreach_deps = None   # () -> (ReachHunt provider, EngineSender) for the LinkedIn send button
    templates = Jinja2Templates(directory=str(FRONTEND / "templates"))
    from dentrebair.api.readable import readable
    templates.env.filters["readable"] = readable   # operator text laid out as headings, points and short paragraphs
    from dentrebair.api import presentable
    for _name in ("when", "day", "pb_title", "pb_objective", "scenarios", "words", "qty"):
        templates.env.filters[_name] = getattr(presentable, _name)
    _css = FRONTEND / "static" / "app.css"
    templates.env.globals["asset_v"] = lambda: str(int(_css.stat().st_mtime))   # a changed stylesheet is always reloaded
    templates.env.filters["list_label"] = presentable.list_label   # D-077: a list's short name for its tab
    templates.env.globals["app_version"] = (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "")[:7]   # which commit is deployed
    templates.env.filters["first_upper"] = presentable.prose   # system text: a capital first, no semicolons (D-093)
    templates.env.filters["prose"] = presentable.prose
    templates.env.filters["plain"] = lambda v: re.sub(          # cash_cost_removed_per_month_usd -> cash cost removed per month (USD)
        r"\b[a-z]+(?:_[a-z0-9]+)+\b", lambda m: m.group(0).removesuffix("_usd").replace("_", " ") +
        (" (USD)" if m.group(0).endswith("_usd") else ""), str(v or ""))
    templates.env.globals["lookup_state"] = {"queued": "waiting to search", "adding": "matched on LinkedIn, being added",
                                             "finding": "searching for the email", "found": "found an address",
                                             "not_found": "no address found", "failed": "gave up"}
    templates.env.globals["linkedin_state"] = {        # D-063: the buyer's channel
        "queued": "checking LinkedIn (waiting to search)", "adding": "active on LinkedIn, being added to ReachHunt",
        "email_only": "email", "failed": "email", "planned": "LinkedIn first, then email if no answer in time",
        "inviting": "LinkedIn: waiting for ReachHunt to send the connection request", "invited": "LinkedIn: connection request sent",
        "accepted": "LinkedIn: request accepted", "messaged": "LinkedIn: first message sent", "replied": "LinkedIn: replied",
        "emailing": "LinkedIn got no answer: sending the email", "emailed": "email sent after LinkedIn",
        "no_address": "LinkedIn got no answer and no email address was found", "withdrawn": "LinkedIn stopped"}
    templates.env.globals["email_channel"] = {          # D-067: what the buyer's channel means for the email
        "queued": "Not decided yet: checking whether they are active on LinkedIn",
        "adding": "Not decided yet: checking whether they are active on LinkedIn",
        "email_only": "Email only", "failed": "Email only", "planned": "LinkedIn first; email if no answer",
        "inviting": "LinkedIn first; email if no answer", "invited": "LinkedIn first; email if no answer",
        "accepted": "LinkedIn first; email if no answer", "messaged": "LinkedIn first; email if no answer",
        "replied": "No email: they replied on LinkedIn", "emailing": "Email now: no answer on LinkedIn",
        "emailed": "Emailed after LinkedIn", "no_address": "Email, but no address was found", "withdrawn": "Stopped"}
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

    limiter = login.LoginLimiter()

    def login_conf() -> dict:
        """D-065: login is on when OPERATOR_PASSWORD_HASH is set; the public hostname is then accepted too."""
        if getattr(app.state, "login", None) is None:
            st = runtime().settings
            h = (st.operator_password_hash or "").strip()
            names = st.public_hostname or os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
            app.state.login = {"on": bool(h), "hash": h,
                               "secret": login.session_secret(st.session_secret, h) if h else b"",
                               "hosts": {x.strip().lower() for x in names.split(",") if x.strip()} if h else set()}
        return app.state.login

    def host_of(request: Request) -> str:
        return (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()

    def host_ok(request: Request) -> bool:
        h = host_of(request)
        return h in LOCAL_HOSTS or h in login_conf()["hosts"]

    def is_https(request: Request) -> bool:
        return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"

    def client_of(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")

    def safe_next(path: str | None) -> str:
        p = (path or "/").strip()
        return p if p.startswith("/") and not p.startswith("//") and "\\" not in p and "\n" not in p else "/"

    def operator(request: Request) -> str:
        """Local requests, or the public hostname once login is on; the name is used for the audit trail."""
        if not host_ok(request):
            raise HTTPException(403, HOST_REFUSED)
        return runtime().settings.operator_username

    async def csrf(request: Request) -> None:
        form = await request.form()
        token = request.cookies.get("csrf")
        if not token or not secrets.compare_digest(token, str(form.get("csrf", ""))):
            raise HTTPException(403, "CSRF token missing or invalid; reload the page")

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        token = request.cookies.get("csrf") or secrets.token_urlsafe(24)
        r = runtime()
        ctx.setdefault("words", f"{r.policy.get('outreach.min_words')}-{r.policy.get('outreach.max_words')}")
        flash = request.cookies.get("flash")         # D-081: a refused action's message, shown on the page it came from
        ctx.setdefault("flash", unquote(flash)[:500] if flash else None)
        ctx.update(request=request, csrf=token, now=datetime.now(timezone.utc),
                   phoenix=r.settings.phoenix_ui_url if phoenix_up(r.settings.phoenix_ui_url) else None,
                   emergency=r.repo.emergency_stopped(), live=r.settings.live_sending_enabled, env_mode=r.settings.outreach_mode.value,
                   usage_alerts=open_alerts(r.db), login_on=login_conf()["on"],
                   followups_ready=r.db.one("SELECT count(*) AS n FROM engine_followups WHERE status='ready'")["n"])
        resp = templates.TemplateResponse(request, name, ctx)
        resp.set_cookie("csrf", token, httponly=True, samesite="strict", secure=is_https(request))
        if flash:
            resp.delete_cookie("flash")
        return resp

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def error_page(request: Request, status: int, message: str) -> Response:
        """Refusals and missing pages, shown inside the app with a way back (antislop R-27). A request from a host
        that is not this machine gets plain text: the UI is never rendered for it."""
        if message == HOST_REFUSED or not host_ok(request):
            return PlainTextResponse(message, status_code=status)
        ref = request.headers.get("referer") or ""
        m = re.match(r"https?://[^/]+(/[^\s]*)$", ref)
        back_to = m.group(1) if m and m.group(1) != request.url.path else None
        text = plain((message or "").strip()) or "Something went wrong."     # D-111: plain words, not an HTTP reply
        if request.method == "POST" and back_to and status in (400, 403, 409, 422):
            resp = RedirectResponse(back_to, status_code=303)     # D-081: stay on the page; the message shows at its top
            resp.set_cookie("flash", quote((text[:1].upper() + text[1:])[:500]), max_age=60, httponly=True,
                            samesite="strict", secure=is_https(request))
            return resp
        try:
            resp = render(request, "error.html", status=status, title=ERROR_TITLES.get(status, "Something went wrong"),
                          message=text[:1].upper() + text[1:], back_to=back_to)
        except Exception:                                   # the database itself is down: say so without the shell
            return PlainTextResponse(f"{status}: {text}", status_code=status)
        resp.status_code = status
        return resp

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        """D-065: with login on, every page but the sign-in page, static files and the health check needs a session."""
        path = request.url.path
        if path == "/healthz":
            return PlainTextResponse("ok")
        if path.startswith("/static/") or path == "/login":
            return await call_next(request)
        conf = login_conf()
        if conf["on"] and not login.session_valid(conf["secret"], request.cookies.get(login.SESSION_COOKIE)):
            if not host_ok(request):
                return PlainTextResponse(HOST_REFUSED, status_code=403)
            here = path + ("?" + request.url.query if request.url.query else "")    # keep ?campaign=… after sign-in
            return RedirectResponse("/login?next=" + quote(here if request.method == "GET" else "/", safe="/"),
                                    status_code=303)
        return await call_next(request)

    def login_form(request: Request, nxt: str, error: str = "", status: int = 200) -> HTMLResponse:
        token = request.cookies.get("csrf") or secrets.token_urlsafe(24)
        resp = templates.TemplateResponse(request, "login.html", {"csrf": token, "next": safe_next(nxt), "error": error},
                                          status_code=status)
        resp.set_cookie("csrf", token, httponly=True, samesite="strict", secure=is_https(request))
        return resp

    @app.get("/login")
    def login_page(request: Request, next: str = "/"):
        if not login_conf()["on"]:
            return back("/")
        if not host_ok(request):
            raise HTTPException(403, HOST_REFUSED)
        return login_form(request, next)

    @app.post("/login")
    async def login_submit(request: Request, password: str = Form(""), next: str = Form("/"), _=Depends(csrf)):
        conf = login_conf()
        if not conf["on"]:
            return back("/")
        if not host_ok(request):
            raise HTTPException(403, HOST_REFUSED)
        who = client_of(request)
        if limiter.blocked(who):
            return login_form(request, next, "Too many wrong passwords. Wait 15 minutes and try again.", 429)
        if not login.verify_password(password, conf["hash"]):
            limiter.failed(who)
            runtime().repo.audit("anonymous", "login:failed", "operator_ui", None, {"client": who[:64]})
            return login_form(request, next, "That password is not right.", 401)
        limiter.succeeded(who)
        runtime().repo.audit(runtime().settings.operator_username, "login:ok", "operator_ui", None, {"client": who[:64]})
        resp = back(safe_next(next))
        resp.set_cookie(login.SESSION_COOKIE, login.make_session(conf["secret"]), max_age=login.SESSION_SECONDS,
                        httponly=True, samesite="lax", secure=is_https(request))
        return resp

    @app.post("/logout")
    async def logout(request: Request, _=Depends(csrf)):
        resp = back("/login")
        resp.delete_cookie(login.SESSION_COOKIE)
        return resp

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return error_page(request, exc.status_code, str(exc.detail))

    @app.exception_handler(psycopg.errors.InvalidTextRepresentation)
    async def bad_id(request: Request, exc: Exception):
        return error_page(request, 404, "not found")          # an address with something that is not an id in it

    @app.exception_handler(Exception)
    async def crash(request: Request, exc: Exception):
        import logging
        logging.getLogger("dentrebair.api").exception("unhandled error on %s", request.url.path, exc_info=exc)
        return error_page(request, 500, "something went wrong on this page; the details are in the server log")

    @app.exception_handler(RequestValidationError)
    async def form_error(request: Request, exc: RequestValidationError):
        fields = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
        return error_page(request, 422, "this form is missing or has an invalid value for: " + ", ".join(fields).replace("_", " "))

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(FRONTEND / "static" / "favicon.ico", media_type="image/x-icon")

    # ------------------------------------------------------------------ dashboard & campaigns
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, user: str = Depends(operator)):
        r = runtime()
        campaigns = r.db.all("SELECT c.*, (SELECT COUNT(*) FROM prospects p WHERE p.campaign_id=c.id) AS prospects, "
                             "(SELECT COUNT(*) FROM prospects p WHERE p.campaign_id=c.id AND p.state='AWAITING_APPROVAL') AS awaiting "
                             "FROM campaigns c WHERE c.name NOT LIKE 'bench:%%' ORDER BY created_at DESC")
        pending = r.db.one("SELECT COUNT(*) AS n FROM messages WHERE status IN ('APPROVAL_REQUIRED','NEEDS_OPERATOR')")["n"]
        auto = r.repo.get_control("auto_send_activation")
        return render(request, "home.html", campaigns=campaigns, pending=pending, auto=auto)

    @app.get("/campaigns/new", response_class=HTMLResponse)
    def new_campaign(request: Request, user: str = Depends(operator)):
        return render(request, "campaign_new.html", modes=[m.value for m in OutreachMode], playbooks=pbk.active_versions(runtime().db),
                      cfg=master_config.load(runtime().repo))

    @app.post("/campaigns", dependencies=[Depends(csrf)])
    async def create_campaign(request: Request, name: str = Form(...), industry: str = Form(...), business_category: str = Form(""),
                        geography: str = Form(""), company_size: str = Form(""), business_maturity: str = Form(""),
                        target_opportunity: str = Form(""), seasonal_event: str = Form(""), prospect_count: int = Form(20),
                        evidence_recency_days: str = Form(""), max_research_cost_per_prospect: float = Form(1.5),
                        max_campaign_cost: float = Form(40), sending_mode: str = Form("APPROVAL_REQUIRED"), daily_send_limit: int = Form(60),
                        file: UploadFile | None = File(None), start_now: bool = Form(False), user: str = Depends(operator)):
        data = await read_upload(file) if file is not None and file.filename else None
        allowed = [str(x) for x in (await request.form()).getlist("playbooks")]
        params = CampaignParams(industry=industry, business_category=business_category, geography=geography, company_size=company_size,
                                business_maturity=business_maturity, target_opportunity=target_opportunity, seasonal_event=seasonal_event,
                                prospect_count=prospect_count, evidence_recency_days=int(evidence_recency_days) if evidence_recency_days.strip() not in ("", "0") else None,
                                max_research_cost_per_prospect=max_research_cost_per_prospect, max_campaign_cost=max_campaign_cost,
                                sending_mode=sending_mode, daily_send_limit=daily_send_limit,
                                discover_new_companies=data is None, playbooks=allowed)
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
        choice = r.repo.latest_artifact(pid, "playbook_choice")
        return render(request, "prospect.html", p=p, evidence=r.repo.list_evidence(pid), inv=inv["payload"] if inv else None, opps=opps,
                      choice=choice["payload"] if choice else None, playbook=pbk.get_version(r.db, p.get("playbook_version_id")),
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
    def contacts(request: Request, q: str = "", moved: int = 0, kept: int = 0, user: str = Depends(operator)):
        """D-114: the finished companies moved from Ranked opportunities (replaces the earlier pipeline's contact list)."""
        from dentrebair.engine.contacts_book import moved as moved_rows
        from dentrebair.engine.sending import EngineSender
        r = runtime()
        return render(request, "contacts.html", rows=moved_rows(r.db, q=q[:100], dry=EngineSender(r, engine_cfg()).is_dry_run()),
                      q=q[:100], moved=moved, kept=kept)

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
        logo = signature_logo(r.policy)
        html_doc, _ = render_email(m["body"], m["signature"], m["footer"], image_cid=asset["cid"] if asset else None,
                                   image_alt=asset["alt_text"] if asset else "", logo_cid=logo["cid"] if logo else None,
                                   logo_width=logo["width"] if logo else 120)
        preview = re.sub(r"^.*?<body[^>]*>|</body></html>$", "", html_doc, flags=re.S)
        if logo:
            preview = preview.replace(f'src="cid:{logo["cid"]}"', 'src="/brand/signature-logo"')
        if asset:
            preview = preview.replace(f'src="cid:{asset["cid"]}"', f'src="/messages/{mid}/image?asset={asset["id"]}"')
        attempts = r.db.all("SELECT id, status, passed, evaluation, model, cost_usd, length(bytes) AS size, created_at FROM message_assets "
                            "WHERE message_id=%s ORDER BY created_at", (mid,))
        return render(request, "message.html", m=m, checks=checks, approval=msg.active_approval(r.db, mid), preview=preview,
                      attempts=attempts, infographic_enabled=bool((r.policy.get("outreach.infographic") or {}).get("enabled")),
                      versions=r.db.all("SELECT * FROM message_versions WHERE message_id=%s ORDER BY version", (mid,)),
                      outbox=r.db.all("SELECT * FROM outbox WHERE message_id=%s ORDER BY created_at", (mid,)),
                      dry=ex.is_dry_run(ex._campaign_for_message(mid)), categories=FEEDBACK_CATEGORIES)

    @app.get("/brand/signature-logo")
    def brand_logo(user: str = Depends(operator)):
        logo = signature_logo(runtime().policy) or _404()
        return Response(logo["path"].read_bytes(), media_type=logo["media_type"], headers={"Cache-Control": "private, max-age=300"})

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

    # ------------------------------------------------------------------ new pipeline: ranking and draft review (Phase 5, D-052)
    def engine_cfg():
        from dentrebair.engine.config import EngineConfig
        return EngineConfig.load(runtime().policy)

    def engine_rt():
        if app.state.engine is None:
            from dentrebair.engine.cli import _runtime
            app.state.engine = _runtime(runtime().db)
        return app.state.engine

    def run_now(tid: str) -> None:
        """Run the operator's regenerate at once instead of leaving it for a worker; a failure is shown on the page."""
        from dentrebair.engine.tasks import run_one
        ert = engine_rt()
        run_one(runtime().db, ert.gateway, ert.handlers, owner="review-page", lease_seconds=ert.cfg.lease_seconds,
                task_id=tid)
        t = runtime().db.one("SELECT status, last_error FROM engine_research_tasks WHERE id=%s", (tid,))
        if t and t["status"] not in ("completed", "queued"):
            raise HTTPException(409, f"regenerating did not finish ({t['status']}): {(t['last_error'] or '')[:300]}")

    def reachhunt():
        """ReachHunt for Find email (D-067), or None when it is not configured."""
        if app.state.outreach_deps is not None:
            return app.state.outreach_deps()[0]
        from dentrebair.engine.runtime import reachhunt_provider
        return reachhunt_provider(db=runtime().db)

    def outreach_deps():
        if app.state.outreach_deps is not None:
            return app.state.outreach_deps()
        from dentrebair.engine.runtime import email_verifier, reachhunt_provider
        from dentrebair.engine.sending import EngineSender
        r = runtime()
        rh = reachhunt_provider(db=r.db)
        if rh is None:
            raise HTTPException(409, "ReachHunt is not configured, so nothing can go on LinkedIn")
        return rh, EngineSender(r, engine_cfg(), verifier=email_verifier(r.settings, r.policy))

    def limits_today():
        """D-100: today's daily limits, counted in the mode Send would use (dry-run counters while live sending is off)."""
        from dentrebair.engine.limits import today
        from dentrebair.engine.sending import EngineSender
        r = runtime()
        return today(r.db, engine_cfg(), r.settings, dry_run=EngineSender(r, engine_cfg()).is_dry_run())

    def uid(value: str | None) -> str | None:
        """Engine ids are UUIDs; anything else is a 404, not a database error."""
        if value is None:
            return None
        try:
            return str(uuid.UUID(value))
        except ValueError:
            _404()

    @app.get("/engine", response_class=HTMLResponse)
    def engine_home(request: Request, campaign: str | None = None, uploaded: str | None = None, ran: int = 0, deleted: int = 0, list_deleted: int = 0,
                    page: int = 1, stage: str = "", moved: int = 0, kept: int = 0, user: str = Depends(operator)):
        from dentrebair.engine.sales import metrics, rank
        campaign = uid(campaign)
        db = runtime().db
        campaigns = db.all("SELECT k.id, k.name, k.status, k.config, k.created_at FROM engine_research_campaigns k "
                           "WHERE NOT (k.config ? 'pending') AND NOT (k.config ? 'merged_into') "   # D-069 not started, D-115 joined another
                           "AND NOT (EXISTS (SELECT 1 FROM engine_campaign_companies cc WHERE cc.campaign_id=k.id) AND NOT EXISTS "
                           "(SELECT 1 FROM engine_campaign_companies cc WHERE cc.campaign_id=k.id AND cc.moved_at IS NULL)) "
                           "ORDER BY k.created_at DESC LIMIT 50")      # D-114: a list moved to Contacts in full is done
        cid = campaign or (str(campaigns[0]["id"]) if campaigns else None)
        if cid and not any(str(c["id"]) == cid for c in campaigns):
            _404()
        rows = rank(db, cid, engine_cfg(), datetime.now(timezone.utc).date()) if cid else []
        drafts = {str(d["opportunity_id"]): d for d in db.all(
            "SELECT d.opportunity_id, d.id, d.status, d.recipient FROM engine_drafts d WHERE d.campaign_id=%s", (cid,))} if cid else {}
        buyers = {str(b["opportunity_id"]): b for b in db.all(
            "SELECT oc.opportunity_id, ct.full_name, ct.role FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
            "JOIN engine_opportunities o ON o.id=oc.opportunity_id WHERE oc.is_buyer AND o.campaign_id=%s", (cid,))} if cid else {}
        camp = next((c for c in campaigns if str(c["id"]) == cid), None)
        upload = None
        if is_upload_campaign(camp):
            upload = db.one("SELECT * FROM engine_uploads WHERE campaign_id=%s ORDER BY created_at DESC LIMIT 1", (cid,))
        return render(request, "engine.html", campaigns=campaigns, cid=cid, rows=rows, drafts=drafts, buyers=buyers,
                      m=metrics(db, cid) if cid else None, camp=camp,
                      board=board.statuses(db, cid) if is_upload_campaign(camp) else None, upload=upload,
                      just_uploaded=bool(uploaded), worker=board.worker_status(db), ran=ran, deleted=deleted, list_deleted=list_deleted,
                      page=page, per_page=PER_PAGE, limits=limits_today(), moved=moved, kept=kept,
                      sf=stage if stage in ("waiting", "working", "queued", "sent", "stopped") else "",
                      batches=batches(db, engine_cfg(), cid) if is_upload_campaign(camp) else None)

    @app.get("/engine/campaigns/{campaign_id}/progress")
    def engine_progress(campaign_id: str, ids: str = "", user: str = Depends(operator)):
        """D-096: how far each company is, for the rings on the list page (polled every 5 seconds while any shows)."""
        wanted = [uid(i) for i in ids.split(",") if i.strip()][:PER_PAGE]
        found = board.statuses(runtime().db, uid(campaign_id), company_ids=wanted) if wanted else []
        return {str(s.company["id"]): {"active": s.active, "percent": s.percent, "done": s.done_steps,
                                       "total": len(s.steps), "step": s.current.name} for s in found}

    def upload_page(request: Request, *, mode: str = "paste", status: int = 200, **ctx):
        cfg = engine_cfg()
        base = {"default_usd": cfg.budgets.upload_company_usd, "error": None, "rejected": [], "text": "", "pending": None,
                "columns": uploads.COLUMN_NOTES, "max_contacts": uploads.MAX_CONTACTS, "max_chars": cfg.paste.max_chars}
        resp = render(request, "engine_upload.html", mode="file" if mode == "file" else "paste", **{**base, **ctx})
        resp.status_code = status
        return resp

    @app.get("/engine/upload", response_class=HTMLResponse)
    def engine_upload_form(request: Request, mode: str = "paste", user: str = Depends(operator)):
        return upload_page(request, mode=mode)

    @app.post("/engine/paste", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    def engine_paste(request: Request, text: str = Form(""), campaign: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine import paste
        ert = engine_rt()
        try:
            cid = paste.read(runtime().db, ert.cfg, ert.budget, ert.llm, text=text, actor=user,
                             campaign_id=uid(campaign) if campaign else None)
        except paste.PasteError as exc:
            return upload_page(request, status=400, error=str(exc), text=text, pending=exc.campaign_id or campaign or None)
        return back(f"/engine/paste/{cid}")

    @app.get("/engine/paste/{cid}", response_class=HTMLResponse)
    def engine_paste_preview(request: Request, cid: str, user: str = Depends(operator)):
        from dentrebair.engine import paste
        p = paste.preview(runtime().db, uid(cid))
        if p is None:
            return back(f"/engine?campaign={uid(cid)}")
        return render(request, "engine_paste.html", p=p, cid=uid(cid), default_usd=engine_cfg().budgets.upload_company_usd,
                      error=None)

    @app.post("/engine/paste/{cid}/start", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    def engine_paste_start(request: Request, cid: str, name: str = Form(""), company_usd: Decimal = Form(...),
                           user: str = Depends(operator)):
        from dentrebair.engine import paste
        cid, db = uid(cid), runtime().db
        p = paste.preview(db, cid) or _404()
        if not Decimal("0.10") <= company_usd <= Decimal("2.00"):
            raise HTTPException(400, "the budget per company must be between $0.10 and $2.00")
        try:
            uploads.import_upload(db, engine_cfg(), filename=paste.FILENAME, data=p.campaign["config"]["paste"]["csv"].encode(),
                                  campaign_name=name, company_usd=company_usd, actor=user,
                                  campaign_id=cid)
        except (uploads.UploadError, KeyError) as exc:
            resp = render(request, "engine_paste.html", p=p, cid=cid, default_usd=company_usd,
                          error=str(exc) if isinstance(exc, uploads.UploadError) else "nothing was read from the text yet")
            resp.status_code = 400
            return resp
        into = db.one("SELECT config->>'merged_into' AS m FROM engine_research_campaigns WHERE id=%s", (cid,))["m"]
        return back(f"/engine?campaign={into or cid}&uploaded=1")

    @app.post("/engine/paste/{cid}/discard", dependencies=[Depends(csrf)])
    def engine_paste_discard(cid: str, user: str = Depends(operator)):
        from dentrebair.engine import paste
        paste.discard(runtime().db, uid(cid), user)
        return back("/engine/upload")

    @app.post("/engine/upload", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    async def engine_upload(request: Request, file: UploadFile = File(...), name: str = Form(""),
                            company_usd: Decimal = Form(...), user: str = Depends(operator)):
        data = await read_upload(file)
        cfg = engine_cfg()
        if not Decimal("0.10") <= company_usd <= Decimal("2.00"):
            raise HTTPException(400, "the budget per company must be between $0.10 and $2.00")
        try:
            res = uploads.import_upload(runtime().db, cfg, filename=file.filename or "upload.xlsx", data=data, campaign_name=name,
                                        company_usd=company_usd, actor=user)
        except uploads.UploadError as exc:
            return upload_page(request, mode="file", status=400, default_usd=company_usd, error=str(exc), rejected=exc.rejected)
        return back(f"/engine?campaign={res.campaign_id}&uploaded=1")

    @app.get("/engine/upload-template.xlsx")
    def engine_upload_template(user: str = Depends(operator)):
        return Response(uploads.template_xlsx(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="dentrebair-companies-template.xlsx"'})

    @app.get("/engine/companies/{company_id}", response_class=HTMLResponse)
    def engine_company(request: Request, company_id: str, campaign: str, user: str = Depends(operator)):
        db = runtime().db
        cid, company_id = uid(campaign), uid(company_id)
        camp = db.one("SELECT * FROM engine_research_campaigns WHERE id=%s", (cid,)) or _404()
        found = board.statuses(db, cid, company_id)
        if not found:
            _404()
        s = found[0]
        others = db.all("SELECT ct.full_name, ct.role, ct.anchor, ct.profile_url, oc.contact_id, oc.fit, oc.closeness, oc.relevance, oc.is_buyer "
                        "FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                        "WHERE oc.opportunity_id=%s ORDER BY oc.is_buyer DESC, oc.closeness DESC NULLS LAST",
                        (s.opportunity["id"],)) if s.opportunity else []
        from dentrebair.engine.linkedin import misses
        from dentrebair.engine.uploads import STATUS_WORDS
        names = {str(c["id"]): c["full_name"] for c in s.contacts} | {str(p["contact_id"]): p["full_name"] for p in others}
        missed = misses(db, list(names))
        return render(request, "engine_company.html", s=s, camp=camp, cid=cid, people=others, worker=board.worker_status(db),
                      pain_words=STATUS_WORDS, misses=missed, miss_list=[(names[k], v) for k, v in missed.items()])

    @app.post("/engine/campaigns/{campaign_id}/next-batch", dependencies=[Depends(csrf)])
    def engine_next_batch(campaign_id: str, user: str = Depends(operator)):
        """D-071: the operator starts the list's next batch once the current one has its drafts ready."""
        from dentrebair.engine import uploads
        cid = uid(campaign_id)
        if not uploads.release_next(runtime().db, engine_cfg(), cid, actor=user):
            raise HTTPException(409, "the next companies can start once every company started so far has its drafts "
                                     "ready or was left out, and only while the list is running")
        return back(f"/engine?campaign={cid}")

    @app.post("/engine/campaigns/{campaign_id}/delete", dependencies=[Depends(csrf)])
    def engine_delete_list(campaign_id: str, user: str = Depends(operator)):
        """D-073, D-090: remove an uploaded list, whatever stage its companies reached, so it can be uploaded again."""
        from dentrebair.engine import uploads
        try:
            done = uploads.delete_list(runtime().db, uid(campaign_id), user)
        except uploads.UploadError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine?deleted={done['companies']}&list_deleted=1")

    @app.post("/engine/campaigns/{campaign_id}/companies/delete", dependencies=[Depends(csrf)])
    def engine_delete_companies(campaign_id: str, companies: list[str] = Form(default=[]), only: str = Form(""),
                                user: str = Depends(operator)):
        """D-090: delete the ticked companies, or one row's; deleting them all deletes the list too."""
        from dentrebair.engine import uploads
        cid = uid(campaign_id)
        ids = [uid(only)] if only else [uid(c) for c in companies]
        if not ids:
            raise HTTPException(400, "tick at least one company, or use the delete button on its row")
        try:
            done = uploads.delete_companies(runtime().db, cid, ids, user)
        except uploads.UploadError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine?deleted={done['companies']}&list_deleted=1" if done["list_deleted"] else
                    f"/engine?campaign={cid}&deleted={done['companies']}")

    @app.post("/engine/campaigns/{campaign_id}/companies/move", dependencies=[Depends(csrf)])
    def engine_move_companies(campaign_id: str, companies: list[str] = Form(default=[]), user: str = Depends(operator)):
        """D-114: move the ticked finished companies to Contacts. Their follow-ups, replies and LinkedIn steps go on."""
        db, cid = runtime().db, uid(campaign_id)
        ids = [uid(c) for c in companies]
        if not ids:
            raise HTTPException(400, "tick the finished companies first (Select done ticks them all)")
        done = [str(s.company["id"]) for s in board.statuses(db, cid, company_ids=ids) if s.movable]
        if done:
            from dentrebair.engine.states import audit as audit_row
            with db.tx() as c:
                c.execute("UPDATE engine_campaign_companies SET moved_at=now(), moved_by=%s WHERE campaign_id=%s "
                          "AND company_id = ANY(%s::uuid[]) AND moved_at IS NULL", (user, cid, done))
                audit_row(c, user, "engine:companies_moved", "engine_campaign", cid, {"companies": len(done)})
        left = db.one("SELECT count(*) AS n FROM engine_campaign_companies WHERE campaign_id=%s AND moved_at IS NULL", (cid,))["n"]
        kept = len(ids) - len(done)
        return back(f"/contacts?moved={len(done)}&kept={kept}" if not left else f"/engine?campaign={cid}&moved={len(done)}&kept={kept}")

    @app.post("/engine/campaigns/{campaign_id}/run", dependencies=[Depends(csrf)])
    def engine_run(campaign_id: str, companies: list[str] = Form(default=[]), only: str = Form(""),
                   user: str = Depends(operator)):
        """D-078/D-081: Run on the list page, for the ticked companies or one row's button: a failed step is tried again,
        a company waiting for its batch starts, and the worker in this process runs at once."""
        from dentrebair.engine.tasks import retry
        from dentrebair.engine.uploads import release_companies
        db, cid = runtime().db, uid(campaign_id)
        ids = [uid(only)] if only else [uid(c) for c in companies]
        if not ids:
            raise HTTPException(400, "tick at least one company, or use the Run button on its row")
        start = []
        for s in board.statuses(db, cid, company_ids=ids):
            if s.runnable == "retry":
                for st in s.steps:
                    if st.retry_task:
                        retry(db, st.retry_task, user)
            elif s.runnable == "start":
                start.append(str(s.company["id"]))
        release_companies(db, cid, start, user)
        from dentrebair.cli import wake_worker
        wake_worker()
        return back(f"/engine?campaign={cid}&ran={len(ids)}")

    @app.post("/engine/campaigns/{campaign_id}/retry", dependencies=[Depends(csrf)])
    def engine_retry(campaign_id: str, company: str = Form(""), user: str = Depends(operator)):
        """Try again: a new task for each failed step of the list, or of one company (`company`)."""
        from dentrebair.engine.tasks import retry
        db, cid = runtime().db, uid(campaign_id)
        found = board.statuses(db, cid, company_ids=[uid(company)] if company else None)
        for s in found:
            for st in s.steps:
                if st.retry_task:
                    retry(db, st.retry_task, user)
        return back(f"/engine/companies/{uid(company)}?campaign={cid}" if company else f"/engine?campaign={cid}")

    @app.post("/engine/opportunities/{oid}/verify-anyway", dependencies=[Depends(csrf)])
    def engine_verify_anyway(oid: str, campaign: str = Form(...), reason: str = Form(""), user: str = Depends(operator)):
        """D-075: the operator sends a below-threshold opportunity on (the D-048 operator exception); verification
        still checks its evidence. A playbook may test a gap first, as for any exception."""
        from dentrebair.engine.playbooks import mark_exception
        from dentrebair.engine.runtime import after_routing
        db, ert = runtime().db, engine_rt()
        opp = db.one("SELECT company_id, campaign_id FROM engine_opportunities WHERE id=%s", (uid(oid),))
        if opp is None or str(opp["campaign_id"]) != uid(campaign):
            raise HTTPException(404, "no such opportunity in this list")
        try:
            decision = mark_exception(db, ert.budget, ert.cfg, uid(oid), reason, actor=user)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        after_routing(db, decision, str(opp["campaign_id"]), str(opp["company_id"]))
        return back(f"/engine/companies/{opp['company_id']}?campaign={opp['campaign_id']}")

    @app.post("/engine/companies/{company_id}/identity", dependencies=[Depends(csrf)])
    def engine_company_identity(company_id: str, campaign: str = Form(...), decision: str = Form(...),
                                user: str = Depends(operator)):
        """D-070: the operator settles a 'may be the same business' flag: a different business is screened; the same
        one is left out (rejected as a duplicate)."""
        from dentrebair.engine import uploads
        from dentrebair.engine.sourcing import _screen_if_new
        from dentrebair.engine.states import audit
        db, company_id, cid = runtime().db, uid(company_id), uid(campaign)
        if decision not in ("different", "same"):
            raise HTTPException(400, "unknown decision")
        with db.tx() as c:
            co = c.execute("SELECT identity_status FROM engine_companies WHERE id=%s FOR UPDATE", (company_id,)).fetchone() or _404()
            if co["identity_status"] == "confirmed":
                raise HTTPException(409, "this company has already been settled")
            if decision == "different":
                c.execute("UPDATE engine_companies SET identity_status='confirmed', identity_note=COALESCE(identity_note || '; ', '') "
                          "|| 'operator: a different business', updated_at=now() WHERE id=%s", (company_id,))
            else:
                c.execute("UPDATE engine_companies SET identity_status='confirmed', state='rejected', termination_reason='duplicate', "
                          "identity_note=COALESCE(identity_note || '; ', '') || 'operator: the same business', updated_at=now() "
                          "WHERE id=%s", (company_id,))
            audit(c, user, "engine:identity_settled", "engine_company", company_id, {"decision": decision, "campaign_id": cid})
        if decision == "different" and uploads.released(db, cid, company_id):     # D-071: else its batch screens it
            _screen_if_new(db, cid, company_id, "created")
        return back(f"/engine/companies/{company_id}?campaign={cid}")

    @app.get("/engine/opportunities/{oid}", response_class=HTMLResponse)
    def engine_opportunity(request: Request, oid: str, user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.email_lookup import lookups_for
        from dentrebair.engine.linkedin import check_for, misses
        from dentrebair.engine.sales import usable_claims
        oid = uid(oid)
        db = runtime().db
        opp = db.one("SELECT o.*, c.name AS company, c.website, c.city, c.country FROM engine_opportunities o "
                     "JOIN engine_companies c ON c.id=o.company_id WHERE o.id=%s", (oid,)) or _404()
        ver = db.one("SELECT * FROM engine_verifications WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        sol = db.one("SELECT * FROM engine_solutions WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        draft = db.one("SELECT * FROM engine_drafts WHERE opportunity_id=%s", (oid,))
        people = db.all("SELECT ct.*, oc.fit, oc.relevance, oc.is_buyer, oc.closeness, oc.selection_reason FROM engine_opportunity_contacts oc "
                        "JOIN engine_contacts ct ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s ORDER BY oc.is_buyer DESC, ct.full_name", (oid,))
        emails = {}
        for p in people:
            emails[str(p["id"])] = db.all("SELECT * FROM engine_contact_emails WHERE contact_id=%s ORDER BY created_at", (p["id"],))
        claims = db.all("SELECT cl.*, oc.role AS claim_role FROM engine_opportunity_claims oc JOIN engine_claims cl ON cl.id=oc.claim_id "
                        "WHERE oc.opportunity_id=%s ORDER BY cl.created_at, cl.id", (oid,))
        sources = {}
        for cl in claims:
            sources[str(cl["id"])] = db.all("SELECT ce.relation, ce.quote, ev.url, ev.source_type FROM engine_claim_evidence ce "
                                            "JOIN engine_evidence ev ON ev.id=ce.evidence_id WHERE ce.claim_id=%s", (cl["id"],))
        usable = {c.id for c in usable_claims(db, oid).values()}
        ctx = dict(opp=opp, ver=ver, sol=sol, draft=draft, people=people, emails=emails, claims=claims, sources=sources, usable=usable,
                   approval=None, versions=[], checks=[], recipient_problem=None, max_words=engine_cfg().outreach.max_words,
                   lookups={str(r["contact_id"]): r for r in lookups_for(db, oid)},  # D-062
                   linkedin=check_for(db, oid),                                      # D-063
                   misses=misses(db, [p["id"] for p in people] + ([draft["contact_id"]] if draft else [])),  # D-095
                   limits=limits_today())                                            # D-100
        ctx.update(engine_intelligence_context(db, opp, claims))
        if draft:
            live = draft["status"] not in ("rejected", "sent")
            ctx.update(approval=dr.active_approval(db, str(draft["id"])), words=dr.words(draft["body"]),
                       linkedin_approval=dr.active_approval(db, str(draft["id"]), "linkedin"),
                       versions=db.all("SELECT * FROM engine_draft_versions WHERE draft_id=%s ORDER BY version", (draft["id"],)),
                       checks=dr.problems(db, engine_cfg(), draft, part="email") if live else [],
                       warns=_shown_warnings(dr.warnings(db, engine_cfg(), draft)) if live else {"email": [], "linkedin": []},    # D-102
                       linkedin_checks=dr.problems(db, engine_cfg(), draft, part="linkedin") if draft["status"] != "rejected" else [],
                       recipient_problem=dr.recipient_problem(db, draft))
            ctx.update(engine_send_context(db, draft, opp))
            ctx.update(engine_email_view(draft))
            from dentrebair.engine.capabilities import load_capabilities
            from dentrebair.engine.images import images_of
            ctx.update(images=images_of(db, str(draft["id"])), image_problem=dr.image_problem(engine_cfg(), draft),
                       link_options=load_capabilities().link_options(),
                       image_pending=db.one("SELECT 1 AS x FROM engine_research_tasks WHERE kind='image' AND scope->>'draft_id'=%s "
                                            "AND status IN ('queued','running') LIMIT 1", (str(draft["id"]),)) is not None)
            from dentrebair.engine import linkedin_texts as lt        # D-063: the LinkedIn note and first message
            on_linkedin = lt.route(db, draft) is not None
            ctx.update(on_linkedin=on_linkedin, linkedin_missing=lt.missing_problem(db, draft),
                       linkedin_cfg=engine_cfg().linkedin,
                       my_mailboxes=db.all("SELECT id, address FROM mailboxes WHERE status='ACTIVE' ORDER BY address"),
                       linkedin_pending=on_linkedin and db.one(
                           "SELECT 1 AS x FROM engine_research_tasks WHERE kind=%s AND scope->>'draft_id'=%s "
                           "AND status IN ('queued','running') LIMIT 1", (lt.KIND, str(draft["id"]))) is not None)
            if on_linkedin and not draft["recipient"] and email_waits_for_linkedin(db, oid):      # D-063 step 6: approved now, the address is found only if needed
                ctx.update(recipient_problem=None, recipient_later=True)
            from dentrebair.engine.linkedin_send import email_wait
            from dentrebair.engine.sending import EngineSender
            from dentrebair.policies.jurisdiction import rule_for
            if draft["status"] == "sent":                    # D-112: where its follow-ups stand
                from dentrebair.engine.followups import plan
                fu_conf = followup_settings(db)
                ctx.update(followup=plan(db, {**draft, "opportunity_id": oid}, fu_conf, EngineSender(runtime(), engine_cfg()).is_dry_run()),
                           followup_conf=fu_conf)
            editing = request.query_params.get("edit")      # D-066: one part's texts open for editing in place
            ctx.update(editing=editing if editing in ("email", "linkedin") and live else None,
                       email_waits=email_waits_for_linkedin(db, oid), email_wait=email_wait(db, engine_cfg()), dry_run=EngineSender(runtime(), engine_cfg()).is_dry_run(),
                       country_check=rule_for(opp["country"], runtime().policy) == "review",
                       notice=REVIEW_NOTICES.get(request.query_params.get("done", "")))
        return render(request, "engine_opportunity.html", **ctx)

    @app.get("/engine/drafts/{did}/image/{iid}")
    def engine_draft_image(did: str, iid: str, user: str = Depends(operator)):
        row = runtime().db.one("SELECT bytes, media_type FROM engine_draft_images WHERE id=%s AND draft_id=%s",
                               (uid(iid), uid(did))) or _404()
        return Response(bytes(row["bytes"]), media_type=row["media_type"], headers={"Cache-Control": "private, max-age=86400"})

    def engine_intelligence_context(db, opp: dict, claims: list[dict]) -> dict:
        """D-054: what is mapped on the opportunity versus what actually ran, and the company's other opportunities."""
        from dentrebair.engine.intelligence import load_taxonomy
        from dentrebair.engine.playbooks import load_playbooks
        from dentrebair.engine.sales import provisional
        tax = load_taxonomy()
        text = {str(c["id"]): c["text"] for c in claims}
        runs = db.all("SELECT playbook_id, playbook_version, status, outcome, cost_usd, created_at, unresolved_reason, "
                      "unresolved_note, score_before, score_after FROM engine_playbook_runs "
                      "WHERE opportunity_id=%s ORDER BY created_at", (opp["id"],))
        books = load_playbooks()

        def ran(playbook: str | None) -> str:
            hit = [r for r in runs if r["playbook_id"] == playbook]
            return f"Ran: {(hit[-1]['outcome'] or hit[-1]['status']).replace('_', ' ')}" if hit else "Not run"

        mapped = []
        for m in opp.get("mappings") or []:
            mod = tax.module(m["module"])
            if mod is None:
                continue
            if m["kind"] == "pattern":
                status = "Guidance in the PB-03 run" if any(r["playbook_id"] == "PB-03" for r in runs) else "Guidance only, never run on its own"
            else:
                status = ran(mod.playbook)
            mapped.append({**m, "name": mod.name, "investigation": mod.investigation, "playbook": mod.playbook,
                           "claim_texts": [text[c] for c in m["claims"] if c in text], "status": status})
        discovery = [{**d, "name": tax.discovery[d["playbook"]].name, "claim_texts": [text[c] for c in d["claims"] if c in text]}
                     for d in opp.get("discovery") or [] if d["playbook"] in tax.discovery]
        executed = [{**r, "label": tax.playbook_label(r["playbook_id"]),
                     "name": books[r["playbook_id"]].name if r["playbook_id"] in books else ""} for r in runs]
        evidenced = {str(c["id"]) for c in claims if c["basis"] != "industry_assumption" and not c["contradicted"]}
        others = []
        for o in db.all("SELECT * FROM engine_opportunities WHERE company_id=%s AND campaign_id=%s AND id<>%s "
                        "ORDER BY score DESC NULLS LAST, created_at", (opp["company_id"], opp["campaign_id"], opp["id"])):
            ids = {str(r["claim_id"]) for r in db.all("SELECT oc.claim_id FROM engine_opportunity_claims oc JOIN engine_claims cl "
                                                      "ON cl.id=oc.claim_id WHERE oc.opportunity_id=%s AND cl.basis<>'industry_assumption' "
                                                      "AND NOT cl.contradicted", (o["id"],))}
            others.append({**o, "dut": None if o["desire"] else provisional(o, ids)})
        selections = db.all("SELECT * FROM engine_opportunity_selections WHERE company_id=%s AND campaign_id=%s "
                            "ORDER BY created_at", (opp["company_id"], opp["campaign_id"]))
        for s in selections:                        # D-056: why this opportunity was or was not chosen at each step
            s["this"] = next((c for c in s["candidates"] if c["opportunity_id"] == str(opp["id"])), None)
        return {"mapped": mapped, "discovery": discovery, "executed": executed, "others": others,
                "dut": None if opp["desire"] else provisional(opp, evidenced), "selections": selections}

    def engine_email_view(draft: dict) -> dict:
        """The draft as the recipient will see it: the same composer the send uses (paragraphs, links, the image and the
        page it opens, the signature and footer of the mailbox it would go from). Inline images point at local routes."""
        from dentrebair.engine.sending import EngineSender, SendError
        try:
            s = EngineSender(runtime(), engine_cfg())
            mailbox = s.mailbox_for(draft)
            payload, _ = s.compose(draft, mailbox)
        except SendError as exc:
            return {"email_html": None, "email_from": None, "email_error": str(exc)}
        out = re.sub(r"^.*?<body[^>]*>|</body></html>$", "", payload["html"], flags=re.S)
        if payload.get("image"):
            out = out.replace(f'src="cid:{payload["image"]["cid"]}"', f'src="/engine/drafts/{draft["id"]}/image/{draft["image_id"]}"')
        if payload.get("signature_logo"):
            out = out.replace(f'src="cid:{payload["signature_logo"]["cid"]}"', 'src="/brand/signature-logo"')
        return {"email_html": out, "email_from": mailbox["address"], "email_error": None}

    def engine_send_context(db, draft: dict, opp: dict) -> dict:
        """Phase 5b (D-053): the send record, replies and outcomes. The email as it would leave is `engine_email_view`."""
        from dentrebair.engine.enums import Outcome
        from dentrebair.engine.sending import events_for, suggested_outcome
        out = dict(sends=[], events=[], outcomes=[], outcome_choices=[o.value for o in Outcome], suggestion=None)
        did = str(draft["id"])
        out["sends"] = db.all("SELECT o.*, mb.address AS mailbox FROM outbox o JOIN mailboxes mb ON mb.id=o.mailbox_id "
                              "WHERE o.engine_draft_id=%s ORDER BY o.created_at", (did,))
        out["events"] = [dict(e, suggested=suggested_outcome(e)) for e in events_for(db, did)]
        out["outcomes"] = db.all("SELECT * FROM engine_outcomes WHERE opportunity_id=%s ORDER BY created_at", (opp["id"],))
        out["suggestion"] = next((e["suggested"] for e in reversed(out["events"]) if e["suggested"]), None)
        return out

    def _shown_warnings(w: dict) -> dict:
        """D-108: the email's word count shows beside it (amber when over), so it is not repeated in the sheet note."""
        return {**w, "email": [x for x in w["email"] if not re.match(r"body has \d+ words", x)]}

    def email_waits_for_linkedin(db, opportunity_id) -> bool:
        """D-063: on the LinkedIn route the email goes only once LinkedIn got no answer in time. D-105: unless the
        controls page says Send now."""
        from dentrebair.engine.linkedin_send import BEFORE_EMAIL, email_wait
        if email_wait(db, engine_cfg()) == 0:
            return False
        li = db.one("SELECT route, state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (opportunity_id,))
        return li is not None and li["route"] == "linkedin" and li["state"] in BEFORE_EMAIL

    @app.post("/engine/drafts/{did}/send", dependencies=[Depends(csrf)])
    def engine_draft_send(did: str, seen: str = Form(""), email: str = Form(""), jurisdiction_ack: str = Form(""),
                          user: str = Depends(operator)):
        """D-066: Send is the approval of the version on screen, then the send; a dry run unless live sending is on (D-002,
        D-027, D-053). Without a recipient nothing is tried: the address typed in the Send box is set first. On the
        LinkedIn route before the email is due (D-063), Send approves the email and it goes when the wait ends."""
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.runtime import email_verifier
        from dentrebair.engine.sending import EngineSender, SendError
        did = uid(did)
        r = runtime()
        row = r.db.one("SELECT opportunity_id, recipient, content_hash FROM engine_drafts WHERE id=%s", (did,)) or _404()
        page = f"/engine/opportunities/{row['opportunity_id']}"
        waits = email_waits_for_linkedin(r.db, row["opportunity_id"])
        try:
            if email.strip():
                if seen != row["content_hash"]:
                    raise dr.DraftError("this draft changed since you opened it; reload the page and read it again")
                dr.set_recipient(r.db, engine_cfg(), did, email=email, actor=user)
                seen = r.db.one("SELECT content_hash FROM engine_drafts WHERE id=%s", (did,))["content_hash"]
            elif not row["recipient"] and not waits:
                raise HTTPException(409, "not sent: there is no recipient yet; enter their address in the Send box")
            dr.approve_seen(r.db, engine_cfg(), did, part="email", seen=seen, actor=user)
            if waits:
                return back(page + "?done=email_queued#email-head")
            sender = EngineSender(r, engine_cfg(), verifier=email_verifier(r.settings, r.policy))
            p = sender.preview(did)
            rep = sender.send(did, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash,
                              jurisdiction_ack=jurisdiction_ack == "1", actor=user)
        except (dr.DraftError, SendError) as exc:
            raise HTTPException(409, str(exc))
        if rep.status in ("BLOCKED", "LIMIT_REACHED", "DUPLICATE"):
            raise HTTPException(409, "not sent: " + (rep.detail or rep.status.lower()))
        if rep.status == "FAILED":
            raise HTTPException(409, "not sent: the mail service refused it (" + rep.detail[:300] + ")")
        return back(page + "#email-head")

    @app.post("/engine/opportunities/{oid}/outcome", dependencies=[Depends(csrf)])
    def engine_outcome(oid: str, outcome: str = Form(...), note: str = Form(""), event_id: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine.sending import SendError, record_outcome
        oid = uid(oid)
        db = runtime().db
        db.one("SELECT 1 AS x FROM engine_opportunities WHERE id=%s", (oid,)) or _404()
        try:
            record_outcome(db, oid, outcome, actor=user, note=note, event_id=uid(event_id) if event_id else None)
        except ValueError:
            raise HTTPException(422, "pick an outcome from the list")
        except SendError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine/opportunities/{oid}")

    @app.post("/engine/drafts/{did}/action", dependencies=[Depends(csrf)])
    def engine_draft_action(did: str, action: str = Form(...), subject: str | None = Form(None), body: str | None = Form(None),
                            email: str = Form(""), note: str = Form(""), page: str = Form(""), include: str = Form(""),
                            li_note: str | None = Form(None), li_message: str | None = Form(None), part: str = Form("email"),
                            seen: str = Form(""), mailbox: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.linkedin_send import ByHandError
        from dentrebair.engine.sending import SendError, mark_sent_elsewhere
        did = uid(did)
        db = runtime().db
        row = db.one("SELECT opportunity_id, subject, body, recipient FROM engine_drafts WHERE id=%s", (did,)) or _404()
        try:
            if action == "edit":                   # one part's texts; the email's form also carries its recipient
                dr.edit(db, engine_cfg(), did, actor=user, linkedin_note=li_note, linkedin_message=li_message,
                        subject=row["subject"] if subject is None else subject, body=row["body"] if body is None else body)
                if email.strip() and email.strip().lower() != (row["recipient"] or ""):
                    dr.set_recipient(db, engine_cfg(), did, email=email, actor=user)
            elif action == "linkedin_texts":     # D-063: ask the model for (fresh) LinkedIn texts
                from dentrebair.engine.linkedin_texts import queue_texts
                queue_texts(db, did, actor=user, again=True)
            elif action == "redraft":
                dr.queue_redraft(db, did, actor=user)
            elif action == "image":
                from dentrebair.engine.images import queue_image
                queue_image(db, engine_cfg(), did, actor=user)
            elif action == "image_link":
                from dentrebair.engine.images import set_image_link
                set_image_link(db, did, page, actor=user)
            elif action == "include_image":       # the tick box: send the workflow image with this email or not
                res = dr.set_include_image(db, engine_cfg(), did, include == "1", actor=user)
                if res["needs_image"]:
                    from dentrebair.engine.images import queue_image
                    queue_image(db, engine_cfg(), did, actor=user)
            elif action == "reject":               # one part's text, with the operator's reason
                dr.reject_part(db, engine_cfg(), did, part, actor=user, reason=note)
            elif action == "regenerate":           # the model writes that part again, now (a rejection reason guides it)
                if part in ("linkedin", "linkedin_note", "linkedin_message"):
                    from dentrebair.engine.linkedin_texts import queue_texts
                    only = {"linkedin_note": "note", "linkedin_message": "message"}.get(part)
                    q = queue_texts(db, did, actor=user, again=True, only=only)
                else:
                    q = dr.queue_redraft(db, did, actor=user)
                if q.get("task_id"):
                    run_now(q["task_id"])
                elif q.get("reason"):
                    raise HTTPException(409, q["reason"])
            elif action == "send_linkedin":        # D-066: approves the texts on screen, then the connection request now
                from dentrebair.engine.linkedin_send import run_outreach
                before = db.one("SELECT state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (row["opportunity_id"],))
                if before is None:
                    raise HTTPException(409, "this prospect is not on the LinkedIn route")
                if before["state"] != "planned":
                    raise HTTPException(409, "not sent: the connection request has already gone")
                dr.approve_seen(db, engine_cfg(), did, part="linkedin", seen=seen, actor=user)
                rh, sender = outreach_deps()
                stats = run_outreach(db, engine_cfg(), rh, sender, actor=user, opportunity_id=str(row["opportunity_id"]))
                after = db.one("SELECT state, waiting_for FROM engine_linkedin_outreach WHERE opportunity_id=%s",
                               (row["opportunity_id"],))
                if stats.get("skipped"):
                    raise HTTPException(409, f"not sent: {stats['skipped']}")
                if after["state"] == before["state"]:
                    raise HTTPException(409, "not sent: " + presentable.prose(after["waiting_for"] or "waiting for the next step"))
            elif action == "find_email":           # D-067: steps 1 and 2, then ReachHunt one step on, now
                from dentrebair.engine.email_lookup import find_now
                from dentrebair.engine.runtime import email_verifier
                contact = db.one("SELECT contact_id FROM engine_drafts WHERE id=%s", (did,))["contact_id"]
                if contact is None:
                    raise HTTPException(409, "no buyer was identified for this draft, so there is no one to look up")
                r = runtime()
                res = find_now(db, engine_cfg(), reachhunt(), email_verifier(r.settings, r.policy),
                               opportunity_id=str(row["opportunity_id"]), contact_id=str(contact), actor=user)
                why = res.get("stopped") or res.get("skipped") or res.get("error") or res.get("deferred")
                if why:
                    raise HTTPException(409, f"no address yet: {why}")
            elif action == "check_linkedin":       # D-078: move this buyer's LinkedIn check on by one step, now
                from dentrebair.engine.linkedin import run_checks
                from dentrebair.engine.runtime import email_verifier
                rh = reachhunt()
                if rh is None:
                    raise HTTPException(409, "ReachHunt is not set up on this server (ENRICHMENT_PROVIDER=reachhunt and "
                                             "REACHHUNT_API_KEY), so LinkedIn cannot be checked")
                contact = db.one("SELECT contact_id FROM engine_drafts WHERE id=%s", (did,))["contact_id"]
                r = runtime()
                res = run_checks(db, engine_cfg(), rh, contact_id=str(contact), actor=user,
                                 verifier=email_verifier(r.settings, r.policy))
                why = res.get("stopped") or res.get("error") or res.get("deferred") or res.get("skipped")
                if why:
                    raise HTTPException(409, f"LinkedIn check: {why}")
            elif action == "reject_prospect":      # the whole prospect: nothing on either channel; the contact stays
                dr.reject(db, did, actor=user, reason=note or "rejected by operator")
            elif action == "sent_by_hand":         # D-114: they emailed it themself, from one of the app's mailboxes
                from dentrebair.engine.sending import mark_sent_by_hand
                mark_sent_by_hand(db, did, mailbox_id=uid(mailbox) if mailbox else "", recipient=email, actor=user)
            elif action == "linkedin_sent_by_hand":   # D-114: they messaged the person on LinkedIn themself
                from dentrebair.engine.linkedin_send import mark_sent_by_hand as li_by_hand
                li_by_hand(db, engine_cfg(), str(row["opportunity_id"]), actor=user)
            elif action == "linkedin_replied_by_hand":
                from dentrebair.engine.linkedin_send import mark_replied_by_hand
                mark_replied_by_hand(db, str(row["opportunity_id"]), actor=user)
            elif action == "sent_elsewhere":       # D-066: recording it approves the version on screen
                dr.approve_seen(db, engine_cfg(), did, part="email", seen=seen, actor=user)
                mark_sent_elsewhere(db, engine_cfg(), did, actor=user)
            else:
                raise HTTPException(400, "unknown action")
        except (dr.DraftError, SendError, ByHandError) as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine/opportunities/{row['opportunity_id']}")

    @app.get("/engine/export.csv")
    def engine_export(campaign: str, user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        campaign = uid(campaign)
        db = runtime().db
        db.one("SELECT 1 AS x FROM engine_research_campaigns WHERE id=%s", (campaign,)) or _404()
        text, excluded = dr.export(db, engine_cfg(), campaign, actor=user)
        headers = {"Content-Disposition": f'attachment; filename="dentrebair-drafts-{campaign[:8]}.csv"',
                   "X-Excluded-Drafts": str(len(excluded))}
        return Response(text, media_type="text/csv; charset=utf-8", headers=headers)

    # ------------------------------------------------------------------ usage dashboard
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

    # ------------------------------------------------------------------ playbooks
    def preview_html(body: str) -> str:
        r = runtime()
        logo = signature_logo(r.policy)
        signature = (r.policy.get("outreach.signature") or "").strip() or r.settings.sender_company_name
        footer = build_footer(r.settings.sender_company_name, r.settings.sender_postal_address, "info@example.com")
        html_doc, _ = render_email(body, signature, footer, logo_cid=logo["cid"] if logo else None, logo_width=logo["width"] if logo else 120)
        out = re.sub(r"^.*?<body[^>]*>|</body></html>$", "", html_doc, flags=re.S)
        return out.replace(f'src="cid:{logo["cid"]}"', 'src="/brand/signature-logo"') if logo else out

    @app.get("/playbooks", response_class=HTMLResponse)
    def playbooks(request: Request, user: str = Depends(operator)):
        r = runtime()
        rows = r.db.all(
            "SELECT p.*, v.version, v.when_to_use, v.id AS version_id, "
            "  (SELECT COUNT(*) FROM prospects pr JOIN playbook_versions pv ON pv.id=pr.playbook_version_id WHERE pv.playbook_id=p.id) AS companies, "
            "  (SELECT COUNT(*) FROM opportunities o JOIN playbook_versions pv ON pv.id=o.playbook_version_id "
            "     WHERE pv.playbook_id=p.id AND o.decision='QUALIFIED' AND NOT o.invalidated) AS qualified, "
            "  (SELECT COUNT(*) FROM messages m JOIN opportunities o ON o.id=m.opportunity_id JOIN playbook_versions pv ON pv.id=o.playbook_version_id "
            "     WHERE pv.playbook_id=p.id) AS drafted, "
            "  (SELECT COUNT(*) FROM messages m JOIN opportunities o ON o.id=m.opportunity_id JOIN playbook_versions pv ON pv.id=o.playbook_version_id "
            "     WHERE pv.playbook_id=p.id AND m.status='SENT') AS sent, "
            "  (SELECT COUNT(*) FROM mailbox_events e JOIN outbox ob ON ob.id=e.outbox_id JOIN messages m ON m.id=ob.message_id "
            "     JOIN opportunities o ON o.id=m.opportunity_id JOIN playbook_versions pv ON pv.id=o.playbook_version_id "
            "     WHERE pv.playbook_id=p.id AND e.kind='REPLY') AS replies "
            "FROM playbooks p JOIN LATERAL (SELECT * FROM playbook_versions v WHERE v.playbook_id=p.id ORDER BY version DESC LIMIT 1) v ON true "
            "ORDER BY CASE p.status WHEN 'ACTIVE' THEN 0 WHEN 'PAUSED' THEN 1 ELSE 2 END, p.created_at")
        base = r.db.one("SELECT COUNT(*) AS companies FROM prospects WHERE playbook_version_id IS NULL AND state NOT IN ('NEW','DISCOVERED','VERIFIED')")
        pending = r.db.all("SELECT id, instructions, created_at FROM playbook_drafts WHERE status='PENDING' AND playbook_id IS NULL "
                           "ORDER BY created_at DESC LIMIT 10")
        return render(request, "playbooks.html", playbooks=rows, base=base, pending=pending, cfg=master_config.load(r.repo))

    @app.post("/playbooks/config", dependencies=[Depends(csrf)])
    async def master_config_save(request: Request, user: str = Depends(operator)):
        form = await request.form()
        try:
            cfg = master_config.MasterConfig(**{k: str(form.get(k, "")).strip() for k in master_config.MasterConfig.model_fields})
        except ValidationError as exc:
            raise HTTPException(400, "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors()))
        master_config.save(runtime().repo, cfg, user)
        return back("/playbooks#config")

    @app.get("/playbooks/new", response_class=HTMLResponse)
    def playbook_new(request: Request, user: str = Depends(operator)):
        return render(request, "playbook_new.html", error=None, instructions="")

    @app.post("/playbooks/generate", dependencies=[Depends(csrf)])
    def playbook_generate(request: Request, instructions: str = Form(""), playbook_id: str = Form(""), user: str = Depends(operator)):
        r = runtime()
        try:
            draft_id = pbk.generate_draft(r, instructions, user, playbook_id or None)
        except (pbk.PlaybookError, WorkerFailed) as exc:
            if playbook_id:
                return playbook_page(request, playbook_id, error=str(exc), instructions=instructions)
            return render(request, "playbook_new.html", error=str(exc), instructions=instructions)
        return back(f"/playbooks/drafts/{draft_id}")

    @app.get("/playbooks/drafts/{did}", response_class=HTMLResponse)
    def playbook_draft(request: Request, did: str, user: str = Depends(operator)):
        r = runtime()
        d = r.db.one("SELECT * FROM playbook_drafts WHERE id=%s", (did,)) or _404()
        pb = r.db.one("SELECT * FROM playbooks WHERE id=%s", (d["playbook_id"],)) if d["playbook_id"] else None
        current = pbk.current_version(r.db, str(pb["id"])) if pb else None
        return render(request, "playbook_draft.html", d=d, p=d["proposal"], pb=pb, current=current)

    @app.post("/playbooks/drafts/{did}/confirm", dependencies=[Depends(csrf)])
    def playbook_confirm(did: str, user: str = Depends(operator)):
        try:
            pid = pbk.confirm_draft(runtime(), did, user)
        except pbk.PlaybookError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/playbooks/{pid}?saved=1")

    @app.post("/playbooks/drafts/{did}/discard", dependencies=[Depends(csrf)])
    def playbook_discard(did: str, user: str = Depends(operator)):
        pid = pbk.discard_draft(runtime(), did, user)
        return back(f"/playbooks/{pid}" if pid else "/playbooks")

    def playbook_page(request: Request, pid: str, error: str | None = None, instructions: str | None = None, saved: str | None = None):
        r = runtime()
        pb = r.db.one("SELECT * FROM playbooks WHERE id=%s", (pid,)) or _404()
        versions = r.db.all("SELECT * FROM playbook_versions WHERE playbook_id=%s ORDER BY version DESC", (pid,))
        previews = r.db.all("SELECT pp.*, v.version, co.name AS company FROM playbook_previews pp JOIN playbook_versions v ON v.id=pp.playbook_version_id "
                            "JOIN prospects pr ON pr.id=pp.prospect_id JOIN companies co ON co.id=pr.company_id "
                            "WHERE v.playbook_id=%s ORDER BY pp.created_at DESC LIMIT 20", (pid,))
        for pv in previews:
            email = (pv["result"] or {}).get("email") if pv["result"] else None
            pv["email_html"] = preview_html(email["body"]) if email else None
        pending = r.db.one("SELECT id FROM playbook_drafts WHERE playbook_id=%s AND status='PENDING' ORDER BY created_at DESC LIMIT 1", (pid,))
        v = versions[0] if versions else None
        return render(request, "playbook.html", pb=pb, v=v, versions=versions, previews=previews, pending=pending,
                      companies=playbook_preview.previewable_companies(r), error=error, saved=saved,
                      instructions=instructions if instructions is not None else ((v or {}).get("operator_instructions") or ""),
                      running=any(pv["status"] == "RUNNING" for pv in previews))

    @app.get("/playbooks/{pid}", response_class=HTMLResponse)
    def playbook_view(request: Request, pid: str, saved: str | None = None, user: str = Depends(operator)):
        return playbook_page(request, pid, saved=saved)

    @app.post("/playbooks/{pid}/status", dependencies=[Depends(csrf)])
    def playbook_status(pid: str, status: str = Form(...), user: str = Depends(operator)):
        try:
            pbk.set_status(runtime(), pid, status, user)
        except pbk.PlaybookError as exc:
            raise HTTPException(400, str(exc))
        return back(f"/playbooks/{pid}")

    @app.post("/playbooks/{pid}/preview", dependencies=[Depends(csrf)])
    def playbook_preview_start(pid: str, prospect_id: str = Form(...), user: str = Depends(operator)):
        r = runtime()
        v = pbk.current_version(r.db, pid) or _404()
        try:
            preview_id = playbook_preview.start(r, v.id, prospect_id, user)
        except playbook_preview.PreviewError as exc:
            raise HTTPException(400, str(exc))
        start_preview(runtime, preview_id)
        return back(f"/playbooks/{pid}#previews")

    # ------------------------------------------------------------------ mailboxes & controls
    @app.get("/mailboxes", response_class=HTMLResponse)
    def mailboxes(request: Request, user: str = Depends(operator)):
        from dentrebair.engine.linkedin_send import EMAIL_WAIT_CHOICES, email_wait
        r = runtime()
        mbx.sync_mailboxes(r)
        day = mbx.sending_day(r.settings.sending_timezone)
        live, dry = mbx.counts_today(r.db, day, False), mbx.counts_today(r.db, day, True)
        rows = [dict(m, live_today=live.get(str(m["id"]), 0), dry_today=dry.get(str(m["id"]), 0)) for m in mbx.list_mailboxes(r.db)]
        return render(request, "mailboxes.html", rows=rows, day=day, global_limit=r.settings.daily_global_email_limit,
                      global_live=sum(live.values()),
                      auto=r.repo.get_control("auto_send_activation"),
                      email_wait=email_wait(r.db, engine_cfg()), email_wait_choices=EMAIL_WAIT_CHOICES,
                      followups=followup_settings(r.db), followup_days=FOLLOWUP_DAYS, saved=request.query_params.get("saved"),
                      suppressions=r.db.all("SELECT * FROM suppressions ORDER BY created_at DESC LIMIT 100"))

    @app.post("/followups/settings", dependencies=[Depends(csrf)])
    async def followups_save(request: Request, user: str = Depends(operator)):
        """D-112: the follow-up days and prompts (each follow-up its own; the shared rules added where ticked)."""
        from dentrebair.engine.followups import STEPS, FollowupError, save
        f = await request.form()
        try:
            days = [int(d) if (d := str(f.get(f"day{i}", ""))).isdigit() else None for i in range(1, STEPS + 1)]
            save(runtime().db, days, [str(f.get(f"prompt{i}", "")) for i in range(1, STEPS + 1)],
                 [f.get(f"shared{i}") == "on" for i in range(1, STEPS + 1)], str(f.get("shared", "")), actor=user)
        except FollowupError as exc:
            raise HTTPException(422, str(exc))
        return back("/mailboxes?saved=followups#followups")

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page(request: Request, period: str = "30", user: str = Depends(operator)):
        """D-113: emails, follow-ups, LinkedIn and replies; everyone contacted, best reply first."""
        from dentrebair.engine import dashboard as dash
        from dentrebair.engine.sending import EngineSender
        db = runtime().db
        period = period if period in dash.PERIODS else "30"
        dry, since = EngineSender(runtime(), engine_cfg()).is_dry_run(), dash.since_for(period)
        ppl = dash.people(db, dry=dry, since=since)
        return render(request, "dashboard.html", people=ppl, t=dash.totals(db, ppl, dry=dry, since=since), period=period, dry=dry,
                      li_label={"invited": "Request sent", "accepted": "Accepted", "messaged": "Messaged", "replied": "Replied",
                                "emailing": "No answer", "emailed": "No answer", "no_address": "No answer", "withdrawn": "Stopped"})

    @app.get("/followups", response_class=HTMLResponse)
    def followups_page(request: Request, user: str = Depends(operator)):
        """D-112: the follow-ups the AI wrote, waiting for the operator's Send."""
        from dentrebair.engine.followups import body_hash, ready, settings as fs
        db = runtime().db
        rows = [dict(r, seen=body_hash(r["body"] or ""), words=len((r["body"] or "").split())) for r in ready(db)]
        return render(request, "followups.html", rows=rows, conf=fs(db), done=request.query_params.get("done"),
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
