"""Integration adapters, tested against the request/response shapes in the providers' documentation."""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from pydantic import BaseModel, Field

from dentrebair.agents.llm import OpenRouterGateway, WorkerFailed
from dentrebair.integrations.hostinger.client import HostingerError, HostingerMailClient, SendRequest
from dentrebair.integrations.hostinger.transport import HostingerTransport, SendStatus, parse_bounce
from dentrebair.integrations.openrouter.client import OpenRouterClient, OpenRouterError
from dentrebair.integrations.enrichment.adapter import DisabledEnrichment, EmailStatus, EnrichmentRequest
from dentrebair.integrations.search.base import SearchQuery
from dentrebair.integrations.search.brave import BraveSearch
from dentrebair.integrations.search.exa import ExaError, ExaSearch, split_sites
from dentrebair.orchestrator.tools import RetryableToolError
from dentrebair.orchestrator.budget import Budget
from dentrebair.schemas.common import Strict


# ---------------------------------------------------------------- Hostinger Mail API
def hostinger(handler):
    return HostingerMailClient("tok", transport=httpx.MockTransport(handler))


def test_hostinger_send_request_shape():
    seen = {}

    def handler(req):
        seen["path"], seen["auth"], seen["body"] = req.url.path, req.headers["authorization"], json.loads(req.content)
        return httpx.Response(204)
    hostinger(handler).send("AC1a2b", SendRequest(to=["x@y.com"], subject="S", text="T", displayName="Deepak"))
    assert seen["path"] == "/api/v1/mailboxes/AC1a2b/send"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"] == {"to": ["x@y.com"], "subject": "S", "text": "T", "displayName": "Deepak"}


@pytest.mark.critical
@pytest.mark.parametrize("status,ambiguous", [(500, True), (502, True), (504, True), (401, False), (403, False), (422, False), (429, False)])
def test_hostinger_error_classification(status, ambiguous):
    client = hostinger(lambda r: httpx.Response(status, json={"error": "e", "code": "ERR_X", "params": {}}))
    with pytest.raises(HostingerError) as exc:
        client.send("AC1", SendRequest(to=["a@b.c"], subject="s", text="t"))
    assert exc.value.ambiguous is ambiguous and exc.value.code == "ERR_X"


@pytest.mark.critical
def test_hostinger_timeout_is_uncertain_not_failed():
    def handler(req):
        raise httpx.ReadTimeout("read timed out", request=req)
    out = HostingerTransport(hostinger(handler)).send("AC1", {"to": "a@b.c", "subject": "s", "text": "t"})
    assert out.status == SendStatus.UNCERTAIN


def test_hostinger_connect_error_is_definite_failure():
    def handler(req):
        raise httpx.ConnectError("refused", request=req)
    out = HostingerTransport(hostinger(handler)).send("AC1", {"to": "a@b.c", "subject": "s", "text": "t"})
    assert out.status == SendStatus.FAILED and out.retryable


def test_hostinger_find_sent_searches_by_recipient_and_matches_locally():
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, req.content))
        if req.url.path.endswith("/messages/search"):
            assert "INBOX.Sent" in req.url.path
            body = json.loads(req.content)
            assert body == {"to": "x@y.com", "since": "2026-11-29"}
            return httpx.Response(200, json={"data": [
                {"uid": 7, "path": "INBOX.Sent", "date": "2026-11-30T10:00:00Z", "flags": [], "unseen": False, "size": 1, "subject": "Other",
                 "from": {"name": "", "address": "info@dentrebair.in"}, "to": [{"name": "", "address": "x@y.com"}], "cc": [], "bcc": [],
                 "messageId": "<7@h>", "inReplyTo": None, "attachments": []},
                {"uid": 8, "path": "INBOX.Sent", "date": "2026-11-30T10:00:00Z", "flags": [], "unseen": False, "size": 1, "subject": "Hello",
                 "from": {"name": "", "address": "info@dentrebair.in"}, "to": [{"name": "", "address": "x@y.com"}], "cc": [], "bcc": [],
                 "messageId": "<8@h>", "inReplyTo": None, "attachments": []}], "pagination": {"page": 1, "perPage": 100, "total": 2, "totalPages": 1}})
        if req.url.path.endswith("/8/text"):
            return httpx.Response(200, json={"data": {"text": "Body of the message\n\n-- sig", "html": ""}})
        return httpx.Response(404, json={"error": "nf", "code": "ERR_NOT_FOUND", "params": {}})
    found = HostingerTransport(hostinger(handler)).find_sent("AC1", "x@y.com", "Hello", "Body of the message", date(2026, 11, 29))
    assert found and found.uid == 8 and found.message_id == "<8@h>"
    assert any(p.endswith("INBOX.Sent/messages/search") for _, p, _ in calls)


