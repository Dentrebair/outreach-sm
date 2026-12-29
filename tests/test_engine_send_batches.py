"""D-135: Send selected as a batch the worker finishes, with a progress ring.

The click approves the version on the operator's screen; an email with no address is approved too (the text is bound),
the worker runs Find email for it, and sends it once an address is attached under D-063's rule. When every search ends
without one, the item says so. The list page shows sent / total and one line per company.

Synthetic fixtures; ReachHunt a fake, the mailbox `FakeTransport`, the lookup scripted.
"""
from __future__ import annotations

from urllib.parse import unquote

import pytest

from dentrebair.engine import drafts as dr
from dentrebair.engine import send_batches as sb
from tests.engine_kit import DOMAIN, draft_of, outreach, work  # noqa: F401
from tests.test_engine_linkedin import ActivityClient, chosen  # noqa: F401
from tests.test_engine_linkedin_send import build, li, written  # noqa: F401
from tests.test_engine_linkedin_texts import planned  # noqa: F401
from tests.test_engine_review_actions import page

pytestmark = pytest.mark.critical


def email_only(db, w):
    """Sara off the LinkedIn route (as linkedin.py leaves someone not active there): her email does not wait for LinkedIn.
    D-138: was state 'emailing', which only follows a LinkedIn request, so the board now counts it as sent and the
    company leaves Ranked opportunities."""
    db.run("UPDATE engine_linkedin_outreach SET route='email', state='email_only' WHERE opportunity_id=%s", (w.x.oid,))


def click(w, channels, *, monkeypatch, seen=None):
    monkeypatch.setattr("dentrebair.cli.wake_worker", lambda: None)
    client, _, csrf = page(w)
    d = w.db.one("SELECT campaign_id, company_id FROM engine_drafts WHERE id=%s", (w.x.did,))
    cid, co = d["campaign_id"], d["company_id"]
    html = client.get(f"/engine?campaign={cid}").text
    seen = seen or html.split(f'name="seen_{co}" value="', 1)[1].split('"', 1)[0]
    r = client.post(f"/engine/campaigns/{cid}/send", follow_redirects=False,
                    data={"csrf": csrf, "companies": str(co), "channels": channels, f"seen_{co}": seen})
    return client, cid, unquote(r.headers["location"])


def sender_of(w):
    def send(draft_id):
        p = w.s.preview(draft_id)
        rep = w.s.send(draft_id, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, actor=sb.ACTOR)
        assert rep.status in ("SENT", "DRY_RUN_RECORDED"), rep.detail
        return {"SENT": "sent", "DRY_RUN_RECORDED": "dry_run"}[rep.status]
    return send


def finds(w, email):
    """A lookup that finds `email`, rated valid, and attaches it the way ReachHunt's would."""
    calls = []

    def lookup(opportunity_id, contact_id):
        calls.append(contact_id)
        em = w.db.one("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider) "
                      "VALUES (%s,%s,'VALID','reachhunt','reachhunt') RETURNING id", (contact_id, email))
        dr.use_found_email(w.db, w.x.rt.cfg, opportunity_id, contact_id, str(em["id"]), email, actor="test")
        return {"found": True}
    return lookup, calls


