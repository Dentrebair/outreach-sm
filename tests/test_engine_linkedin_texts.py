"""D-063 (L2): the LinkedIn connection note and first message.

Written for a buyer on the LinkedIn route, checked with the email's content rules plus their own limits, and approved
with the email: one version, one approval, one hash.

People, companies and texts are synthetic fixtures; the model and ReachHunt are fakes and nothing external is called.
"""
from __future__ import annotations

import re

import pytest

from dentrebair.engine import drafts as dr
from dentrebair.engine.enums import Readiness
from dentrebair.engine.linkedin import run_checks
from dentrebair.engine.linkedin_texts import KIND, check_linkedin, queue_texts
from tests.test_engine_email_lookup import SARA_ONLY
from tests.test_engine_linkedin import chosen, rh_with  # noqa: F401
from tests.test_engine_outreach import DOMAIN, FakeVerifier, ctx, draft_of, outreach  # noqa: F401
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401

pytestmark = pytest.mark.critical

NOTE = "Hi Sara, I noticed your team prepares each quote manually. I help small firms with quoting work and would like to connect."
MESSAGE = ("Thanks for connecting, Sara.\n\nYour site says each quote is prepared manually. Capturing requests in one form "
           "and pricing them from a rate table could let you reply the same day.\n\nWould that match how quoting works for you?")


def texts(*, note=NOTE, message=MESSAGE, claims=("K1",), echo=None):
    def fn(user):
        did = re.search(r"^draft_id: (\S+)$", user, re.M).group(1)
        return {"draft_id": echo or did, "note": note, "message": message, "claims": list(claims)}
    return fn


def run_texts(db, x):
    """Run queued tasks (the LinkedIn texts among them) until the queue is empty."""
    seen = []
    while (t := work(db, x.rt)) is not None:
        seen.append(t)
    return seen


@pytest.fixture
def planned(db, chosen):
    """Sara confirmed for LinkedIn after her email draft was written: the texts are queued then."""
    chosen.llm.responses["engine_linkedin"] = texts()
    rh = rh_with()
    run_checks(db, chosen.rt.cfg, rh)
    stats = run_checks(db, chosen.rt.cfg, rh)
    assert stats["linkedin"] == 1 and stats["texts_queued"] == 1
    chosen.did = str(draft_of(db, chosen.oid)["id"])
    return chosen


def give_recipient(db, x):
    dr.set_recipient(db, x.rt.cfg, x.did, email=f"sara.haddad@{DOMAIN}", actor="operator")


# ---------------------------------------------------------------- writing
def test_the_route_decision_queues_the_texts_and_the_worker_writes_them(db, planned):
    x = planned
    before = draft_of(db, x.oid)
    tasks = run_texts(db, x)
    assert [t["kind"] for t in tasks] == [KIND] and tasks[0]["status"] == "completed"
    d = draft_of(db, x.oid)
    assert (d["linkedin_note"], d["linkedin_message"]) == (NOTE, MESSAGE)
    assert d["version"] == before["version"] + 1 and d["status"] == "ready"
    assert [c["label"] for c in d["linkedin_claims"]] == ["K1"]
    assert d["content_hash"] == dr.draft_hash(d) != before["content_hash"]
    v = db.one("SELECT * FROM engine_draft_versions WHERE draft_id=%s AND version=%s", (x.did, d["version"]))
    assert (v["linkedin_note"], v["linkedin_message"]) == (NOTE, MESSAGE)
    assert queue_texts(db, x.did)["queued"] is False                         # once per draft unless asked again


def test_a_draft_written_after_the_route_was_decided_gets_its_texts(db, outreach):
    x = outreach(email=FakeVerifier(find_status="INVALID"), people=SARA_ONLY, linkedin=True, until="buyer")
    x.llm.responses["engine_linkedin"] = texts()
    rh = rh_with()
    run_checks(db, x.rt.cfg, rh)
    stats = run_checks(db, x.rt.cfg, rh)
    assert stats["linkedin"] == 1 and "texts_queued" not in stats            # no draft yet
    kinds = [t["kind"] for t in run_texts(db, x)]
    assert kinds.index("draft") < kinds.index(KIND)
    assert draft_of(db, x.oid)["linkedin_note"] == NOTE