def test_hostinger_follow_up_uses_in_reply_to_reference():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(204)
    HostingerTransport(hostinger(handler)).send("AC1", {"to": "a@b.c", "subject": "s", "text": "t", "in_reply_to": {"uid": 8, "folder": "INBOX.Sent"}})
    assert seen["body"]["inReplyTo"] == {"uid": 8, "folder": "INBOX.Sent"}


def test_bounce_parsing():
    src = "Content-Type: message/delivery-status\n\nReporting-MTA: dns; mx\n\nFinal-Recipient: rfc822; Bad@Example.com\nAction: failed\nStatus: 5.1.1\n"
    assert parse_bounce(src) == (["bad@example.com"], True)
    assert parse_bounce("Final-Recipient: rfc822; a@b.com\nStatus: 4.2.2\n") == (["a@b.com"], False)


# ---------------------------------------------------------------- OpenRouter
class Out(BaseModel):
    answer: str


def or_client(handler, retries=1):
    return OpenRouterClient("key", app_title="Test", transport=httpx.MockTransport(handler), max_retries=retries)


def chat_response(content, model="m", cost=0.001):
    return {"id": "gen-1", "model": model, "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost": cost}}


def test_openrouter_request_and_usage():
    seen = {}

    def handler(req):
        seen["body"], seen["auth"] = json.loads(req.content), req.headers["authorization"]
        return httpx.Response(200, json=chat_response('{"answer":"x"}'))
    res = or_client(handler).chat(model="anthropic/claude-haiku-5.5", messages=[{"role": "user", "content": "q"}], max_tokens=50,
                                  json_schema=Out.model_json_schema(), schema_name="Out", provider={"require_parameters": True, "data_collection": "deny"})
    body = seen["body"]
    assert seen["auth"] == "Bearer key"
    assert body["response_format"]["type"] == "json_schema" and body["response_format"]["json_schema"]["name"] == "Out"
    assert body["provider"] == {"require_parameters": True, "data_collection": "deny"}
    assert "usage" not in body          # deprecated parameter is not sent
    assert res.cost_usd == 0.001 and res.prompt_tokens == 100


def test_openrouter_retries_transient_errors(monkeypatch):
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(429, json={"error": {"message": "slow down"}}) if n["c"] == 1 else httpx.Response(200, json=chat_response("{}"))
    import dentrebair.integrations.openrouter.client as mod
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert or_client(handler).chat(model="m", messages=[], max_tokens=1).content == "{}"
    assert n["c"] == 2


def test_gateway_validates_retries_then_escalates(db, policy):
    p = policy.with_overrides({"models.reasoning": ["cheap/model", "strong/model"], "models.max_validation_retries": 1})
    models = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        body = json.loads(req.content)
        models.append(body["model"])
        content = '{"answer": "ok"}' if body["model"] == "strong/model" else '{"wrong": 1}'
        return httpx.Response(200, json=chat_response(content, body["model"], cost=0.01))
    from dentrebair.persistence.repo import Repo
    cid = Repo(db).create_campaign("g", {"industry": "x"}, "DRY_RUN", 0)
    budget = Budget(db=db, campaign_id=cid, prospect_id=None, scope="discovery", limits={"model_calls": 10, "cost_usd": 1, "tokens": 1e6})
    gw = OpenRouterGateway(or_client(handler), p)
    res = gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=100, prompt_version="w@v1", budget=budget)
    assert models == ["cheap/model", "cheap/model", "strong/model"]
    assert res.escalated and res.output.answer == "ok"
    assert budget.used("model_calls") == 3 and budget.used("cost_usd") == pytest.approx(0.03)


def test_gateway_gives_up_after_bounded_attempts(policy):
    p = policy.with_overrides({"models.reasoning": ["a/m"], "models.max_validation_retries": 1})
    gw = OpenRouterGateway(or_client(lambda r: httpx.Response(200, json=chat_response("not json"))), p, fallback_cost_per_1k=0.0)
    gw._pricing = {}
    with pytest.raises(WorkerFailed):
        gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=10, prompt_version="v")


def test_openrouter_abandons_a_response_that_outlives_the_deadline():
    # Keep-alive bytes reset httpx's read timeout, so only an overall deadline stops a call that never finishes.
    calls = {"n": 0}

    def trickle():
        yield b" "
        yield b" "
        yield json.dumps(chat_response("{}")).encode()

    def handler(req):
        calls["n"] += 1
        return httpx.Response(200, stream=Trickle())

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            yield from trickle()
    client = OpenRouterClient("key", app_title="Test", transport=httpx.MockTransport(handler), max_retries=2, deadline_s=-1)
    with pytest.raises(OpenRouterError) as exc:
        client.chat(model="m", messages=[{"role": "user", "content": "q"}], max_tokens=5)
    assert "no complete response" in exc.value.detail and not exc.value.retryable
    assert calls["n"] == 1             # not retried by the client; the gateway escalates to the next model
    ok = OpenRouterClient("key", app_title="Test", transport=httpx.MockTransport(handler), deadline_s=60)
    assert ok.chat(model="m", messages=[{"role": "user", "content": "q"}], max_tokens=5).cost_usd == 0.001