def test_send_selected_finds_the_missing_address_then_sends_the_email(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    assert draft_of(db, w.x.oid)["recipient"] is None
    client, cid, note = click(w, ["email"], monkeypatch=monkeypatch)
    assert "1 sending" in note and "refused=0" in note
    assert dr.active_approval(db, w.x.did) is not None and draft_of(db, w.x.oid)["recipient_bound"] is False
    p = sb.progress(db, cid)
    assert (p["total"], p["sent"], p["counts"]["finding"], p["finished"]) == (1, 0, 1, False)
    assert (p["phase"], p["done"], p["of"], p["headline"]) == ("sending", 0, 1, "Sending: 0 of 1 sent")   # D-137
    html = client.get(f"/engine?campaign={cid}").text
    assert 'aria-label="Sending: 0 of 1 sent"' in html and ">Finding address<" in html
    assert 'id="live-send" data-live="3"' in html and "<details class=\"send-each\">" in html    # D-138: updates in place, closed

    lookup, calls = finds(w, f"sara.haddad@{DOMAIN}")
    first = sb.run(db, sender_of(w), lookup, fullenrich_on=False)       # found: sent on the same pass
    assert calls and first["looking"] == 1 and first["sent"] == 1
    assert draft_of(db, w.x.oid)["recipient"] == f"sara.haddad@{DOMAIN}"
    second = sb.run(db, sender_of(w), lookup, fullenrich_on=False)
    assert second["sent"] == 0 and len(calls) == 1                      # looked up once, sent once
    assert [o["status"] for o in db.all("SELECT status FROM outbox WHERE engine_draft_id=%s", (w.x.did,))] == ["DRY_RUN_RECORDED"]
    p = sb.progress(db, cid)
    assert (p["sent"], p["total"], p["percent"], p["finished"]) == (1, 1, 100, True)
    html = client.get(f"/engine?campaign={cid}").text
    assert "All 1 sent" in html and 'aria-label="All 1 sent"' in html and "data-busy" not in html


def test_an_address_off_the_company_domain_is_never_used(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    _, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    lookup, _ = finds(w, "sara@gmail.com")
    sb.run(db, sender_of(w), lookup, fullenrich_on=False)
    assert draft_of(db, w.x.oid)["recipient"] is None and not db.all("SELECT 1 FROM outbox WHERE engine_draft_id=%s", (w.x.did,))


def test_when_every_search_ends_without_an_address_it_says_so(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    _, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    contact = str(draft_of(db, w.x.oid)["contact_id"])

    def nothing(opportunity_id, contact_id):
        db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, provider, status, reason, detail) "
               "VALUES (%s,%s,'reachhunt','not_found','Find email pressed','no LinkedIn member matched') "
               "ON CONFLICT (contact_id, provider) DO UPDATE SET status='not_found'", (contact_id, opportunity_id))
        return {}
    sb.run(db, sender_of(w), nothing, fullenrich_on=False)
    assert sb.progress(db, cid)["counts"]["failed"] == 0                   # searched once; the result is read next pass
    sb.run(db, sender_of(w), nothing, fullenrich_on=False)
    p = sb.progress(db, cid)
    assert (p["counts"]["failed"], p["finished"]) == (1, True)
    assert "no LinkedIn member matched" in p["items"][0]["detail"] and contact


def test_fullenrich_gets_its_turn_before_giving_up(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    _, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    turns = []

    def ended(opportunity_id, contact_id):
        provider = "reachhunt" if not turns else "fullenrich"
        turns.append(provider)
        db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, provider, status, reason) "
               "VALUES (%s,%s,%s,'not_found','Find email pressed')", (contact_id, opportunity_id, provider))
        return {}
    for _ in range(4):
        sb.run(db, sender_of(w), ended, fullenrich_on=True)
    assert turns == ["reachhunt", "fullenrich"] and sb.progress(db, cid)["counts"]["failed"] == 1


def test_an_email_waiting_for_linkedin_is_queued_and_the_request_counted(db, policy, written, monkeypatch):
    w = build(db, policy, written, approve=False)
    _, cid, note = click(w, ["linkedin", "email"], monkeypatch=monkeypatch)
    assert "refused=0" in note
    items = {i["channel"]: i for i in db.all("SELECT * FROM engine_send_batch_items")}
    assert items["email"]["outcome"] == "queued" and items["linkedin"]["outcome"] is None
    p = sb.progress(db, cid)
    assert (p["counts"]["waiting"], p["counts"]["sent"], p["total"]) == (1, 1, 2)       # the request went
    assert li(db, w.x.oid)["state"] != "planned"


