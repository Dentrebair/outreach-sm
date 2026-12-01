"""Infographic emails: rendering, figures, estimates, image generation/review, approval binding and inline sending."""
from __future__ import annotations

import base64
import hashlib
import io
import json

import httpx
import pytest
from PIL import Image, ImageDraw

from dentrebair.agents.outreach.infographic import brief_validator, compress, evaluation_passed
from dentrebair.execution import messages as msg
from dentrebair.execution.render import IMAGE_MARKER, place_marker, render
from dentrebair.execution.service import ExecutionService
from dentrebair.integrations.openrouter.images import GeneratedImage, ImageClient
from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.orchestrator.state import S
from dentrebair.policies.estimates import savings_estimate
from dentrebair.policies.outreach_rules import check_draft
from dentrebair.schemas.outreach import EmailDraft, ImageEvaluation, InfographicBrief
from tests.conftest import make_settings
from tests.helpers import FakeTransport, attest_controls
from tests.test_pipeline import gateway, setup


def png(w=1584, h=672, label="workflow") -> bytes:
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    for i in range(0, w, 40):
        d.rectangle([i, 100, i + 30, 500], fill=(30 + i % 200, 120, 90))
    d.text((40, 30), label, fill="navy")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class FakeImages:
    def __init__(self):
        self.prompts: list[str] = []

    def generate(self, *, model, prompt, aspect_ratio, resolution):
        self.prompts.append(prompt)
        return GeneratedImage(png(label=f"attempt {len(self.prompts)}"), "image/png", model, 0.067)


BRIEF = {"heading": "From Purchase Request to Stocked Shelves", "subtitle": "Stock checks and approval routing run automatically; your team decides.",
         "steps": [{"title": "Low stock detected", "caption": "Stock levels checked automatically", "kind": "AUTOMATED", "visual": "snack packets"},
                   {"title": "Suppliers confirmed", "caption": "Availability requested and captured", "kind": "AUTOMATED", "visual": "film rolls"},
                   {"title": "Director approves", "caption": "One-tap approval, exceptions flagged", "kind": "HUMAN", "visual": "manager"},
                   {"title": "Owner dashboard", "caption": "Only what needs attention", "kind": "DASHBOARD", "visual": "dashboard"}],
         "dashboard_labels": ["Pending approvals", "Supplier delays"], "customer_journey": ["Order", "Stock confirmed", "On-time dispatch"],
         "outcome_line": "Fewer delays. Less chasing.", "alt_text": "Workflow from low stock to approved purchase.", "industry_visuals": "snacks, vans"}


def good_review(user):
    return {"rendered_text": "From Purchase Request to Stocked Shelves ...", "automates_human_work": False, "readability": 5, "matches_solution": 5}


def bad_review(user):
    return good_review(user) | {"text_errors": ["'reptured' should be 'captured'"], "revision_notes": ["fix spelling"]}


# ---------------------------------------------------------------- rendering
def test_render_escapes_and_formats():
    body = ("Hi Asha, I saw your [review page](https://x.example/r).\n\n**Potential operational outcome:**\n\n- Fewer delays\n- Less <script>x</script>\n\n"
            f"{IMAGE_MARKER}\n\nWould a call help?")
    html_doc, text = render(body, "Deepak", "Reply unsubscribe", image_cid="infographic", image_alt="Workflow")
    assert '<a href="https://x.example/r">review page</a>' in html_doc and "<strong>Potential operational outcome:</strong>" in html_doc
    assert "<script>" not in html_doc and "&lt;script&gt;" in html_doc
    assert '<img src="cid:infographic" alt="Workflow"' in html_doc and "<li>Fewer delays</li>" in html_doc
    assert "review page (https://x.example/r)" in text and "[Image: Workflow]" in text and IMAGE_MARKER not in text
    assert "javascript:" not in render("[x](javascript:alert(1))", "", "")[0].replace("[x](javascript:alert(1))", "")


def test_marker_placed_before_call_to_action():
    assert place_marker("A\n\nB\n\nWould a call help?") == f"A\n\nB\n\n{IMAGE_MARKER}\n\nWould a call help?"
    assert place_marker(f"A\n\n{IMAGE_MARKER}\n\nB").count(IMAGE_MARKER) == 1


def test_without_image_marker_is_dropped():
    html_doc, text = render(f"Hello\n\n{IMAGE_MARKER}\n\nBye", "", "")
    assert "img" not in html_doc and IMAGE_MARKER not in text


