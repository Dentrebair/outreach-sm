"""The image tick box (operator, 2026-12-10): an email goes with its workflow image only when the operator ticks it,
and every email's signature links to dentrebair.com. Fakes only; nothing is generated or sent anywhere."""
from __future__ import annotations

import pytest

from dentrebair.engine import drafts as dr
from tests.test_engine_images import BRIEF, FakeImages, run_image, with_images
from tests.test_engine_outreach import draft_of, drafted, outreach, work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401
from tests.test_engine_sending import build

pytestmark = pytest.mark.critical

LEADS = "https://dentrebair.com/automation/real-estate/whatsapp-lead-follow-up"


def test_a_new_draft_starts_unticked_and_approves_without_an_image(db, drafted):
    x = drafted
    d = draft_of(db, x.oid)
    assert d["include_image"] is False and d["image_id"] is None
    assert db.one("SELECT 1 AS x FROM engine_research_tasks WHERE kind='image'") is None     # nothing made, nothing paid
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    assert draft_of(db, x.oid)["status"] == "approved"


def test_an_image_made_while_unticked_stays_out_of_the_email(db, policy, drafted):
    x = drafted
    before = draft_of(db, x.oid)
    with_images(x, FakeImages(), brief={**BRIEF, "page": "real-estate/whatsapp-lead-follow-up"})
    run_image(db, x)
    d = draft_of(db, x.oid)
    assert d["image_id"] is not None and d["version"] == before["version"] and d["content_hash"] == before["content_hash"]
    w = build(db, policy, x)
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    assert "image" not in payload and "<img" not in payload["html"].split("dentrebair.com</a>")[0] and LEADS not in payload["html"]


def test_ticking_adds_the_image_as_a_new_version_and_voids_the_approval(db, policy, drafted):
    x = drafted
    with_images(x, FakeImages(), brief={**BRIEF, "page": "real-estate/whatsapp-lead-follow-up"})
    run_image(db, x)
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    v = draft_of(db, x.oid)["version"]
    res = dr.set_include_image(db, x.rt.cfg, x.did, True, actor="operator")
    d = draft_of(db, x.oid)
    assert res["changed"] and d["version"] == v + 1 and d["status"] == "ready" and dr.draft_hash(d) == d["content_hash"]
    w = build(db, policy, x)
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    assert payload["image"]["sha256"] == d["image_sha256"] and f'<a href="{LEADS}"' in payload["html"]
    dr.set_include_image(db, x.rt.cfg, x.did, False, actor="operator")             # and back: the image leaves the email
    payload, _ = w.s.compose(w.s._draft(x.did), w.s.mailbox_for(w.s._draft(x.did)))
    assert "image" not in payload and draft_of(db, x.oid)["version"] == v + 2


def test_ticked_without_an_image_waits_for_one(db, drafted):
    x = drafted
    res = dr.set_include_image(db, x.rt.cfg, x.did, True, actor="operator")
    assert res["needs_image"] is True and draft_of(db, x.oid)["include_image"] is True
    with pytest.raises(dr.DraftError, match="image box is ticked"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    with_images(x, FakeImages())
    run_image(db, x)
    d = draft_of(db, x.oid)
    assert d["include_image"] and d["image_id"] is not None and dr.image_problem(x.rt.cfg, d) is None
    dr.approve(db, x.rt.cfg, x.did, actor="operator")


def test_the_tick_box_on_the_review_page_queues_the_image(db, policy, drafted):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    x = drafted
    w = build(db, policy, x, approve=False)
    client = TestClient(create_app(w.rt))
    page = client.get(f"/engine/opportunities/{x.oid}").text
    assert 'name="include" value="1"> Send the workflow image with this email' in page          # unticked
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post(f"/engine/drafts/{x.did}/action", data={"csrf": csrf, "action": "include_image", "include": "1"},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    assert draft_of(db, x.oid)["include_image"] is True
    assert db.one("SELECT 1 AS x FROM engine_research_tasks WHERE kind='image' AND scope->>'draft_id'=%s", (x.did,))
    assert 'value="1" checked> Send the workflow image' in client.get(f"/engine/opportunities/{x.oid}").text


def test_every_email_signature_links_to_the_website(db, policy, drafted):
    w = build(db, policy, drafted)
    payload, _ = w.s.compose(w.s._draft(drafted.did), w.s.mailbox_for(w.s._draft(drafted.did)))
    assert '<a href="https://dentrebair.com/">dentrebair.com</a>' in payload["html"]
    assert "dentrebair.com (https://dentrebair.com/)" in payload["text"]