def test_a_draft_changed_after_the_page_loaded_is_listed_as_not_sent(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    client, cid, note = click(w, ["email"], monkeypatch=monkeypatch, seen="0" * 64)
    assert "1 not sent" in note and dr.active_approval(db, w.x.did) is None
    p = sb.progress(db, cid)
    assert p["counts"]["failed"] == 1 and "changed since you opened it" in p["items"][0]["detail"]
    html = client.get(f"/engine?campaign={cid}").text
    assert "Finished: 0 sent, 1 not sent" in html and "Not sent" in html          # D-146: was "0 of 1 sent"
    assert (p["percent"], p["fail_percent"]) == (0, 100) and 'data-bar="send-failed" style="--s: 0.0000; --f: 1.0000"' in html  # D-150: the bar is full, in red
    csrf = html.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    client.post(f"/engine/campaigns/{cid}/send-progress/dismiss", data={"csrf": csrf, "batch": p["id"]})
    assert sb.progress(db, cid) is None and client.get(f"/engine/campaigns/{cid}/send-progress").json() == {"batch": None}


def test_an_email_goes_as_soon_as_its_address_is_found(db, policy, written, monkeypatch):
    """D-137: while its search runs the email waits; the pass its address arrives, it is sent (no waiting for others)."""
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    _, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    sent = []

    def send(draft_id):
        sent.append(draft_id)
        return sender_of(w)(draft_id)

    def slow(opportunity_id, contact_id):                                 # ReachHunt takes the lead and keeps looking
        db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, status, reason) VALUES (%s,%s,'finding','test')",
               (contact_id, opportunity_id))
        return {"found": False}
    out = sb.run(db, send, slow, fullenrich_on=False)
    assert out["looking"] == 1 and not sent
    p = sb.progress(db, cid)
    assert (p["phase"], p["title"], p["counts"]["finding"]) == ("sending", "Sending each email as its address is found", 1)
    assert not sb.run(db, send, slow, fullenrich_on=False)["sent"] and not sent      # no address yet: nothing to send

    contact = draft_of(db, w.x.oid)["contact_id"]                         # the search finishes with a valid address
    db.run("UPDATE engine_email_lookups SET status='found' WHERE contact_id=%s", (contact,))
    em = db.one("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider) "
                "VALUES (%s,%s,'VALID','reachhunt','reachhunt') RETURNING id", (contact, f"sara.haddad@{DOMAIN}"))
    dr.use_found_email(db, w.x.rt.cfg, str(w.x.oid), str(contact), str(em["id"]), f"sara.haddad@{DOMAIN}", actor="test")
    assert sb.run(db, send, slow, fullenrich_on=False)["sent"] == 1 and len(sent) == 1
    p = sb.progress(db, cid)
    assert (p["phase"], p["done"], p["of"], p["finished"]) == ("done", 1, 1, True)


def test_one_companys_find_email_error_never_stops_the_batch(db, policy, written, monkeypatch):
    """D-136: Find email raising (as the published-address bug did) marks that company not sent with the reason; the
    batch goes on, and the panel shows a title without the ring's count, a step line and points."""
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    client, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    p = sb.progress(db, cid)
    assert (p["title"], p["step"], p["points"]) == ("Sending each email as its address is found", None,
                                                    ["1 still searching for an address (up to an hour each)"])
    html = client.get(f"/engine?campaign={cid}").text
    assert "Show each company (1)" in html and "Enriching emails" not in html.split('aria-label="')[0]

    def broken(opportunity_id, contact_id):
        raise AttributeError("'types.SimpleNamespace' object has no attribute 'anchor'")
    out = sb.run(db, sender_of(w), broken, fullenrich_on=False)
    assert out["refused"] == 1
    p = sb.progress(db, cid)
    assert p["finished"] and p["counts"]["failed"] == 1 and p["items"][0]["detail"].startswith("Find email failed")


def test_find_email_works_for_a_contact_with_a_published_address(db, policy, written):
    """D-136: retry_pending read person.anchor, which it never loaded, whenever a published address existed."""
    from dentrebair.engine.email_lookup import retry_pending
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    contact = draft_of(db, w.x.oid)["contact_id"]
    db.run("UPDATE engine_opportunities SET contact_pending=true WHERE id=%s", (w.x.oid,))
    db.run("DELETE FROM engine_contact_emails WHERE contact_id=%s", (contact,))
    db.run("DELETE FROM engine_email_lookups WHERE contact_id=%s", (contact,))
    db.run("INSERT INTO engine_contact_emails(contact_id, email, status, source) VALUES (%s,%s,'UNKNOWN','published')",
           (contact, f"sara.haddad@{DOMAIN}"))
    out = retry_pending(db, w.x.rt.cfg, None, reachhunt=False, contact_id=str(contact), actor="test")
    assert len(out) == 1 and out[0]["email"] == "NOT_VERIFIED"