# ---------------------------------------------------------------- figures and estimates
def test_savings_estimate_from_scope():
    est = savings_estimate({"remaining_manual_minutes": 6000, "conservative_pct": 55, "central_pct": 72, "credible": True})
    assert (est.low_hours, est.high_hours) == (55, 70) and est.phrase == "an estimated 55-70 staff hours a month"
    assert savings_estimate({"remaining_manual_minutes": 6000, "conservative_pct": 55, "central_pct": 72, "credible": False}) is None
    assert savings_estimate({"remaining_manual_minutes": 60, "conservative_pct": 55, "central_pct": 72, "credible": True}) is None


def _check(body, policy, estimate="an estimated 55-70 staff hours a month"):
    draft = EmailDraft(subject="Approvals at Acme Foods", body=body, claims=[{"text": "x", "evidence_refs": ["E1"]}])
    nums = {"55", "70"}
    return {v.rule for v in check_draft(draft, allowed_urls=set(), valid_refs={"E1"}, solution_names=set(),
                                        supported_text="serves 600 retailers\n" + estimate, company_name="Acme Foods", policy=policy,
                                        estimate_numbers=nums)}


@pytest.mark.critical
def test_only_evidence_numbers_and_labelled_estimate_allowed(policy):
    filler = " word" * 80
    assert "unsupported_figure" not in _check("Acme Foods serves 600 retailers, saving an estimated 55-70 staff hours a month." + filler, policy)
    assert "unsupported_figure" in _check("Acme Foods could save 125 staff hours per 500 transactions." + filler, policy)
    assert "estimate_not_labelled" in _check("Acme Foods would save 55-70 staff hours a month." + filler, policy)
    assert "unsupported_figure" not in _check("Acme Foods before Diwali 2026." + filler, policy)          # years are fine
    assert "raw_html" in _check("Acme Foods <b>bold</b>" + filler, policy)


def test_brief_validator_rules():
    check = brief_validator({"55", "70"}, needs_human_step=True)
    assert check(InfographicBrief.model_validate(BRIEF)) == []
    bad = json.loads(json.dumps(BRIEF))
    bad["dashboard_labels"] = ["Orders 248"]
    bad["outcome_line"] = "Save 125 hours"
    bad["steps"][2]["kind"] = "AUTOMATED"
    errs = " | ".join(check(InfographicBrief.model_validate(bad)))
    assert "125" in errs and "dashboard labels" in errs and "HUMAN step" in errs


def test_compress_meets_email_limits():
    jpeg, w, h = compress(png(), max_width=1200, max_bytes=250_000)
    assert w == 1200 and len(jpeg) <= 250_000 and jpeg[:3] == b"\xff\xd8\xff"


def test_evaluation_gate(policy):
    ok = ImageEvaluation.model_validate(good_review(""))
    assert evaluation_passed(ok, policy) == (True, [])
    for change in ({"leaked_instructions": ["orange indicator"]}, {"automates_human_work": True}, {"readability": 3}):
        assert evaluation_passed(ImageEvaluation.model_validate(good_review("") | change), policy)[0] is False


# ---------------------------------------------------------------- full draft flow
def img_gateway(review=good_review):
    return gateway(infographic_brief=lambda u: BRIEF, infographic_evaluator=review)


def test_email_draft_gets_reviewed_infographic(db, settings, policy):
    fake = FakeImages()
    llm = img_gateway()
    rt, cid, pid = setup(db, settings, policy, llm, images=fake)
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    m = rt.db.one("SELECT * FROM messages")
    asset = msg.active_asset(rt.db, str(m["id"]))
    assert asset and asset["passed"] and m["image_sha256"] == asset["sha256"] == hashlib.sha256(bytes(asset["bytes"])).hexdigest()
    assert m["evaluation_passed"] and m["evaluation"]["image"]["passed"] and IMAGE_MARKER in m["body"]
    assert len(bytes(asset["bytes"])) <= 250_000 and asset["width"] == 1200
    prompt = fake.prompts[0]
    assert '"From Purchase Request to Stocked Shelves"' in prompt and "Render ONLY the quoted strings" in prompt
    evaluator_call = next(c for c in llm.calls if c["worker"] == "infographic_evaluator")
    assert evaluator_call["images"] and evaluator_call["images"][0][0] == "image/jpeg"     # the reviewer sees the image


def test_failing_image_review_goes_to_operator_then_waiver(db, settings, policy):
    fake = FakeImages()
    rt, cid, pid = setup(db, settings, policy, img_gateway(review=bad_review), images=fake)
    assert Orchestrator(rt).process_prospect(pid) == S.DRAFT_NEEDS_OPERATOR
    m = rt.db.one("SELECT * FROM messages")
    assert len(fake.prompts) == 2 and "fix spelling" in fake.prompts[1]                   # bounded retry with feedback
    assert msg.active_asset(rt.db, str(m["id"])) is None and not m["evaluation_passed"]
    with pytest.raises(msg.MessageStateError):
        msg.approve(rt.db, str(m["id"]), "operator")
    # operator removes the image deliberately and re-evaluates
    from dentrebair.agents.outreach.stage import reevaluate_message
    msg.set_image(rt.db, str(m["id"]), None, "operator")
    reevaluate_message(rt, str(m["id"]))
    m = rt.db.one("SELECT * FROM messages")
    assert m["image_waived"] and m["evaluation_passed"] and m["status"] == "APPROVAL_REQUIRED"


