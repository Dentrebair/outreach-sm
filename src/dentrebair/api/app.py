"""Operator interface (server-rendered). Long-running work happens in `dentrebair worker`, never in a request.

Security: without OPERATOR_PASSWORD_HASH the UI is for the local machine only: `dentrebair serve` binds to loopback
and requests whose Host is not localhost are refused (blocks DNS rebinding). With it (D-065, Railway) every page
needs a password login (api/auth.py) and the public hostname is also accepted. Every POST needs a CSRF
double-submit token (blocks other websites from triggering actions). Every action is audited under OPERATOR_USERNAME.
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from dentrebair.api import web as web_mod
from dentrebair.api.routes import auth, drafts, lists, outreach, settings
from dentrebair.api.web import FRONTEND
from dentrebair.orchestrator.runtime import Runtime


def create_app(rt: Runtime | None = None) -> FastAPI:
    app = FastAPI(title="Dentrebair operator", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.rt = rt
    app.state.engine = None          # the engine runtime (model gateway and task handlers), built on first use
    app.state.outreach_deps = None   # () -> (ReachHunt provider, EngineSender) for the LinkedIn send button
    app.mount("/static", StaticFiles(directory=str(FRONTEND / "static")), name="static")
    w = web_mod.build(app)
    for area in (auth, outreach, lists, drafts, settings):     # auth first: its middleware and error pages wrap the rest
        area.register(app, w)
    return app