def test_send_releases_a_held_search_and_moves_on_after_an_hour(db, policy, written, monkeypatch):
    """D-137: a ReachHunt search queued before Send and held for LinkedIn's turn is released by Send; a search still open
    an hour after Send is closed, so the next finder gets its turn or the company is listed as not sent."""
    import datetime as dt
    from dentrebair.engine.email_lookup import ASKED
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    contact = draft_of(db, w.x.oid)["contact_id"]
    db.run("INSERT INTO engine_email_lookups(contact_id, opportunity_id, provider, status, reason) "
           "VALUES (%s,%s,'reachhunt','queued','LinkedIn has its turn first')", (contact, w.x.oid))
    _, cid, _ = click(w, ["email"], monkeypatch=monkeypatch)
    never = lambda o, c: {"found": False}                                  # noqa: E731
    now = dt.datetime.now(dt.timezone.utc)
    assert sb.run(db, sender_of(w), never, fullenrich_on=False, now=now)["looking"] == 1
    held = db.one("SELECT status, reason FROM engine_email_lookups WHERE contact_id=%s", (contact,))
    assert held["status"] == "queued" and held["reason"].startswith(ASKED)  # Send is the go-ahead: the worker runs it now
    db.run("UPDATE engine_email_lookups SET status='finding', started_at=%s WHERE contact_id=%s", (now, contact))
    assert sb.run(db, sender_of(w), never, fullenrich_on=False, now=now + dt.timedelta(minutes=50))["looking"] == 1
    later = now + dt.timedelta(minutes=70)                                 # over the hour: closed, one more try, then given up
    sb.run(db, sender_of(w), never, fullenrich_on=False, now=later)
    assert db.one("SELECT status FROM engine_email_lookups WHERE contact_id=%s", (contact,))["status"] == "failed"
    sb.run(db, sender_of(w), never, fullenrich_on=False, now=later)
    p = sb.progress(db, cid)
    assert p["finished"] and p["counts"]["failed"] == 1 and "no answer within 60 minutes" in p["items"][0]["detail"]


# ---------------------------------------------------------------- D-140: nothing redone; one tick for the countries
def test_sending_again_lists_what_was_already_done_and_redoes_nothing(db, policy, written, monkeypatch):
    w = build(db, policy, written, approve=False)
    monkeypatch.setattr("dentrebair.cli.wake_worker", lambda: None)
    client, _, csrf = page(w)
    d = db.one("SELECT campaign_id, company_id FROM engine_drafts WHERE id=%s", (w.x.did,))
    cid, co = d["campaign_id"], d["company_id"]
    seen = client.get(f"/engine?campaign={cid}").text.split(f'name="seen_{co}" value="', 1)[1].split('"', 1)[0]
    form = {"csrf": csrf, "companies": str(co), "channels": ["linkedin", "email"], f"seen_{co}": seen}
    client.post(f"/engine/campaigns/{cid}/send", data=form, follow_redirects=False)
    tasks = db.one("SELECT count(*) AS n FROM engine_research_tasks")["n"]
    state = li(db, w.x.oid)["state"]
    r = client.post(f"/engine/campaigns/{cid}/send", data=form, follow_redirects=False)
    note = unquote(r.headers["location"])
    assert "2 already done earlier, nothing redone" in note and " sending" not in note, note
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks")["n"] == tasks and li(db, w.x.oid)["state"] == state
    p = sb.progress(db, cid)
    assert (p["counts"]["earlier"], p["total"], p["headline"]) == (2, 0, "Nothing new to send")
    details = {i["channel"]: i["detail"] for i in p["items"]}
    assert details["email"].startswith("already on its way from your Send")
    assert "request" in details["linkedin"]
    html = client.get(f"/engine?campaign={cid}").text
    assert ">Already done<" in html and "already done before this Send" in html


def _no_draft(db, w):
    """The company as it is before its drafts are written."""
    db.run("DELETE FROM engine_draft_versions WHERE draft_id=%s", (w.x.did,))
    db.run("DELETE FROM engine_draft_approvals WHERE draft_id=%s", (w.x.did,))
    db.run("DELETE FROM engine_drafts WHERE id=%s", (w.x.did,))


def _wait(db, w, channels):
    """A Send selected click on the company before its drafts existed (D-143)."""
    from dentrebair.engine import board
    from dentrebair.engine import send_selected as ss
    d = db.one("SELECT campaign_id, company_id FROM engine_opportunities WHERE id=%s", (w.x.oid,))
    batch = sb.create(db, str(d["campaign_id"]), channels, actor="operator")
    ss.wait_for_drafts(db, batch, board.statuses(db, d["campaign_id"], company_ids=[str(d["company_id"])])[0], ack=False)
    return str(d["campaign_id"]), batch


def no_outreach():
    raise AssertionError("no LinkedIn request on the email channel")


