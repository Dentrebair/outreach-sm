"""Live provider contract tests (D-056). Off by default: DENTREBAIR_LIVE_TESTS=1 turns them on.

Scripted gateways cannot see what a provider does with a response format, which is how the research schema was
refused for months without a failing test (D-055). Each engine output schema is sent, as the gateway sends it, to
every model of the tier its stage uses, with a tiny prompt. A pass means the provider accepted the schema and
answered in JSON. Calls stop once `live_tests.max_usd` is spent; the remaining cases are skipped, never passed.

Run after any change to an engine output model, a model tier or provider preferences:
    DENTREBAIR_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_live_contracts.py -rs
"""
from __future__ import annotations

import json
import os

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(os.environ.get("DENTREBAIR_LIVE_TESTS") != "1", reason="live provider tests are off")]

from dentrebair.agents.llm import relax_schema  # noqa: E402
from dentrebair.config import get_policy  # noqa: E402
from dentrebair.engine.buyers import BuyerOutput  # noqa: E402
from dentrebair.engine.config import EngineConfig  # noqa: E402
from dentrebair.engine.drafts import DraftOutput  # noqa: E402
from dentrebair.engine.images import ImageBrief, ImageReview  # noqa: E402
from dentrebair.engine.opportunities import ResearchOutput, ResearchPlan  # noqa: E402
from dentrebair.engine.playbooks import PlaybookOutput  # noqa: E402
from dentrebair.engine.screening import ScreeningOutput  # noqa: E402
from dentrebair.engine.solutions import SolutionOutput  # noqa: E402
from dentrebair.engine.verification import VerifierOutput  # noqa: E402

POLICY = get_policy()
CFG = EngineConfig.load(POLICY)
STAGES = [("screening", ScreeningOutput, CFG.screening.model_tier), ("research_plan", ResearchPlan, CFG.research.model_tier),
          ("research", ResearchOutput, CFG.research.model_tier), ("playbook", PlaybookOutput, CFG.playbooks.model_tier),
          ("verification", VerifierOutput, CFG.verification.model_tier),
          ("solution", SolutionOutput, CFG.solutions.model_tier), ("buyers", BuyerOutput, CFG.buyers.model_tier),
          ("draft", DraftOutput, CFG.outreach.model_tier),
          ("image_brief", ImageBrief, CFG.outreach.images.brief_tier), ("image_review", ImageReview, CFG.outreach.images.review_tier)]
CASES = [(stage, model_cls, tier, m) for stage, model_cls, tier in STAGES for m in POLICY.get(f"models.{tier}") or []]
SPENT = {"usd": 0.0}
CAP = float(POLICY.get("live_tests.max_usd", 0.01))


@pytest.fixture(scope="module", autouse=True)
def report_spend(request):
    yield
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.write_line(f"live contract tests spent ${SPENT['usd']:.5f} (cap ${CAP})")


@pytest.fixture(scope="module")
def client():
    from dentrebair.config import get_settings
    from dentrebair.integrations.openrouter.client import OpenRouterClient
    key = get_settings().openrouter_api_key
    if key is None:
        pytest.skip("no OpenRouter key configured")
    return OpenRouterClient(key.get_secret_value(), deadline_s=120)


@pytest.mark.parametrize("stage,model_cls,tier,model", CASES, ids=[f"{s}-{m.split('/')[-1]}" for s, _, _, m in CASES])
def test_provider_accepts_the_schema(client, stage, model_cls, tier, model):
    from dentrebair.integrations.openrouter.client import OpenRouterError
    if SPENT["usd"] >= CAP:
        pytest.skip(f"live test budget ${CAP} spent (${SPENT['usd']:.5f})")
    schema = relax_schema(model_cls.model_json_schema())
    messages = [{"role": "system", "content": "Contract check. Return the smallest JSON object that fits the response "
                                               "schema: empty lists, nulls where allowed, and one-word strings."},
                {"role": "user", "content": "Reply with the JSON only."}]
    try:
        res = client.chat(model=model, messages=messages, max_tokens=1500, json_schema=schema, schema_name=model_cls.__name__,
                          provider=POLICY.get("models.provider_preferences") or None,
                          reasoning=POLICY.get(f"models.reasoning_params.{tier}") or None)
    except OpenRouterError as exc:
        pytest.fail(f"{stage} on {model}: provider refused the request ({len(json.dumps(schema))} schema chars): {exc}")
    SPENT["usd"] += float(res.cost_usd or 0)
    if res.finish_reason != "length":                    # a cut-off answer still proves the schema compiled
        json.loads(res.content)