def test_an_email_only_buyer_gets_no_texts(db, chosen):
    run_checks(db, chosen.rt.cfg, rh_with(active=()))
    did = str(draft_of(db, chosen.oid)["id"])
    assert queue_texts(db, did) == {"queued": False, "reason": "the buyer is not on the LinkedIn route"}
    assert draft_of(db, chosen.oid)["linkedin_note"] is None


def test_model_texts_that_break_a_rule_are_not_stored(db, planned):
    x = planned
    x.llm.responses["engine_linkedin"] = texts(note="Hi Sara, see https://dentrebair.com/quotes and connect?")
    tasks = run_texts(db, x)
    assert tasks[0]["status"] != "completed" and draft_of(db, x.oid)["linkedin_note"] is None


# ---------------------------------------------------------------- checks
def test_linkedin_checks(chosen):
    cfg, c = chosen.rt.cfg, ctx()
    ok_msg = "Thanks for connecting.\n\nCustomers wait 3 days for a quote. Could that be faster?"
    assert check_linkedin("Hi Sara, customers wait 3 days for a quote; I would like to connect.", ok_msg, ["K1"], c, cfg) == []
    found = check_linkedin("x" * 301, ok_msg, ["K1"], c, cfg)
    assert any("301 characters; the limit is 300" in p for p in found)
    found = check_linkedin("See https://example.com/a now", ok_msg, ["K1"], c, cfg)
    assert any(p.startswith("LinkedIn note: links to") and "no links are allowed" in p for p in found)
    found = check_linkedin("Hi Sara, we save 40% of quote time.", ok_msg, ["K1"], c, cfg)
    assert any(p.startswith("LinkedIn note: numbers not found") for p in found)
    found = check_linkedin("Hi Sara, quotes take time.", "word " * 81, ["K1"], c, cfg)
    assert any("LinkedIn message: 81 words; the limit is 80" in p for p in found)
    found = check_linkedin("Hi Sara, quotes take time.", "It is urgent to fix quoting.", ["K1"], c, cfg)
    assert any("LinkedIn message: urgency language" in p for p in found)
    found = check_linkedin("Hi Sara, quotes take time.", "Quotes take time.", ["K1"], ctx(readiness=Readiness.L1), cfg)
    assert any("must put the opportunity as a question" in p for p in found)
    assert check_linkedin("Hi Sara, quotes.", ok_msg, ["K9"], c, cfg)
    assert check_linkedin("", ok_msg, ["K1"], c, cfg) == ["the LinkedIn note and first message are both needed"]