def test_openrouter_model_catalogue_parsing():
    data = {"data": [{"id": "anthropic/claude-haiku-5.5", "pricing": {"prompt": "0.0000001", "completion": "0.0000005"}, "context_length": 200000,
                      "supported_parameters": ["response_format", "structured_outputs"]}]}
    m = or_client(lambda r: httpx.Response(200, json=data)).models()["anthropic/claude-haiku-5.5"]
    assert m.prompt_price == 1e-7 and m.supports_structured_output


# ---------------------------------------------------------------- Brave, enrichment
def test_brave_request_shape():
    seen = {}

    def handler(req):
        seen["token"], seen["params"] = req.headers["x-subscription-token"], dict(req.url.params)
        return httpx.Response(200, json={"web": {"results": [{"title": "T", "url": "https://a.example", "description": "D", "page_age": "2026-10-01"}]}})
    res = BraveSearch("k", transport=httpx.MockTransport(handler)).search(SearchQuery(query="acme", count=5, country="in"))
    assert seen["token"] == "k" and seen["params"] == {"q": "acme", "count": "5", "country": "IN"}
    assert res.results[0].snippet == "D"


def exa(handler):
    return ExaSearch("k", transport=httpx.MockTransport(handler))


def test_exa_request_shape_moves_site_operators_to_include_domains():
    seen = {}

    def handler(req):
        seen.update(method=req.method, url=str(req.url), key=req.headers["x-api-key"], body=json.loads(req.content))
        return httpx.Response(200, json={"requestId": "r1", "costDollars": {"total": 0.017}, "results": [
            {"id": "1", "title": "Ravi Menon - Head of Supply Chain - Acme Foods | LinkedIn", "url": "https://in.linkedin.com/in/ravi-menon-ops",
             "publishedDate": "2026-10-01T00:00:00.000Z", "author": None, "highlights": ["Head of Supply Chain at Acme Foods.", "Bengaluru"]},
            {"id": "2", "title": "no url"}]})
    res = exa(handler).search(SearchQuery(query='site:linkedin.com/in "Acme Foods" founder OR CEO', count=5, country="in"))
    assert (seen["method"], seen["url"], seen["key"]) == ("POST", "https://api.exa.ai/search", "k")
    b = seen["body"]
    assert b["query"] == '"Acme Foods" founder OR CEO' and b["includeDomains"] == ["linkedin.com/in"]
    assert b["numResults"] == 5 and b["userLocation"] == "IN" and b["type"] == "auto"
    assert b["contents"] == {"highlights": {"maxCharacters": 600}} and "startPublishedDate" not in b
    assert len(res.results) == 1 and res.provider == "exa"
    r = res.results[0]
    assert r.snippet == "Head of Supply Chain at Acme Foods. … Bengaluru" and r.page_age == "2026-10-01T00:00:00.000Z"


def test_exa_site_split_and_freshness():
    assert split_sites("site:LinkedIn.com/posts/ \"Asha Rao\" acme") == ('"Asha Rao" acme', ["linkedin.com/posts"])
    assert split_sites("acme -site:pinterest.com reviews") == ("acme reviews", [])
    assert split_sites("plain query") == ("plain query", [])
    body = ExaSearch("k").body(SearchQuery(query="acme", freshness="py"))
    assert body["startPublishedDate"].endswith("T00:00:00.000Z")


def test_exa_errors():
    with pytest.raises(ExaError, match="402.*NO_MORE_CREDITS.*out of Exa credits"):
        exa(lambda r: httpx.Response(402, json={"requestId": "r", "error": "No credits", "tag": "NO_MORE_CREDITS"})).search(SearchQuery(query="acme"))
    with pytest.raises(ExaError, match="401"):
        exa(lambda r: httpx.Response(401, json={"requestId": "r", "error": "bad key", "tag": "INVALID_API_KEY"})).search(SearchQuery(query="acme"))
    for code in (429, 503):
        with pytest.raises(RetryableToolError):
            exa(lambda r, c=code: httpx.Response(c, json={})).search(SearchQuery(query="acme"))


def test_disabled_enrichment_never_returns_valid():
    r = DisabledEnrichment().find_and_verify(EnrichmentRequest(full_name="A B", company_domain="x.com"))
    assert r.status == EmailStatus.NOT_VERIFIED and r.email is None



