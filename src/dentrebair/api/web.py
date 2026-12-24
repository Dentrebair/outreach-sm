"""Shared request helpers for the operator UI's route modules: templates, the runtime, sign-in checks, CSRF,
rendering and the engine objects a request needs. Built once per app by build(); routes reach them through Web."""
from __future__ import annotations

import os
import re
import secrets
import socket
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import quote, unquote

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from dentrebair.config import ROOT
from dentrebair.orchestrator.runtime import Runtime, build_runtime
from dentrebair.api import auth as login, presentable
from dentrebair.api.readable import readable
from dentrebair.engine.plain_errors import plain
from dentrebair.telemetry.usage import open_alerts

FRONTEND = ROOT / "frontend"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
HOST_REFUSED = "the operator UI only answers on localhost"
ERROR_TITLES = {400: "Check the form", 403: "Not allowed", 404: "Page not found", 409: "Not done", 413: "File too large",
                422: "Check the form"}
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


class Web(SimpleNamespace):
    """The helpers build() made for one app, by name (w.render, w.runtime, w.csrf, ...)."""


def build(app: FastAPI) -> Web:
    templates = Jinja2Templates(directory=str(FRONTEND / "templates"))
    templates.env.filters["readable"] = readable   # operator text laid out as headings, points and short paragraphs
    for _name in ("when", "day", "words", "qty"):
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
    def runtime() -> Runtime:
        if app.state.rt is None:
            app.state.rt = build_runtime()
        return app.state.rt

    async def read_upload(file: UploadFile) -> bytes:
        data = await file.read(10_000_001)               # never more than the limit in memory
        if len(data) > 10_000_000:
            raise HTTPException(413, "file too large (max 10 MB)")
        if not (file.filename or "").lower().endswith((".xlsx", ".csv")):
            raise HTTPException(400, "upload an .xlsx or .csv file")
        return data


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
        path = m.group(1) if m else None
        back_to = path if path and path != request.url.path and safe_next(path) == path else None   # never "//other.site"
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

    def fullenrich():
        """FullEnrich for Find email (D-120), or None when it is not configured. Tests set app.state.fullenrich."""
        if getattr(app.state, "fullenrich", None) is not None:
            return app.state.fullenrich
        if app.state.outreach_deps is not None:
            return None
        from dentrebair.engine.runtime import fullenrich_provider
        return fullenrich_provider()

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

    def email_waits_for_linkedin(db, opportunity_id) -> bool:
        """D-063: on the LinkedIn route the email goes only once LinkedIn got no answer in time. D-105: unless the
        controls page says Send now."""
        from dentrebair.engine.linkedin_send import BEFORE_EMAIL, email_wait
        if email_wait(db, engine_cfg()) == 0:
            return False
        li = db.one("SELECT route, state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (opportunity_id,))
        return li is not None and li["route"] == "linkedin" and li["state"] in BEFORE_EMAIL

    def send_email(did: str, *, seen: str, email: str = "", ack: bool = False, user: str) -> str:
        """Send on one draft's email (D-066): the version seen is approved, then sent, or queued on the LinkedIn route
        until its wait ends. Returns sent, dry_run, unconfirmed (the Sent-folder check decides) or queued; a refusal
        raises DraftError or SendError."""
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.runtime import email_verifier
        from dentrebair.engine.sending import EngineSender, SendError
        r = runtime()
        row = r.db.one("SELECT opportunity_id, recipient, content_hash FROM engine_drafts WHERE id=%s", (did,))
        if row is None:
            raise dr.DraftError("this draft is gone")
        waits = email_waits_for_linkedin(r.db, row["opportunity_id"])
        if email.strip():
            if seen != row["content_hash"]:
                raise dr.DraftError("this draft changed since you opened it; reload the page and read it again")
            dr.set_recipient(r.db, engine_cfg(), did, email=email, actor=user)
            seen = r.db.one("SELECT content_hash FROM engine_drafts WHERE id=%s", (did,))["content_hash"]
        elif not row["recipient"] and not waits:
            raise SendError("not sent: there is no recipient yet; enter their address in the Send box")
        dr.approve_seen(r.db, engine_cfg(), did, part="email", seen=seen, actor=user, jurisdiction_ack=ack)
        if waits:
            return "queued"                                # D-140: the tick goes with it, for the send after LinkedIn
        sender = EngineSender(r, engine_cfg(), verifier=email_verifier(r.settings, r.policy))
        p = sender.preview(did)
        rep = sender.send(did, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, jurisdiction_ack=ack, actor=user)
        if rep.status in ("BLOCKED", "LIMIT_REACHED", "DUPLICATE"):
            raise SendError("not sent: " + (rep.detail or rep.status.lower()))
        if rep.status == "FAILED":
            raise SendError("not sent: the mail service refused it (" + rep.detail[:300] + ")")
        return {"SENT": "sent", "DRY_RUN_RECORDED": "dry_run"}.get(rep.status, "unconfirmed")

    return Web(templates=templates, runtime=runtime, read_upload=read_upload, login_conf=login_conf, host_of=host_of, host_ok=host_ok, is_https=is_https, client_of=client_of, safe_next=safe_next, operator=operator, csrf=csrf, render=render, back=back, error_page=error_page, engine_cfg=engine_cfg, engine_rt=engine_rt, run_now=run_now, reachhunt=reachhunt, fullenrich=fullenrich, outreach_deps=outreach_deps, limits_today=limits_today, uid=uid, email_waits_for_linkedin=email_waits_for_linkedin, send_email=send_email)


def _404():
    raise HTTPException(404, "not found")