@pytest.mark.critical
def test_swapping_or_tampering_image_invalidates_approval(db, policy):
    t = FakeTransport()
    rt, cid, pid = setup(db, make_settings(live_sending_enabled=True), policy, img_gateway(), images=FakeImages())
    rt.transport = t
    from dentrebair.orchestrator.runtime import register_tools
    from dentrebair.orchestrator.tools import ToolRegistry
    rt.tools = ToolRegistry()
    register_tools(rt)
    attest_controls(rt)
    Orchestrator(rt).process_prospect(pid)
    m = rt.db.one("SELECT * FROM messages")
    msg.approve(rt.db, str(m["id"]), "operator")
    rt.db.run("UPDATE message_assets SET bytes = bytes || '\\x00'::bytea WHERE message_id=%s AND status='ACTIVE'", (m["id"],))
    rep = ExecutionService(rt).send(str(m["id"]))
    assert rep.status == "BLOCKED" and any(c.name == "content_matches_approval" and "image" in c.detail for c in rep.failed_checks)
    assert t.calls == []


@pytest.mark.critical
def test_inline_image_is_sent_exactly_as_approved(db, policy):
    t = FakeTransport()
    rt, cid, pid = setup(db, make_settings(live_sending_enabled=True), policy, img_gateway(), images=FakeImages())
    rt.transport = t
    from dentrebair.orchestrator.runtime import register_tools
    from dentrebair.orchestrator.tools import ToolRegistry
    rt.tools = ToolRegistry()
    register_tools(rt)
    attest_controls(rt)
    for mb in rt.db.all("SELECT id FROM mailboxes"):
        rt.db.run("UPDATE mailboxes SET provider_ref='AC'||key, health='{\"ok\": true}', last_health_check_at=now() WHERE id=%s", (mb["id"],))
    Orchestrator(rt).process_prospect(pid)
    rt.db.run("UPDATE contact_emails SET is_mock=false")        # stand-in for a real ReachHunt-verified address
    m = rt.db.one("SELECT * FROM messages")
    msg.approve(rt.db, str(m["id"]), "operator")
    rep = ExecutionService(rt).send(str(m["id"]))
    assert rep.status == "SENT", rep.detail
    sent = t.calls[0][1]
    asset = msg.active_asset(rt.db, str(m["id"]))
    att = sent["attachments"][0]
    assert att["cid"] == "infographic" and att["contentType"] == "image/jpeg" and base64.b64decode(att["content"]) == bytes(asset["bytes"])
    assert 'src="cid:infographic"' in sent["html"] and "[Image:" in sent["text"]
    stored = rt.db.one("SELECT payload FROM outbox")["payload"]
    assert "attachments" not in stored and stored["image"]["sha256"] == asset["sha256"]     # no image bytes in the ledger


def test_hostinger_request_carries_html_and_inline_attachment():
    from dentrebair.integrations.hostinger.client import HostingerMailClient
    from dentrebair.integrations.hostinger.transport import HostingerTransport
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(204)
    tr = HostingerTransport(HostingerMailClient("tok", transport=httpx.MockTransport(handler)))
    tr.send("AC1", {"to": "a@b.c", "subject": "s", "text": "t", "html": "<p>h</p>",
                    "attachments": [{"filename": "workflow.jpg", "content": "QUJD", "contentType": "image/jpeg", "cid": "infographic", "encoding": "base64"}]})
    assert seen["body"]["html"] == "<p>h</p>"
    assert seen["body"]["attachments"] == [{"filename": "workflow.jpg", "content": "QUJD", "contentType": "image/jpeg", "cid": "infographic",
                                            "encoding": "base64"}]


def test_image_client_contract():
    seen = {}

    def handler(req):
        seen.update(path=req.url.path, body=json.loads(req.content))
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(b"PNGDATA").decode(), "media_type": "image/png"}],
                                         "usage": {"cost": 0.0673}})
    out = ImageClient("k", transport=httpx.MockTransport(handler)).generate(model="google/gemini-3.1-flash-image", prompt="p",
                                                                             aspect_ratio="21:9", resolution="1K")
    assert seen["path"] == "/api/v1/images"
    assert seen["body"] == {"model": "google/gemini-3.1-flash-image", "prompt": "p", "aspect_ratio": "21:9", "resolution": "1K",
                            "response_format": "b64_json"}
    assert out.data == b"PNGDATA" and out.cost_usd == 0.0673