def test_gateway_omits_temperature_for_models_that_do_not_accept_it(policy):
    p = policy.with_overrides({"models.reasoning": ["anthropic/claude-sonnet-5.5"]})
    bodies = []
    catalogue = {"data": [{"id": "anthropic/claude-sonnet-5.5", "pricing": {"prompt": "0.000002", "completion": "0.00001"},
                           "supported_parameters": ["response_format", "structured_outputs", "reasoning"]},
                          {"id": "deepseek/x", "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": ["temperature", "response_format"]}]}

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json=catalogue)
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=chat_response('{"answer": "ok"}'))
    gw = OpenRouterGateway(or_client(handler), p)
    gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=10, prompt_version="v")
    assert "temperature" not in bodies[-1]
    gw.policy = policy.with_overrides({"models.reasoning": ["deepseek/x"]})
    gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=10, prompt_version="v")
    assert bodies[-1]["temperature"] == 0.2


def test_gateway_falls_back_when_provider_cannot_compile_schema(policy):
    p = policy.with_overrides({"models.reasoning": ["anthropic/claude-sonnet-5.5", "anthropic/claude-opus-5.5"]})
    bodies = []
    too_large = {"error": {"message": "Provider returned error", "code": 400, "metadata": {
        "raw": json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                                       "message": "The compiled grammar is too large, which would cause performance issues."}})}}}

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        body = json.loads(req.content)
        bodies.append(body)
        return httpx.Response(400, json=too_large) if "response_format" in body else httpx.Response(200, json=chat_response('{"answer": "ok"}'))
    gw = OpenRouterGateway(or_client(handler, retries=0), p)
    res = gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=10, prompt_version="v")
    assert res.output.answer == "ok" and not res.escalated
    assert [("response_format" in b, b["model"]) for b in bodies] == [(True, "anthropic/claude-sonnet-5.5"), (False, "anthropic/claude-sonnet-5.5")]


class _Step(Strict):
    """A nested schema with a field named like a JSON-schema keyword (was schemas.outreach.InfographicStep, removed)."""
    title: str = Field(description="2-5 words")
    caption: str = Field(max_length=80)


class _Brief(Strict):
    heading: str = Field(max_length=60)
    steps: list[_Step] = Field(min_length=4, max_length=5)
    score: int = Field(ge=1, le=5)


def test_relaxed_schema_drops_grammar_heavy_constraints():
    from dentrebair.agents.llm import relax_schema
    text = json.dumps(relax_schema(_Brief.model_json_schema()))
    assert '"minimum"' not in text and '"maximum"' not in text and '"properties"' in text and '"required"' in text


def test_relaxed_schema_keeps_fields_named_like_keywords():
    from dentrebair.agents.llm import relax_schema
    relaxed = relax_schema(_Brief.model_json_schema())
    step = relaxed["$defs"]["_Step"]
    assert "title" in step["properties"] and "title" in step["required"]          # field kept, keyword "title" dropped
    assert "title" not in step and "maxLength" not in json.dumps(relaxed)


def test_openrouter_sends_reasoning_only_when_set():
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=chat_response("{}"))
    c = or_client(handler)
    c.chat(model="m", messages=[], max_tokens=5)
    c.chat(model="m", messages=[], max_tokens=5, reasoning={"effort": "low"})
    assert "reasoning" not in bodies[0]
    assert bodies[1]["reasoning"] == {"effort": "low"}


def test_gateway_uses_tier_reasoning_params_and_names_a_cutoff(policy):
    p = policy.with_overrides({"models.verifier": ["a/m"], "models.reasoning_params": {"verifier": {"effort": "low"}},
                               "models.max_validation_retries": 0})
    bodies = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        bodies.append(json.loads(req.content))
        r = chat_response("")
        r["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, json=r)
    gw = OpenRouterGateway(or_client(handler), p, fallback_cost_per_1k=0.0)
    with pytest.raises(WorkerFailed, match="cut off at max_tokens=10"):
        gw.structured(worker="w", system="s", user="u", output_model=Out, tier="verifier", max_tokens=10, prompt_version="v")
    assert bodies[0]["reasoning"] == {"effort": "low"}
    with pytest.raises(WorkerFailed):
        gw.structured(worker="w", system="s", user="u", output_model=Out, tier="reasoning", max_tokens=10, prompt_version="v")
    assert "reasoning" not in bodies[-1]


def test_reasoning_params_name_real_tiers_and_tiers_stay_model_lists():
    from dentrebair.config import get_policy
    models = get_policy().get("models")
    params = models.get("reasoning_params") or {}
    for tier in params:
        assert isinstance(models.get(tier), list), f"reasoning_params names {tier}, which is not a model tier"
    for tier in ("light", "reasoning", "evaluator", "verifier", "image"):
        assert isinstance(models[tier], list) and models[tier], tier