# ---------------------------------------------------------------- separate approvals (LinkedIn DM, email)
def test_the_linkedin_dm_cannot_be_approved_before_its_texts_exist(db, planned):
    x = planned
    give_recipient(db, x)
    with pytest.raises(dr.DraftError, match="not written yet"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")                 # the email has its own approval
    assert draft_of(db, x.oid)["status"] == "approved" and dr.active_approval(db, x.did, "linkedin") is None
    run_texts(db, x)
    dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
    d = draft_of(db, x.oid)
    assert dr.active_approval(db, x.did, "linkedin")["content_hash"] == dr.linkedin_hash(d)
    assert dr.active_approval(db, x.did)["content_hash"] == dr.email_hash(d)


def test_editing_a_linkedin_text_voids_only_the_linkedin_approval(db, planned):
    x = planned
    run_texts(db, x)
    give_recipient(db, x)
    dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    d = draft_of(db, x.oid)
    res = dr.edit(db, x.rt.cfg, x.did, subject=d["subject"], body=d["body"], actor="operator",
                  linkedin_note=NOTE.replace("would like", "would be glad"))
    after = draft_of(db, x.oid)
    assert res["version"] == d["version"] + 1 and dr.active_approval(db, x.did, "linkedin") is None
    assert after["status"] == "approved" and dr.active_approval(db, x.did)["content_hash"] == dr.email_hash(after)
    assert after["linkedin_note"].endswith("would be glad to connect.") and after["linkedin_message"] == MESSAGE
    assert after["content_hash"] == dr.draft_hash(after) != d["content_hash"]


def test_an_email_edit_keeps_the_linkedin_texts(db, planned):
    x = planned
    run_texts(db, x)
    d = draft_of(db, x.oid)
    dr.edit(db, x.rt.cfg, x.did, subject=d["subject"] + " (v2)", body=d["body"], actor="operator")
    after = draft_of(db, x.oid)
    assert (after["linkedin_note"], after["linkedin_message"]) == (NOTE, MESSAGE)


def test_an_edited_note_over_the_limit_blocks_the_linkedin_dm(db, planned):
    x = planned
    run_texts(db, x)
    give_recipient(db, x)
    d = draft_of(db, x.oid)
    dr.edit(db, x.rt.cfg, x.did, subject=d["subject"], body=d["body"], actor="operator", linkedin_note="y" * 320)
    after = draft_of(db, x.oid)
    assert any("320 characters" in p for p in dr.problems(db, x.rt.cfg, after, part="linkedin"))
    with pytest.raises(dr.DraftError, match="320 characters"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")


def test_the_hash_of_a_draft_without_linkedin_texts_is_unchanged():
    assert dr.content_hash("a@b.example", "s", "b") == dr.content_hash("a@b.example", "s", "b", linkedin=(None, None))
    assert dr.content_hash("a@b.example", "s", "b") != dr.content_hash("a@b.example", "s", "b", linkedin=("n", "m"))


def test_asking_again_writes_fresh_texts_as_a_new_version(db, planned):
    x = planned
    run_texts(db, x)
    v = draft_of(db, x.oid)["version"]
    x.llm.responses["engine_linkedin"] = texts(note=NOTE.replace("Hi Sara", "Hello Sara"))
    assert queue_texts(db, x.did, actor="operator", again=True)["queued"] is True
    run_texts(db, x)
    d = draft_of(db, x.oid)
    assert d["version"] == v + 1 and d["linkedin_note"].startswith("Hello Sara")


# ---------------------------------------------------------------- the review page
def test_the_review_page_shows_and_edits_the_linkedin_texts(db, policy, planned):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    from tests.test_engine_sending import build
    x = planned
    run_texts(db, x)
    w = build(db, policy, x, approve=False)
    client = TestClient(create_app(w.rt))
    page = client.get(f"/engine/opportunities/{x.oid}").text
    assert f"Connection note <span class=\"muted\">({len(NOTE)} of 300 characters)</span>" in page
    assert "First message, once they accept" in page and 'aria-label="Send the connection request with this note now"' in page
    assert 'aria-label="Regenerate the LinkedIn DM"' in page and "Why reject this LinkedIn DM?" in page
    editing = client.get(f"/engine/opportunities/{x.oid}?edit=linkedin").text
    assert 'name="li_note"' in editing and 'name="li_message"' in editing
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    d = draft_of(db, x.oid)
    r = client.post(f"/engine/drafts/{x.did}/action", follow_redirects=False,
                    data={"csrf": csrf, "action": "edit", "subject": d["subject"], "body": d["body"],
                          "li_note": "Hi Sara, I noticed quotes are prepared manually; I would like to connect.",
                          "li_message": MESSAGE})
    assert r.status_code == 303
    after = draft_of(db, x.oid)
    assert after["linkedin_note"].startswith("Hi Sara, I noticed quotes") and after["version"] == d["version"] + 1
    client.app.state.engine = x.rt                      # the test model, never a real one
    x.llm.responses["engine_linkedin"] = texts(note=NOTE.replace("Hi Sara", "Hello Sara"))
    v = draft_of(db, x.oid)["version"]
    r = client.post(f"/engine/drafts/{x.did}/action", data={"csrf": csrf, "action": "regenerate", "part": "linkedin"},
                    follow_redirects=False)
    assert r.status_code == 303                          # written at once: nothing is left waiting for a worker
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE kind=%s AND status='queued'", (KIND,))["n"] == 0
    d = draft_of(db, x.oid)
    assert d["version"] == v + 1 and d["linkedin_note"].startswith("Hello Sara")
