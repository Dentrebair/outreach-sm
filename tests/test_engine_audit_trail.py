"""D-056 acceptance tests that still apply after D-118: model-call observability and buyer relevance. Models are
scripted, the OpenRouter client talks to an httpx MockTransport; nothing external is called.
"""
from __future__ import annotations

import json
import re

import httpx

from dentrebair.agents.llm import OpenRouterGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.config import PolicyConfig
from dentrebair.engine.base import StrictModel
from dentrebair.engine.buyers import Person, buyer_choice
from dentrebair.integrations.openrouter.client import OpenRouterClient
from tests.engine_kit import SARA_QUOTE, outreach  # noqa: F401


# ================================================================ 1. model observability
def test_every_engine_model_call_is_logged_without_content(db, outreach):
    x = outreach()
    rows = db.all("SELECT * FROM engine_model_calls WHERE company_id=%s ORDER BY created_at", (x.co,))
    assert [r["worker"] for r in rows] == ["engine_buyers", "engine_draft"]      # D-088: the sheet step asks no model
    r = rows[0]
    assert (r["provider"], r["model_requested"], r["outcome"]) == ("scripted", "scripted", "valid")
    assert (r["format_requested"], r["format_used"], r["fallback"], r["fallback_reason"]) == ("json_schema", "json_schema", False, None)
    assert r["prompt_version"] == load_file_prompt("engine_buyers").version
    assert re.fullmatch(r"[0-9a-f]{64}", r["schema_sha256"]) and str(r["task_id"]) == str(x.tasks["buyer"]["id"])
    assert SARA_QUOTE not in json.dumps({k: str(v) for k, v in r.items()})      # no prompt or response text is kept


def _gateway(responses):
    """OpenRouterGateway over a MockTransport replaying `responses` (status, body) for chat calls."""
    seen = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(404, json={"error": {"message": "not in this test"}})
        seen.append(json.loads(req.content))
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)
    client = OpenRouterClient("key", app_title="Test", transport=httpx.MockTransport(handler), max_retries=0)
    policy = PolicyConfig({"models": {"light": ["m/one", "m/two"], "max_validation_retries": 1}})
    return OpenRouterGateway(client, policy), seen


class Plan(StrictModel):
    """A small structured answer for the gateway tests."""
    lenses: list[str]
    reason: str


PLAN = json.dumps({"lenses": ["work"], "reason": "x"})


def _ok(content, model="m/one"):
    return 200, {"id": "g", "model": model, "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}}


def test_schema_fallback_retries_and_escalation_are_recorded_per_attempt():
    gw, seen = _gateway([(400, {"error": {"message": "compiled grammar is too large"}}), _ok("{not json"), _ok("{}"),
                         _ok(PLAN, "m/two")])
    events = []
    res = gw.structured(worker="w", system="s", user="u", output_model=Plan, tier="light", max_tokens=100,
                        prompt_version="v9", observe=events.append)
    assert res.model == "m/two"
    assert [(e["model_requested"], e["outcome"], e["format_used"], e["fallback"]) for e in events] == [
        ("m/one", "provider_error", "json_schema", False),                    # refused: the grammar is too large
        ("m/one", "invalid_output", "none", True),                            # retried without the schema
        ("m/one", "invalid_output", "none", True),                            # validation retry, same model
        ("m/two", "valid", "json_schema", False)]                             # escalated: schema sent again
    assert events[1]["fallback_reason"].startswith("schema_too_complex") and events[0]["error"]
    assert [e["attempt"] for e in events] == [1, 2, 3, 4] and [e["escalation_level"] for e in events] == [0, 0, 0, 1]
    assert events[1]["validation_errors"] and events[3]["cost_usd"] == 0.0001 and events[3]["prompt_version"] == "v9"
    assert "response_format" not in seen[1] and "response_format" in seen[3]


def test_a_broken_observer_never_breaks_the_call():
    gw, _ = _gateway([_ok(PLAN)])

    def boom(_):
        raise RuntimeError("log down")
    assert gw.structured(worker="w", system="s", user="u", output_model=Plan, tier="light", max_tokens=100,
                         prompt_version="v1", observe=boom).model == "m/one"


# ================================================================ 3. dimension definitions and selection audit
# ================================================================ 7. buyer relevance
def person(name, role, fit="adjacent", closeness=None):
    return Person(name, role, "company_site", [], None, None, fit, "", closeness)


def test_buyer_is_the_closest_role_not_the_first_listed():
    # KGRN: all three adjacent; Audit came first in the model's list, Tax runs the affected process
    best, why = buyer_choice([person("Ravi", "Director - Audit and Assurance", closeness=2),
                              person("Vineeth", "Director - Tax and Accounting", closeness=4),
                              person("Gopu", "Founder & Managing Partner", closeness=5)])
    assert best.name == "Vineeth" and "closeness 4/5" in why and "nobody named owns" in why
    owner, why = buyer_choice([person("A", "Ops lead", closeness=5), person("B", "Finance manager", "owner_of_outcome", 2)])
    assert owner.name == "B" and why.startswith("owns the affected outcome")
    founder, why = buyer_choice([person("C", "Co-founder", closeness=3)])
    assert founder.name == "C" and "only because no one else qualifies" in why
    assert buyer_choice([]) == (None, "nobody named owns or influences the outcome")