def test_send_selected_starts_a_company_with_no_drafts_and_sends_it_once_written(db, policy, written, monkeypatch):
    """D-143 (was D-140's "no drafts yet, press Run selected"): the click starts the company and the worker sends it."""
    w = build(db, policy, written, live=False, approve=False)
    monkeypatch.setattr("dentrebair.cli.wake_worker", lambda: None)
    client, _, csrf = page(w)
    d = db.one("SELECT campaign_id, company_id FROM engine_drafts WHERE id=%s", (w.x.did,))
    _no_draft(db, w)
    r = client.post(f"/engine/campaigns/{d['campaign_id']}/send", follow_redirects=False,
                    data={"csrf": csrf, "companies": str(d["company_id"]), "channels": "email"})
    note = unquote(r.headers["location"])
    assert "1 had no drafts yet, so they started now and each is sent as soon as its drafts are written" in note
    assert "refused=0" in note
    wait = db.one("SELECT * FROM engine_send_batch_waits WHERE company_id=%s", (d["company_id"],))
    assert wait["outcome"] is None
    p = sb.progress(db, d["campaign_id"])
    assert (p["counts"]["drafting"], p["finished"], p["title"]) == (1, False, "Writing drafts, then sending")
    assert p["points"][0] == "1 company being drafted first, each sent as soon as its drafts are written"
    html = client.get(f"/engine?campaign={d['campaign_id']}").text
    assert ">Writing drafts<" in html and "Queued companies are drafted first, then sent unread" in html


def test_the_worker_sends_a_waiting_company_once_its_drafts_are_written(db, policy, written):
    from dentrebair.engine.send_selected import advance_waits
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    cid, batch = _wait(db, w, ["email"])
    assert advance_waits(db, w.x.rt.cfg, no_outreach) == {"handed": 1, "refused": 0, "drafting": 0}
    assert db.one("SELECT outcome FROM engine_send_batch_waits WHERE batch_id=%s", (batch,))["outcome"] == "handed"
    ap = dr.active_approval(db, w.x.did)
    assert ap is not None and ap["approved_by"] == "operator"          # the click is the approval
    item = db.one("SELECT outcome FROM engine_send_batch_items WHERE batch_id=%s AND channel='email'", (batch,))
    assert item["outcome"] is None                                    # now an ordinary Send selected email
    lookup, _ = finds(w, f"sara.haddad@{DOMAIN}")
    assert sb.run(db, sender_of(w), lookup, fullenrich_on=False)["sent"] == 1
    assert advance_waits(db, w.x.rt.cfg, no_outreach) is None         # nothing left waiting
    assert sb.progress(db, cid)["sent"] == 1


def test_a_company_not_drafted_within_a_day_is_listed_not_sent(db, policy, written):
    from dentrebair.engine.send_selected import advance_waits
    w = build(db, policy, written, live=False, approve=False)
    _no_draft(db, w)
    cid, batch = _wait(db, w, ["email"])
    assert advance_waits(db, w.x.rt.cfg, no_outreach)["drafting"] == 1   # still being drafted: it keeps waiting
    db.run("UPDATE engine_send_batch_waits SET created_at = now() - interval '25 hours' WHERE batch_id=%s", (batch,))
    assert advance_waits(db, w.x.rt.cfg, no_outreach)["refused"] == 1
    p = sb.progress(db, cid)
    assert (p["counts"]["failed"], p["finished"]) == (1, True)
    assert p["items"][0]["detail"] == "its drafts were not written within a day"


def test_tasks_run_on_their_own_thread_so_sending_does_not_wait(db):
    """D-143: in the web service a pass of tasks runs beside the rest of the worker pass."""
    import threading
    from dentrebair import cli
    gate, calls = threading.Event(), []

    def run_one(*a, **k):
        if calls:
            return None
        calls.append(1)
        gate.wait(5)
        return ("t1", type("S", (), {"value": "completed"})())

    loop = cli.EngineLoop(db, max_tasks=1, background=True)
    loop.rt = type("R", (), {"gateway": None, "handlers": None, "cfg": type("C", (), {"parallel_tasks": 1, "lease_seconds": 60})()})()
    assert loop._tasks(run_one) == []                 # returns while the task still runs
    assert loop._tasks(run_one) == []                 # a pass still running is not started again
    gate.set()
    loop._pass.result(5)
    assert loop._tasks(run_one) == ["engine task t1 completed"]   # reported on the next pass
    loop._pass.result(5)


