"""Usage monitoring: recording per service and email, 10 % budget alerts, Exa hard stop, dashboard."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from dentrebair.api.app import create_app
from dentrebair.integrations.search.base import SearchQuery, SearchResponse
from dentrebair.integrations.search.exa import ExaSearch
from dentrebair.orchestrator.budget import BudgetExceeded
from dentrebair.orchestrator.runtime import register_tools
from dentrebair.orchestrator.tools import Permission, SideEffect, ToolRegistry, ToolSpec
from dentrebair.telemetry.tracing import correlation
from dentrebair.telemetry.usage import UsageRecorder, open_alerts
from tests.conftest import make_settings
from tests.helpers import make_rt


def recorder(db, policy, budget=10.0, hard_stop=True, live=None):
    p = policy.with_overrides({"monitoring.services": {"exa": {"budget_usd": budget, "hard_stop": hard_stop}}})
    return UsageRecorder(db, p, live or {})


def alerts(db, service="exa"):
    return [r["percent"] for r in db.all("SELECT percent FROM usage_alerts WHERE service=%s ORDER BY id", (service,))]


def test_record_takes_campaign_and_company_from_the_trace_context(db, policy):
    rt = make_rt(db, make_settings(), policy)
    cid = rt.repo.create_campaign("c", {"industry": "x"}, "DRY_RUN", 0)
    with correlation(campaign_id=cid):
        rt.usage.record("exa", "web.search", cost_usd=0.017, detail="acme")
    row = db.one("SELECT * FROM service_usage")
    assert (row["service"], str(row["campaign_id"]), float(row["cost_usd"])) == ("exa", cid, 0.017)


def test_alert_at_every_ten_percent_and_only_once(db, policy):
    u = recorder(db, policy)
    u.record("exa", "web.search", cost_usd=0.9)
    assert alerts(db) == []
    u.record("exa", "web.search", cost_usd=0.2)             # 11 %
    assert alerts(db) == [10]
    u.record("exa", "web.search", cost_usd=2.0)             # 31 %: 20 and 30 both crossed
    assert alerts(db) == [10, 20, 30]
    u.record("exa", "web.search", cost_usd=0.1)             # still 32 %
    assert alerts(db) == [10, 20, 30]
    assert [a["percent"] for a in open_alerts(db)] == [30, 20, 10]


@pytest.mark.critical
def test_exa_hard_stop_refuses_the_search_that_would_pass_the_budget(db, policy):
    u = recorder(db, policy, budget=1.0)
    u.record("exa", "web.search", cost_usd=0.99)
    with pytest.raises(BudgetExceeded) as exc:
        u.guard("exa", 0.017)
    assert exc.value.kind == "exa_budget_usd"
    u.guard("brave", 5.0)                                    # services without a hard stop are not blocked


def test_reset_after_top_up_counts_from_zero_and_rearms_alerts(db, policy):
    u = recorder(db, policy, budget=1.0)
    u.record("exa", "web.search", cost_usd=0.95)
    assert alerts(db)[-1] == 90
    u.reset("exa", "operator")
    assert u.spent("exa") == 0
    u.guard("exa", 0.5)                                      # allowed again
    u.record("exa", "web.search", cost_usd=0.15)
    assert alerts(db)[-1] == 10


def test_live_balance_first_look_raises_one_alert_then_steps(db, policy):
    bal = {"used": 2.48, "limit": 5.0, "unit": "USD"}
    u = recorder(db, policy, live={"openrouter": lambda: dict(bal)})
    u.check_all()
    assert alerts(db, "openrouter") == [40]                  # not 10, 20, 30, 40 at once
    u._live_cache.clear()
    bal["used"] = 3.6                                        # 72 %
    u.check_all()
    assert alerts(db, "openrouter") == [40, 50, 60, 70]
    u._live_cache.clear()
    bal.update(used=0.2, limit=10.0)                         # topped up: alerts start again from the new level
    u.check_all()
    bal["used"] = 1.1
    u._live_cache.clear()
    u.check_all()
    assert alerts(db, "openrouter")[-1] == 10


def test_unavailable_live_balance_raises_nothing(db, policy):
    def down():
        raise httpx.ConnectError("offline")
    u = recorder(db, policy, live={"openrouter": down})
    assert u.check_all() == [] and "unavailable" in u.status("openrouter")["source"]


# ---------------------------------------------------------------- through the tool registry
class Q(BaseModel):
    q: str


def test_tool_calls_are_guarded_and_recorded_with_the_reported_cost(db, policy):
    u = recorder(db, policy, budget=0.03)
    reg = ToolRegistry()
    reg.usage = u
    calls = []

    def fake_search(q):
        calls.append(q)
        return SearchResponse(query=q.query, provider="exa", results=[], cost_usd=0.012)
    reg.register(ToolSpec("web.search", "s", SearchQuery, SearchResponse, frozenset({Permission.WEB_SEARCH}), SideEffect.PAID_EXTERNAL_READ,
                          cost_per_call_usd=0.017, service="exa", usage=lambda q, r: {"cost_usd": r.cost_usd}), fake_search)
    box = reg.for_principal("investigation")
    box.invoke("web.search", {"query": "acme"})
    box.invoke("web.search", {"query": "acme two"})
    assert u.spent("exa") == pytest.approx(0.024)            # Exa's own cost, not the 0.017 estimate
    with pytest.raises(BudgetExceeded):
        box.invoke("web.search", {"query": "acme three"})   # 0.024 + 0.017 > 0.03
    assert len(calls) == 2


def test_exa_reported_cost_reaches_the_response():
    def handler(req):
        return httpx.Response(200, json={"requestId": "r", "costDollars": {"total": 0.0123}, "results": []})
    res = ExaSearch("k", transport=httpx.MockTransport(handler)).search(SearchQuery(query="acme"))
    assert res.cost_usd == pytest.approx(0.0123)


def test_reachhunt_credits_recorded_once_per_found_email(db, policy):
    from dentrebair.execution.reachhunt_sync import sync_enrichment
    from dentrebair.orchestrator.runner import Orchestrator
    from tests.test_reachhunt import world
    rt, rh, cid, pid = world(db, policy)
    Orchestrator(rt).process_prospect(pid)
    sync_enrichment(rt)
    rh.finish_search("ravi-menon-ops", "ravi.menon@acmefoods.in")
    sync_enrichment(rt)
    sync_enrichment(rt)                                      # re-reading the list must not charge again
    rows = db.all("SELECT operation, credits, contact_id FROM service_usage WHERE service='reachhunt' AND operation='email_found'")
    assert len(rows) == 1 and float(rows[0]["credits"]) == 20000 and rows[0]["contact_id"] is not None


# ---------------------------------------------------------------- dashboard
def test_usage_dashboard_renders_and_alerts_show_on_every_page(db, policy):
    rt = make_rt(db, make_settings(), policy)
    rt.usage = recorder(db, policy, budget=1.0)
    rt.tools = ToolRegistry()
    register_tools(rt)
    client = TestClient(create_app(rt))
    assert client.get("/usage").status_code == 200
    rt.usage.record("exa", "web.search", cost_usd=0.25)
    page = client.get("/usage").text
    assert "Exa search" in page and "25.0%" in page
    home = client.get("/").text
    assert "Usage alert: exa has used 20% of its budget" in home
    token = client.cookies.get("csrf")
    assert client.post("/usage/alerts/ack", data={"csrf": token}, follow_redirects=False).status_code == 303
    assert open_alerts(db) == [] and "Usage alert" not in client.get("/").text
    assert client.post("/usage/reset", data={"csrf": token, "service": "nope"}).status_code == 400


def test_per_email_shows_ai_tokens_and_cost(db, settings, policy):
    from dentrebair.orchestrator.runner import Orchestrator
    from dentrebair.telemetry.usage_report import per_email
    from tests.test_pipeline import gateway, setup
    rt, cid, pid = setup(db, settings, policy, gateway())
    Orchestrator(rt).process_prospect(pid)
    with correlation(campaign_id=cid, prospect_id=pid):
        rt.usage.record("openrouter", "outreach_drafter", cost_usd=0.012, units=5400, detail="anthropic/claude-sonnet-5.5")
        rt.usage.record("openrouter", "research_planner", cost_usd=0.004, units=2100)
        rt.usage.record("exa", "web.search", cost_usd=0.007)
    row = per_email(rt)[0]
    assert (float(row["ai_tokens"]), row["ai_calls"], float(row["ai_usd"])) == (7500, 2, pytest.approx(0.016))
    assert float(row["total_usd"]) == pytest.approx(0.023)
    page = TestClient(create_app(rt)).get("/usage").text
    assert "7,500" in page and "2 calls" in page
