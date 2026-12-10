"""D-058: workflow images for engine drafts (D-016 stage 1). The image model is a fake that returns a plain picture;
the brief and the vision review are scripted. Nothing is generated or sent anywhere."""
from __future__ import annotations

import io
from decimal import Decimal
from types import SimpleNamespace

import pytest
from PIL import Image

from dentrebair.engine import drafts as dr
from dentrebair.engine.images import (ImageBrief, ImageDeps, brief_problems, cid_for, design_numbers, images_of, make_handlers,
                                      queue_image, set_image_link, unapproved_lines)
from tests.test_engine_outreach import (BODY_L1, DOMAIN, SUBJECT, FakeVerifier, draft_of, drafted, opp_row,  # noqa: F401
                                        outreach, work)
from tests.test_engine_research import make  # noqa: F401
from tests.test_engine_sending import build

pytestmark = pytest.mark.images_required

BRIEF = {"heading": "Same-Day Quotes", "before": {"label": "Quotes typed manually", "visual": "a clerk retyping a quote",
                                                   "source": "K1", "figure": ""},
         "turn": [{"label": "One request form", "kind": "AUTOMATED", "icon": "a form on a tablet"},
                  {"label": "Rates fill quote", "kind": "AUTOMATED", "icon": "a rate sheet"},
                  {"label": "Staff approve", "kind": "HUMAN", "icon": "a person with a tick"}],
         "after": {"label": "Quotes go out", "visual": "a coordinator sending a quote, a truck leaving"},
         "benefits": [{"figure": "", "label": "Less retyping", "icon": "a crossed-out keyboard", "source": "none"},
                      {"figure": "", "label": "Faster replies", "icon": "a clock", "source": "none"}],
         "alt_text": "A quote story: manual retyping before, a form and rate table, then same-day quotes.",
         "industry_visuals": "trucks and containers", "page": "shipment-document-check"}
GUIDE = "https://dentrebair.com/guides/logistics/shipment-document-check"
SITE = "https://dentrebair.com/automation"
OK = {"rendered_text": "Same-Day Quotes\nQuotes typed manually\nStaff approve\nLess\nretyping\ndentrebair", "text_errors": [],
      "leaked_instructions": [], "unsupported_figures": [], "logos_or_brands": [], "automates_human_work": False,
      "readability": 5, "matches_solution": 5, "revision_notes": []}
BAD = {**OK, "text_errors": ["'Qoute' is misspelled"], "readability": 3, "revision_notes": ["spell Quote correctly"]}


class FakeImages:
    """Stands in for OpenRouter image generation: a plain picture, a different colour each call."""

    def __init__(self, cost=0.067, fail=False):
        self.cost, self.fail, self.prompts = cost, fail, []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("image generation failed: fake/image: 502")
        buf = io.BytesIO()
        Image.new("RGB", (1344, 576), (200, 220 - len(self.prompts) * 10, 240)).save(buf, "PNG")
        return SimpleNamespace(data=buf.getvalue(), media_type="image/png", model="fake/image", cost_usd=self.cost)


def with_images(x, gen, *, brief=BRIEF, reviews=(OK,)):
    x.llm.responses.update({"engine_image_brief": brief, "engine_image_review": list(reviews)})
    x.rt.handlers.update(make_handlers(ImageDeps(llm=x.llm, budget=x.rt.budget, cfg=x.rt.cfg, generate=gen)))
    return gen


def run_image(db, x):
    queue_image(db, x.rt.cfg, x.did, actor="operator")
    t = work(db, x.rt)
    assert t["kind"] == "image"
    return t


