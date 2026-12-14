"""The LinkedIn DM and the email are approved, rejected and regenerated separately (operator, 2026-12-11).

The tick on the LinkedIn DM approves only the note and first message; the tick on the email approves only the email.
Rejecting one part records the reason, stops that channel until a new version is approved, and gives the reason to the
model when the part is regenerated. Rejecting the prospect stops both channels; the contact stays on record.

Synthetic fixtures only; ReachHunt is a fake and the mailbox is `FakeTransport`.
"""
from __future__ import annotations

import datetime as dt

import pytest

from dentrebair.engine import drafts as dr
from dentrebair.engine.email_lookup import run_lookups
from dentrebair.engine.linkedin_texts import queue_texts
from tests.test_engine_linkedin import ActivityClient, chosen  # noqa: F401
from tests.test_engine_linkedin_send import MONDAY_10_DUBAI, SARA_EMAIL, build, go, invited, li, written  # noqa: F401
from tests.test_engine_linkedin_texts import NOTE, give_recipient, planned, run_texts, texts  # noqa: F401
from tests.test_engine_outreach import draft_of, outreach  # noqa: F401
from tests.test_engine_playbooks import work  # noqa: F401
from tests.test_engine_research import make  # noqa: F401

pytestmark = pytest.mark.critical


def test_the_email_hash_of_a_draft_without_linkedin_texts_is_the_old_hash(db, outreach):
    d = draft_of(db, outreach().oid)
    assert d["linkedin_note"] is None and dr.email_hash(d) == dr.draft_hash(d) == d["content_hash"]


def test_rejecting_the_linkedin_dm_keeps_the_email_approval(db, written):
    x = written
    give_recipient(db, x)
    dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    dr.reject_part(db, x.rt.cfg, x.did, "linkedin", actor="operator", reason="too formal")
    d = draft_of(db, x.oid)
    assert d["linkedin_rejected_reason"] == "too formal" and dr.active_approval(db, x.did, "linkedin") is None
    assert d["status"] == "approved" and dr.active_approval(db, x.did) is not None
    with pytest.raises(dr.DraftError, match="you rejected these LinkedIn texts"):
        dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")


def test_rejecting_the_email_keeps_the_linkedin_approval(db, written):
    x = written
    give_recipient(db, x)
    dr.approve(db, x.rt.cfg, x.did, actor="operator", part="linkedin")
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    dr.reject_part(db, x.rt.cfg, x.did, "email", actor="operator", reason="the subject is vague")
    d = draft_of(db, x.oid)
    assert d["email_rejected_reason"] == "the subject is vague" and d["status"] == "ready"
    assert dr.active_approval(db, x.did) is None and dr.active_approval(db, x.did, "linkedin") is not None
    with pytest.raises(dr.DraftError):
        dr.approve(db, x.rt.cfg, x.did, actor="operator")
    dr.edit(db, x.rt.cfg, x.did, subject=d["subject"] + " again", body=d["body"], actor="operator")
    after = draft_of(db, x.oid)
    assert after["email_rejected_reason"] is None and after["linkedin_rejected_reason"] is None
    assert dr.active_approval(db, x.did, "linkedin") is not None          # the LinkedIn texts did not change
    dr.approve(db, x.rt.cfg, x.did, actor="operator")
    assert draft_of(db, x.oid)["status"] == "approved"


def test_regenerating_the_linkedin_dm_gives_the_model_the_reason(db, written):
    x = written
    dr.reject_part(db, x.rt.cfg, x.did, "linkedin", actor="operator", reason="mention their quoting form")
    seen = []
    inner = texts(note=NOTE.replace("Hi Sara", "Hello Sara"))

    def fn(user):
        seen.append(user)
        return inner(user)
    x.llm.responses["engine_linkedin"] = fn
    assert queue_texts(db, x.did, actor="operator", again=True)["queued"] is True
    run_texts(db, x)
    d = draft_of(db, x.oid)
    assert any("mention their quoting form" in u for u in seen)
    assert d["linkedin_note"].startswith("Hello Sara") and d["linkedin_rejected_reason"] is None


def test_rejecting_the_prospect_withdraws_the_linkedin_outreach(db, written):
    x = written
    dr.reject(db, x.did, actor="operator", reason="not a fit")
    assert draft_of(db, x.oid)["status"] == "rejected" and li(db, x.oid)["state"] == "withdrawn"
    assert db.one("SELECT count(*) AS n FROM engine_contacts WHERE id=%s", (li(db, x.oid)["contact_id"],))["n"] == 1


def test_the_request_goes_with_only_the_linkedin_dm_approved(db, policy, written):
    w = build(db, policy, written, approve=False)
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator", part="linkedin")
    invited(w)
    assert [c for c in w.rh.client.calls if c[0] == "start_campaign"]
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=24))
    assert li(db, w.x.oid)["state"] == "emailing"
    w.rh.client.lead_row.update(foundEmail=SARA_EMAIL, emailStatus="valid")
    run_lookups(db, w.x.rt.cfg, w.rh)
    run_lookups(db, w.x.rt.cfg, w.rh)
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=24, minutes=10))
    r = li(db, w.x.oid)
    assert draft_of(db, w.x.oid)["recipient"] == SARA_EMAIL and w.t.calls == []      # the email waits for its own tick
    assert r["state"] == "emailing" and "your approval of the email" in r["waiting_for"]
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator")
    go(w, MONDAY_10_DUBAI + dt.timedelta(hours=24, minutes=20))
    assert len(w.t.calls) == 1 and li(db, w.x.oid)["state"] == "emailed"


def test_nothing_goes_to_linkedin_with_only_the_email_approved(db, policy, written):
    w = build(db, policy, written, approve=False)
    dr.approve(db, w.x.rt.cfg, w.x.did, actor="operator")
    go(w, MONDAY_10_DUBAI)
    assert not w.rh.client.campaigns and "your approval of the LinkedIn note" in li(db, w.x.oid)["waiting_for"]
