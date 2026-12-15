"""Sign-in (D-065), the login gate, error pages and the home redirect."""
from __future__ import annotations

import secrets
from urllib.parse import quote

import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from dentrebair.api import auth as login
from dentrebair.api.web import FRONTEND, HOST_REFUSED, Web


def register(app: FastAPI, w: Web) -> None:
    # the shared helpers (api/web.py) under their usual names, so route bodies read as before the split
    (runtime, login_conf, host_ok, is_https, client_of, safe_next, operator, csrf, back, error_page,
     templates) = (
        w.runtime, w.login_conf, w.host_ok, w.is_https, w.client_of, w.safe_next, w.operator, w.csrf,
        w.back, w.error_page, w.templates)

    limiter = login.LoginLimiter()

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

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """Every response: no framing by other sites, no MIME sniffing, no full URLs in Referer to other sites,
        and HTTPS remembered once the app is reached over it (Railway)."""
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if is_https(request):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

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

    @app.get("/", include_in_schema=False)
    def home(user: str = Depends(operator)):
        return back("/engine")