# ================================================================ approval binds the image
def test_passed_image_is_part_of_the_approved_content(db, drafted):
    x = drafted
    with pytest.raises(dr.DraftError, match="no reviewed image"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    gen = with_images(x, FakeImages(), reviews=(OK, OK))
    t = run_image(db, x)
    assert t["status"] == "completed", t["last_error"]
    row = draft_of(db, x.oid)
    im = images_of(db, x.did)
    assert len(im) == 1 and im[0]["passed"] and str(row["image_id"]) == str(im[0]["id"]) and row["image_sha256"] == im[0]["sha256"]
    assert row["image_link"] == GUIDE and im[0]["link_url"] == GUIDE
    assert row["version"] == 2 and row["content_hash"] == dr.content_hash(row["recipient"], SUBJECT, BODY_L1, im[0]["sha256"], GUIDE)
    assert row["content_hash"] != dr.content_hash(row["recipient"], SUBJECT, BODY_L1, im[0]["sha256"])      # so is the link
    assert row["content_hash"] != dr.content_hash(row["recipient"], SUBJECT, BODY_L1)           # the image is in the hash
    assert "Act as an expert business process" in gen.prompts[0] and 'Heading: "Same-Day Quotes"' in gen.prompts[0]
    assert "Left scene (today)" in gen.prompts[0] and "Tiles under the right scene" in gen.prompts[0]
    assert "the image has no section titles" in gen.prompts[0]
    review_call = [c for c in x.llm.calls if c["worker"] == "engine_image_review"][-1]
    assert review_call["images"] and review_call["images"][0][0] == "image/jpeg"                 # the reviewer saw the image
    charged = db.one("SELECT sum(amount) AS s FROM budget_ledger WHERE engine_task_id=%s AND kind='cost_usd'", (t["id"],))["s"]
    assert Decimal(charged) == Decimal("0.067")          # reserved at 0.08, settled at the reported cost (scripted models are free)

    first = dr.approve(db, x.rt.cfg, x.did, actor="operator")
    run_image(db, x)                                                                               # regenerate
    row = draft_of(db, x.oid)
    assert row["version"] == 3 and len(images_of(db, x.did)) == 2 and dr.active_approval(db, x.did) is None
    assert db.one("SELECT status FROM engine_draft_approvals WHERE id=%s", (first,))["status"] == "invalidated"
    assert opp_row(db, x.oid)["state"] == "ready_for_review"
    assert [v["image_sha256"] is not None for v in
            db.all("SELECT image_sha256 FROM engine_draft_versions WHERE draft_id=%s ORDER BY version", (x.did,))] == [False, True, True]


def test_failed_review_feeds_the_next_attempt(db, drafted):
    x = drafted
    gen = with_images(x, FakeImages(), reviews=(BAD, OK))
    assert run_image(db, x)["status"] == "completed"
    im = images_of(db, x.did)
    assert [i["passed"] for i in im] == [False, True] and any("misspelled" in p for p in im[0]["problems"])
    assert "Corrections from the review" not in gen.prompts[0]
    assert "spell Quote correctly" in gen.prompts[1] and "readability 3/5" in gen.prompts[1]
    assert str(draft_of(db, x.oid)["image_id"]) == str(im[1]["id"])


def test_no_passing_image_blocks_approval_until_the_operator_unticks_the_image(db, drafted):
    x = drafted
    with_images(x, FakeImages(), reviews=(BAD, BAD))
    t = run_image(db, x)
    assert t["status"] == "completed" and t["result"]["passed"] is False
    assert draft_of(db, x.oid)["image_id"] is None and len(images_of(db, x.did)) == 2
    with pytest.raises(dr.DraftError, match="image box is ticked"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    dr.set_include_image(db, x.rt.cfg, x.did, False, actor="operator")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    assert draft_of(db, x.oid)["status"] == "approved"
    assert db.one("SELECT 1 AS x FROM audit_log WHERE action='engine:image_excluded' AND target_id=%s", (x.did,))


def test_failed_generation_is_not_billed_and_fails_the_task(db, drafted):
    x = drafted
    with_images(x, FakeImages(fail=True))
    t = run_image(db, x)
    assert t["status"] != "completed" and images_of(db, x.did) == []
    charged = db.one("SELECT coalesce(sum(amount), 0) AS s FROM budget_ledger WHERE engine_task_id=%s AND kind='cost_usd'",
                     (t["id"],))["s"]
    assert Decimal(charged) == 0                         # the 0.08 reservation is released: failed generations are not billed


def test_a_budget_stop_does_not_block_a_later_request(db, drafted):
    """Seen in the preview run: the stopped task kept the request key, so asking again queued nothing."""
    x = drafted
    with_images(x, FakeImages())
    db.run("UPDATE engine_research_campaigns SET company_budget_usd=0.01 WHERE id=%s", (x.cid,))
    t = run_image(db, x)
    assert t["status"] == "stopped_budget" and images_of(db, x.did) == []
    db.run("UPDATE engine_research_campaigns SET company_budget_usd=0.25 WHERE id=%s", (x.cid,))
    assert queue_image(db, x.rt.cfg, x.did)["queued"] is True
    assert work(db, x.rt)["status"] == "completed" and draft_of(db, x.oid)["image_id"] is not None


def test_queueing_is_once_per_state_and_capped(db, drafted):
    x = drafted
    assert queue_image(db, x.rt.cfg, x.did)["queued"] is True
    assert queue_image(db, x.rt.cfg, x.did)["queued"] is False                 # same state: same task
    with_images(x, FakeImages())
    work(db, x.rt)
    assert queue_image(db, x.rt.cfg, x.did, only_missing=True)["queued"] is False   # a redraft keeps its image
    x.rt.cfg.outreach.images.max_per_draft = 1
    with pytest.raises(dr.DraftError, match="limit 1"):
        queue_image(db, x.rt.cfg, x.did)
    dr.reject(db, x.did, actor="operator", reason="no")
    x.rt.cfg.outreach.images.max_per_draft = 6
    with pytest.raises(dr.DraftError, match="rejected"):
        queue_image(db, x.rt.cfg, x.did)


# ================================================================ the brief's rules (code, not the model)
def test_brief_rules():
    b = ImageBrief.parse_json(BRIEF)
    rules = dict(automation_allowed=True, source_terms=["google", "rating", "reviews"], company_name="Synthetic Freight",
                 claim_numbers={"K1": {Decimal("3")}}, design={Decimal("1")})
    assert brief_problems(b, **rules) == []
    assert any("process redesign" in p for p in brief_problems(b, **{**rules, "automation_allowed": False}))
    assert any("at most 4 words" in p for p in brief_problems(ImageBrief.parse_json({**BRIEF, "heading": "From Quote Request to Reply"}), **rules))
    wordy = {**BRIEF, "turn": [{**t, "label": "Staff check every quote"} for t in BRIEF["turn"]]}
    assert any("at most 3 words" in p for p in brief_problems(ImageBrief.parse_json(wordy), **rules))
    assert any("before.source" in p for p in brief_problems(ImageBrief.parse_json({**BRIEF, "before": {**BRIEF["before"], "source": "K9"}}), **rules))
    rated = ImageBrief.parse_json({**BRIEF, "heading": "Better Google rating"})
    assert any("review source" in p for p in brief_problems(rated, **rules))
    no_human = ImageBrief.parse_json({**BRIEF, "turn": [{**t, "kind": "AUTOMATED"} for t in BRIEF["turn"]]})
    assert any("HUMAN" in p for p in brief_problems(no_human, **rules))
    assert any("not one of the listed pages" in p for p in
               brief_problems(ImageBrief.parse_json({**BRIEF, "page": "freight-forwarding"}), **rules, pages={"shipment-document-check"}))
    assert brief_problems(b, **rules, pages={"shipment-document-check"}) == []
    assert brief_problems(ImageBrief.parse_json({**BRIEF, "page": "none"}), **rules, pages={"shipment-document-check"}) == []
    own = ImageBrief.parse_json({**BRIEF, "heading": "Google Freight quotes"})
    assert brief_problems(own, **{**rules, "company_name": "Google Freight"}) == []       # part of the company's own name


def tiles(*benefits):
    return ImageBrief.parse_json({**BRIEF, "benefits": [{"icon": "an icon", **x} for x in benefits]})


def test_figures_today_on_the_before_scene_and_process_figures_in_the_benefits():
    """Operator, 2026-12-09: benefits in numbers where relevant, without bias. A claim's number describes today and may
    appear only on the before scene (a "25 days" pain figure in the benefit row reads as a result); a benefit figure
    must be stated by the proposed process; outcome figures nobody computed never appear."""
    rules = dict(automation_allowed=True, source_terms=[], company_name="Synthetic Freight",
                 claim_numbers={"K1": {Decimal("3")}}, design={Decimal("1")})
    before = lambda fig: {**BRIEF, "before": {**BRIEF["before"], "figure": fig}}   # noqa: E731
    assert brief_problems(ImageBrief.parse_json(before("3")), **rules) == []
    assert any("not stated by K1" in p for p in brief_problems(ImageBrief.parse_json(before("25")), **rules))
    ok = tiles({"figure": "1", "label": "owner per job", "source": "design"},
               {"figure": "", "label": "Less retyping", "source": "none"})
    assert brief_problems(ok, **rules) == []
    for bad, why in [({"figure": "3", "label": "day wait today", "source": "K1"}, "put its number on the before scene"),
                     ({"figure": "", "label": "Shorter waits", "source": "K1"}, "put its number on the before scene"),
                     ({"figure": "40%", "label": "fewer calls", "source": "design"}, "not stated by the proposed process"),
                     ({"figure": "5", "label": "hours saved", "source": "none"}, "needs a source")]:
        out = brief_problems(tiles(bad, {"figure": "", "label": "Less retyping", "source": "none"}), **rules)
        assert any(why in p for p in out), (bad, out)
    assert any("figure in `figure`" in p for p in
               brief_problems(tiles({"figure": "", "label": "3 days faster", "source": "none"},
                                    {"figure": "", "label": "Less retyping", "source": "none"}), **rules))
    for field in ("heading", "before"):
        bad = {**BRIEF, "heading": "Quotes in 3 days"} if field == "heading" else \
            {**BRIEF, "before": {**BRIEF["before"], "label": "3 day quotes"}}
        assert any("put figures only in a `figure` field" in p for p in brief_problems(ImageBrief.parse_json(bad), **rules))
    assert design_numbers("Give each job one named owner and a daily update") == {Decimal("1")}


def test_too_many_words_fail():
    rules = dict(automation_allowed=True, source_terms=[], company_name="X", claim_numbers={"K1": set()}, design=set())
    assert any("words in the image" in p for p in brief_problems(ImageBrief.parse_json(BRIEF), **{**rules, "max_words": 10}))


# ================================================================ the email carries exactly the approved image
def test_send_attaches_the_approved_image_inline(db, policy, drafted):
    x = drafted
    with_images(x, FakeImages())
    run_image(db, x)
    w = build(db, policy, x)
    row = draft_of(db, x.oid)
    p = w.s.preview(x.did)
    assert any(c.name == "image_ready" and c.passed for c in p.checks)
    assert "[Image: A quote story: manual retyping before, a form and rate table, then same-day quotes.]" in p.text
    mailbox = w.s.mailbox_for(w.s._draft(x.did))
    payload, h = w.s.compose(w.s._draft(x.did), mailbox)
    cid = cid_for(row["image_sha256"])
    assert f'src="cid:{cid}"' in payload["html"] and payload["image"]["sha256"] == row["image_sha256"]
    rep = w.s.send(x.did, mailbox_id=str(mailbox["id"]), send_hash=p.send_hash, actor="operator")
    assert rep.status == "SENT", rep.detail
    sent = w.t.calls[-1][1]
    att = [a for a in sent["attachments"] if a["cid"] == cid]
    assert len(att) == 1 and att[0]["contentType"] == "image/jpeg"
    stored = db.one("SELECT payload FROM outbox WHERE id=%s", (rep.outbox_id,))["payload"]
    assert "attachments" not in stored                                          # bytes are never copied into the outbox


def test_tampered_image_bytes_are_never_sent(db, policy, drafted):
    x = drafted
    with_images(x, FakeImages())
    run_image(db, x)
    w = build(db, policy, x)
    draft = w.s._draft(x.did)
    payload, _ = w.s.compose(draft, w.s.mailbox_for(draft))
    db.run("UPDATE engine_draft_images SET bytes=%s WHERE draft_id=%s", (b"not the approved picture", x.did))
    with pytest.raises(RuntimeError, match="do not match"):
        w.s._with_logo(payload, x.did)


def test_text_outside_the_approved_strings_fails_the_review():
    """Seen live (2026-12-09): the reviewer transcribed signage ("CUSTOMS CLEARANCE") but did not flag it."""
    approved = ["Open Shared Shipment Record", "Staff log each job in the shared tracker.", "HUMAN DECISION", "Customer Journey"]
    text = "Open Shared\nShipment Record\nCUSTOMS CLEARANCE\nHUMAN DECISION\nStaff log each job in the shared tracker.\ndentrebair"
    assert unapproved_lines(text, approved) == ["CUSTOMS CLEARANCE"]
    assert unapproved_lines("Customer Journey\n\nOpen Shared Shipment Record", approved) == []


def test_review_with_unapproved_text_is_retried(db, drafted):
    x = drafted
    sign = {**OK, "rendered_text": OK["rendered_text"] + "\nFREIGHT FORWARDING"}
    with_images(x, FakeImages(), reviews=(sign, OK))
    run_image(db, x)
    im = images_of(db, x.did)
    assert [i["passed"] for i in im] == [False, True] and "FREIGHT FORWARDING" in im[0]["problems"][0]


def test_no_image_is_paid_for_without_room_to_review_it(db, drafted):
    """Seen in the preview run: the second image was paid for, then the review was refused by the company cap."""
    x = drafted
    gen = with_images(x, FakeImages(), reviews=(BAD, OK))
    spent = x.rt.budget.spent(x.cid, company_id=x.co)
    # room for one generation and its review, not for a second
    db.run("UPDATE engine_research_campaigns SET company_budget_usd=%s WHERE id=%s", (spent + Decimal("0.13"), x.cid))
    t = run_image(db, x)
    assert len(gen.prompts) == 1 and [i["passed"] for i in images_of(db, x.did)] == [False]
    assert t["status"] == "completed" and t["result"]["passed"] is False


def test_reviewer_sees_what_each_figure_source_states(db, drafted):
    x = drafted
    brief = {**BRIEF, "before": {**BRIEF["before"], "figure": "3", "label": "Days per quote"},
             "benefits": [{"figure": "", "label": "Less retyping", "icon": "a keyboard", "source": "none"},
                          {"figure": "1", "label": "request form", "icon": "a form", "source": "design"}]}
    x.llm.responses["engine_solution"] = None
    db.run("UPDATE engine_solutions SET proposed_process='One request form feeds the rate table' WHERE opportunity_id=%s", (x.oid,))
    db.run("UPDATE engine_claims SET text='Each quote takes 3 days to prepare' WHERE id IN "
           "(SELECT claim_id FROM engine_opportunity_claims WHERE opportunity_id=%s)", (x.oid,))
    gen = FakeImages()
    with_images(x, gen, brief=brief)
    run_image(db, x)
    review = [c for c in x.llm.calls if c["worker"] == "engine_image_review"][-1]["user"]
    assert 'Approved figures (any other number is unsupported): ["3", "1"]' in review
    assert '"3 Days per quote" (before scene, today\'s state) - source K1: Each quote takes 3 days to prepare' in review
    assert '"1 request form" (benefit tile) - source the proposed process: One request form feeds the rate table' in review
    assert 'Left scene (today): "Days per quote" | Figure, large in a muted tile on the scene: "3"' in gen.prompts[-1]


def test_out_of_credits_stops_the_image_task_instead_of_retrying(monkeypatch):
    """Seen 2026-12-09: OpenRouter answered 402 on every image model and the task retried three times, paying for a
    new brief each time. Out of credits is not transient, so the task stops on the first attempt."""
    from pydantic import SecretStr

    from dentrebair.engine.runtime import image_generator
    from dentrebair.engine.tasks import StopTask
    from dentrebair.integrations.openrouter import images as orimages
    from dentrebair.integrations.openrouter.client import OpenRouterError

    def refuse(self, **kw):
        raise OpenRouterError(status, "Insufficient credits", True)
    monkeypatch.setattr(orimages.ImageClient, "generate", refuse)
    generate = image_generator(SimpleNamespace(openrouter_api_key=SecretStr("test-key")))
    status = 402
    with pytest.raises(StopTask, match="no credits left"):
        generate("draw")
    status = 503
    with pytest.raises(RuntimeError, match="image generation failed"):
        generate("draw")


# ================================================================ the page the image opens (D-060)
LEADS = "https://dentrebair.com/automation/real-estate/whatsapp-lead-follow-up"


def test_clicking_the_image_opens_the_chosen_page(db, policy, drafted):
    """Operator, 2026-12-09: the image opens the dentrebair.com page closest to the prospect's problem, so the owner can
    see it has been solved before. The plan chooses from the listed pages; the email links the whole image."""
    x = drafted
    with_images(x, FakeImages(), brief={**BRIEF, "page": "real-estate/whatsapp-lead-follow-up"})
    run_image(db, x)
    brief_call = [c for c in x.llm.calls if c["worker"] == "engine_image_brief"][-1]["user"]
    assert "Pages the image may open" in brief_call and "real-estate/whatsapp-lead-follow-up: Real estate - WhatsApp" in brief_call
    assert "shipment-document-check: Guide" in brief_call
    assert "automation: All industries" not in brief_call         # the overview matches no problem: never a stand-in link
    assert draft_of(db, x.oid)["image_link"] == LEADS
    w = build(db, policy, x)
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    assert f'<a href="{LEADS}" target="_blank" rel="noopener"><img src="cid:' in payload["html"]
    assert f"How it works: {LEADS}" in payload["text"]


def test_a_page_not_on_the_list_is_never_linked(db, drafted):
    x = drafted
    with_images(x, FakeImages(), brief={**BRIEF, "page": "https://example.com/anything"})
    t = run_image(db, x)
    assert t["status"] != "completed" and "not one of the listed pages" in t["last_error"]
    assert draft_of(db, x.oid)["image_link"] is None and images_of(db, x.did) == []


def test_operator_changes_the_page_like_an_edit(db, drafted):
    x = drafted
    with pytest.raises(dr.DraftError, match="no image to link"):
        set_image_link(db, x.did, "automation", actor="operator")
    with_images(x, FakeImages())
    run_image(db, x)
    first = dr.approve(db, x.rt.cfg, x.did, actor="operator")
    with pytest.raises(dr.DraftError, match="not a listed page"):
        set_image_link(db, x.did, "https://example.com", actor="operator")
    v = set_image_link(db, x.did, "real-estate/whatsapp-lead-follow-up", actor="operator")
    row = draft_of(db, x.oid)
    assert (v, row["version"], row["image_link"]) == (3, 3, LEADS)
    assert row["content_hash"] == dr.draft_hash(row) and dr.active_approval(db, x.did) is None
    assert db.one("SELECT status FROM engine_draft_approvals WHERE id=%s", (first,))["status"] == "invalidated"
    assert db.one("SELECT image_link FROM engine_draft_versions WHERE draft_id=%s AND version=3", (x.did,))["image_link"] == LEADS
    db.run("UPDATE engine_drafts SET status='sent' WHERE id=%s", (x.did,))
    with pytest.raises(dr.DraftError, match="was sent"):                     # a sent email never changes (D-053)
        set_image_link(db, x.did, "automation", actor="operator")


def test_no_matching_page_means_no_link(db, policy, drafted):
    """Operator, 2026-12-09: "when nothing matches the image will have no link"."""
    x = drafted
    with_images(x, FakeImages(), brief={**BRIEF, "page": "none"})
    assert run_image(db, x)["status"] == "completed"
    row = draft_of(db, x.oid)
    assert row["image_sha256"] and row["image_link"] is None and images_of(db, x.did)[0]["link_url"] is None
    assert row["content_hash"] == dr.content_hash(row["recipient"], SUBJECT, BODY_L1, row["image_sha256"])
    w = build(db, policy, x)
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    assert "<a href" not in payload["html"].split("cid:")[0][-200:] and "How it works" not in payload["text"]
    v = set_image_link(db, x.did, "automation", actor="operator")            # the operator may still choose one
    assert draft_of(db, x.oid)["image_link"] == SITE
    set_image_link(db, x.did, "none", actor="operator")                       # and take it off again
    row = draft_of(db, x.oid)
    assert row["image_link"] is None and row["version"] == v + 1 and row["content_hash"] == dr.draft_hash(row)


def test_review_page_shows_the_email_as_it_will_be_sent(db, policy, drafted):
    """Operator, 2026-12-09: the review page showed raw text (no spacing, no clickable link, no signature) and an
    operator note inside the email. It now shows the composed email; notes sit outside it."""
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    x = drafted
    with_images(x, FakeImages(), brief={**BRIEF, "page": "real-estate/whatsapp-lead-follow-up"})
    run_image(db, x)
    dr.edit(db, x.rt.cfg, x.did, subject=SUBJECT, body=BODY_L1 + "\n\nOur guide: https://dentrebair.com/process-review", actor="operator")
    w = build(db, policy, x, approve=False)
    html = TestClient(create_app(w.rt)).get(f"/engine/opportunities/{x.oid}").text
    email = html.split('class="sheet-body sheet-email">', 1)[1].split("</article>", 1)[0]
    row = draft_of(db, x.oid)
    from dentrebair.execution.render import SPACER
    assert email.count(SPACER) >= 3                                                      # spaced paragraphs
    assert '<a href="https://dentrebair.com/process-review">https://dentrebair.com/process-review</a>' in email
    assert f'<a href="{LEADS}" target="_blank" rel="noopener"><img src="/engine/drafts/{x.did}/image/{row["image_id"]}"' in email
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    tail = payload["html"].split("</a></p>", 1)[1].split("</body>", 1)[0]               # after the image: question, signature, footer
    if payload.get("signature_logo"):
        tail = tail.replace(f'src="cid:{payload["signature_logo"]["cid"]}"', 'src="/brand/signature-logo"')
    assert tail.strip() and tail.strip() in email and "unsubscribe" in email             # the same email the send composes
    assert "Clicking the image opens" not in email and "Clicking the image opens" in html  # operator notes stay outside


def test_ai_is_shown_only_when_the_recommended_change_is_ai():
    """Operator, 2026-12-09: a subtle AI touch only where AI is proposed; otherwise the image shows no AI at all."""
    from dentrebair.engine.images import AI_TOUCH, NO_AI, image_prompt
    b = ImageBrief.parse_json(BRIEF)                       # two AUTOMATED steps, one HUMAN
    plain = image_prompt(b, "Synthetic Freight", "freight")
    assert NO_AI in plain and AI_TOUCH not in plain and "small gear icon (the software does it)" in plain
    ai = image_prompt(b, "Synthetic Freight", "freight", ai=True)
    assert NO_AI not in ai and ai.count(AI_TOUCH) == 2 and "person decides or acts" in ai


def test_process_redesign_image_is_drawn_without_ai(db, drafted):
    x = drafted
    gen = with_images(x, FakeImages(), brief={**BRIEF, "turn": [{**t, "kind": "HUMAN"} for t in BRIEF["turn"]]})
    db.run("UPDATE engine_solutions SET recommended='process_redesign' WHERE opportunity_id=%s", (x.oid,))
    x.llm.responses["engine_solution"] = None
    run_image(db, x)
    from dentrebair.engine.images import NO_AI
    assert NO_AI in gen.prompts[-1]