def test_one_tick_covers_a_review_country_and_is_kept_for_the_later_send(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    co = db.one("SELECT company_id FROM engine_drafts WHERE id=%s", (w.x.did,))["company_id"]
    db.run("UPDATE engine_companies SET country='IE' WHERE id=%s", (co,))                 # Ireland: "review"
    client, _, csrf = page(w)
    cid = db.one("SELECT campaign_id FROM engine_drafts WHERE id=%s", (w.x.did,))["campaign_id"]
    html = client.get(f"/engine?campaign={cid}").text
    assert "I checked the cold-email rules for Ireland" in html and 'name="jurisdiction_ack"' in html
    seen = html.split(f'name="seen_{co}" value="', 1)[1].split('"', 1)[0]
    monkeypatch.setattr("dentrebair.cli.wake_worker", lambda: None)
    client.post(f"/engine/campaigns/{cid}/send", follow_redirects=False,
                data={"csrf": csrf, "companies": str(co), "channels": "email", f"seen_{co}": seen, "jurisdiction_ack": "1"})
    ap = db.one("SELECT jurisdiction_ack FROM engine_draft_approvals WHERE draft_id=%s AND part='email' AND status='active'",
                (w.x.did,))
    assert ap["jurisdiction_ack"] is True
    lookup, _ = finds(w, f"sara.haddad@{DOMAIN}")
    assert sb.run(db, sender_of(w), lookup, fullenrich_on=False)["sent"] == 1                # the worker's send honours it


def test_without_the_tick_a_review_country_is_not_sent(db, policy, written, monkeypatch):
    w = build(db, policy, written, live=False, approve=False)
    email_only(db, w)
    co = db.one("SELECT company_id FROM engine_drafts WHERE id=%s", (w.x.did,))["company_id"]
    db.run("UPDATE engine_companies SET country='IE' WHERE id=%s", (co,))
    click(w, ["email"], monkeypatch=monkeypatch)
    lookup, _ = finds(w, f"sara.haddad@{DOMAIN}")

    def checked(draft_id):
        p = w.s.preview(draft_id)
        assert any(c.name == "jurisdiction_requirements" and not c.passed for c in p.checks)
        return "refused"
    sb.run(db, checked, lookup, fullenrich_on=False)
    assert not db.all("SELECT 1 FROM outbox WHERE engine_draft_id=%s", (w.x.did,))


def test_the_email_lane_and_the_linkedin_lane_run_side_by_side(monkeypatch):
    """D-144: in the web service a slow LinkedIn step never holds up Send selected emails, and the other way round."""
    import threading
    from dentrebair import cli
    from dentrebair.engine import cli as ecli
    from dentrebair.engine import tasks
    linkedin_started, saw = threading.Event(), []
    monkeypatch.setattr(tasks, "recover_stale", lambda *a: [])
    monkeypatch.setattr(ecli, "_runtime", lambda db: type("R", (), {"budget": None})())
    monkeypatch.setattr(ecli, "_send_waits", lambda db: None)

    def batches(db):                        # the email lane waits for the LinkedIn lane to be running at the same time
        saw.append(linkedin_started.wait(5))
        return None

    def outreach(db):
        linkedin_started.set()
        return {}
    monkeypatch.setattr(ecli, "_send_batches", batches)
    monkeypatch.setattr(ecli, "_outreach", outreach)
    for name in ("_linkedin_checks", "_lookups", "_followups"):
        monkeypatch.setattr(ecli, name, lambda db: {})
    loop = cli.EngineLoop(db=None, background=True)
    monkeypatch.setattr(loop, "_tasks", lambda run_one: [])
    out = loop.tick(now=10_000.0)
    assert saw == [True] and any(line.startswith("linkedin ") for line in out)


def test_the_reasons_messages_were_not_sent_are_counted_and_kept_short():
    """D-146: the progress points say why, most common first; a long search answer is cut to a few plain words."""
    why = sb._why_not_sent(["Not on LinkedIn", "not on LinkedIn", "no email address found; ReachHunt: x",
                            "nobody to contact: nobody suitable found", "something odd"])
    assert why == "2 not on LinkedIn, 1 no email address found, 1 nobody to contact, 1 other reasons"
    assert sb._points({**dict.fromkeys(("sent", "finding", "sending", "queued", "waiting", "earlier"), 0), "failed": 2},
                      0, "2 not on LinkedIn") == ["2 not sent: 2 not on LinkedIn"]
    assert sb._short_reason("ReachHunt email finder. EmailStatus='invalid'") == "the address it found was rated invalid"
    long = ("not found on LinkedIn: nobody with this name lists bluediamondengineering.co.uk as their company website, "
            "so the search stopped there. More words.")
    short = sb._short_reason(long)
    assert short.endswith("…") and len(short) <= 91 and "More words" not in short
    assert sb._headline("done", 12, 40, 12, 40, 28) == "Finished: 12 sent, 28 not sent"

