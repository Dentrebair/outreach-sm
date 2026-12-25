"""D-113: the outreach dashboard. Synthetic fixtures; `FakeTransport` sends nothing anywhere."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.api.app import create_app
from dentrebair.engine import dashboard as dash
from dentrebair.engine import followups as fu
from dentrebair.execution.monitor import MailboxMonitor
from tests.test_engine_followups import TEXT, rows, send_row, turn_on, w, write_all  # noqa: F401
from tests.engine_kit import drafted, outreach  # noqa: F401
from tests.test_engine_sending import RECIPIENT, inbound, outbox



def test_counts_and_a_person_with_no_reply(w):
    ppl = dash.people(w.db, dry=False)
    assert [(p["reply"], p["reply_label"], p["followups"]) for p in ppl] == [(None, "No reply", 0)]
    t = dash.totals(w.db, ppl, dry=False)
    assert (t["emails"], t["followups"], t["replies"], t["reply_rate"]) == (1, 0, 0, 0)
    assert dash.people(w.db, dry=True) == []                                   # dry runs are counted apart


def test_a_follow_up_and_a_reply_asking_for_a_meeting_rank_first(w):
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))
    fu.queue_due(w.db, w.s)
    write_all(w)
    send_row(w, rows(w.db, w.x.did)[0])
    msgid = outbox(w.db, w.x.did)[0]["provider_message_id"]
    w.t.inbox.append(inbound(900, RECIPIENT, in_reply_to=msgid))
    w.t.texts[900] = "Sounds useful, can we talk on Thursday?"
    w.rt.llm = ScriptedGateway({"reply_classifier": {"label": "POSITIVE", "meeting_requested": True, "summary": "Wants a call Thursday (FIXTURE)."}})
    MailboxMonitor(w.rt).poll()
    [p] = dash.people(w.db, dry=False)
    assert (p["reply"], p["reply_label"], p["followups"], p["summary"]) == ("MEETING", "Meeting asked", 1, "Wants a call Thursday (FIXTURE).")
    t = dash.totals(w.db, [p], dry=False)
    assert (t["emails"], t["followups"], t["replies"], t["interested"], t["meetings"], t["reply_rate"]) == (1, 1, 1, 1, 1, 100)


def test_the_ranking_order():
    order = sorted(dash.RANK, key=lambda k: dash.RANK[k])
    assert order[:3] == ["MEETING", "POSITIVE", "QUESTION"] and order[-1] is None


def test_the_dashboard_page(w):
    client = TestClient(create_app(w.rt))
    page = client.get("/dashboard").text
    assert "Showing everything sent so far" in page and "LinkedIn requests" in page and 'class="tiles"' not in page   # D-138
    assert "No reply" in page and 'href="/dashboard"' in page and f"/engine/opportunities/{w.x.oid}" in page
    assert client.get("/dashboard?period=7").status_code == 200 and client.get("/dashboard?period=bogus").status_code == 200


def test_usage_lists_each_engine_email_with_its_company_spend(w):
    """Cleanup (D-118): Usage reads the engine's drafts and budget ledger, not the removed pipeline's messages."""
    from dentrebair.telemetry import usage_report
    rows = usage_report.per_email(w.rt)
    assert [str(r["opportunity_id"]) for r in rows] == [str(w.x.oid)]
    spent = w.db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE scope='engine' AND entry='actual' "
                     "AND kind='cost_usd' AND engine_company_id=%s", (w.x.co,))["s"]
    assert rows[0]["total_usd"] == spent and rows[0]["sends"] == 1
    page = TestClient(create_app(w.rt)).get("/usage").text
    assert f'href="/engine/opportunities/{w.x.oid}"' in page and "/messages/" not in page and "/prospects/" not in page


def test_each_mailbox_shows_its_emails_follow_ups_and_replies(w):
    """D-123: the By mailbox table: emails, follow-ups and email replies, against the mailbox each went from."""
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))
    fu.queue_due(w.db, w.s)
    write_all(w)
    send_row(w, rows(w.db, w.x.did)[0])
    msgid = outbox(w.db, w.x.did)[0]["provider_message_id"]
    w.t.inbox.append(inbound(901, RECIPIENT, in_reply_to=msgid))
    w.t.texts[901] = "Tell me more."
    w.rt.llm = ScriptedGateway({"reply_classifier": {"label": "QUESTION", "meeting_requested": False, "summary": "Asks for more (FIXTURE)."}})
    MailboxMonitor(w.rt).poll()
    ppl = dash.people(w.db, dry=False)
    [box] = [b for b in dash.per_mailbox(w.db, ppl, dry=False) if b["emails"]]
    sent_from = w.db.one("SELECT m.address FROM outbox o JOIN mailboxes m ON m.id=o.mailbox_id WHERE o.engine_draft_id=%s "
                         "AND o.engine_followup_step IS NULL", (w.x.did,))["address"]
    assert (box["address"], box["emails"], box["followups"], box["replies"], box["reply_rate"]) == (sent_from, 1, 1, 1, 100)
    page = TestClient(create_app(w.rt)).get("/dashboard?view=mailbox").text          # D-145: picked in the View list
    assert 'id="boxes-head">By mailbox' in page and sent_from in page and 'id="live-dash" data-live="120"' in page   # D-138: in place
    total = page.split("<tfoot>", 1)[1].split("</tfoot>", 1)[0]
    assert '<th scope="row">Total</th><td class="num">1</td><td class="num">1</td><td class="num">1</td><td class="num">100%</td>' in total


def test_a_bounced_email_still_counts_as_sent_and_as_a_bounce(w):
    """D-123: a bounced email used to drop out of every count."""
    w.db.run("UPDATE outbox SET status='BOUNCED' WHERE engine_draft_id=%s", (w.x.did,))
    ppl = dash.people(w.db, dry=False)
    t = dash.totals(w.db, ppl, dry=False)
    assert (t["emails"], t["bounces"]) == (1, 1) and [p["reply"] for p in ppl] == ["BOUNCE"]
    [box] = [b for b in dash.per_mailbox(w.db, ppl, dry=False) if b["emails"]]
    assert (box["emails"], box["bounces"], box["replies"]) == (1, 1, 0)


def test_emails_tied_to_no_draft_still_count_and_list(w):
    """D-139: an email in the outbox with no draft of this app (a list erased before D-138, or the earlier app's) is
    counted, listed by its address with its reply, and its mailbox row counts it; every cell of the table is filled."""
    mb = w.db.one("SELECT id FROM mailboxes WHERE key='deepak'")["id"]
    first = w.db.one("INSERT INTO outbox(idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, payload, "
                     "accepted_at) VALUES ('old-1','h',%s,'Omar@Old-Fixture.example',false,current_date,'ACCEPTED','{}', now()) "
                     "RETURNING id", (mb,))["id"]
    w.db.run("INSERT INTO outbox(idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, payload, "
             "accepted_at, engine_followup_step) VALUES ('old-2','h2',%s,'omar@old-fixture.example',false,current_date,'ACCEPTED','{}', "
             "now(), 1)", (mb,))
    w.db.run("INSERT INTO mailbox_events(mailbox_id, folder, provider_uid, kind, outbox_id, classification, details) "
             "VALUES (%s,'INBOX',9901,'REPLY',%s,'POSITIVE','{\"summary\": \"Keen to talk (FIXTURE).\"}')", (mb, first))
    ppl = dash.people(w.db, dry=False, include_earlier=True)
    [old] = [p for p in ppl if p["source"]]
    assert (old["company"], old["followups"], old["reply"], old["source"]) == ("old-fixture.example", 1, "POSITIVE", "From a deleted list")
    assert not [p for p in dash.people(w.db, dry=False) if p.get("source")]                 # the Sent page keeps to this app
    t = dash.totals(w.db, ppl, dry=False)
    assert (t["emails"], t["followups"], t["interested"]) == (2, 1, 1)
    [box] = [b for b in dash.per_mailbox(w.db, ppl, dry=False) if b["address"].startswith("deepak")]
    assert (box["emails"], box["followups"], box["replies"]) == (2, 1, 1)
    page = TestClient(create_app(w.rt)).get("/dashboard").text
    row = page.split("Omar@Old-Fixture.example", 1)[0].rsplit("<tr>", 1)[1]
    assert "From a deleted list" in row and "Interested" in row and "/engine/opportunities/" not in row
    assert ">Not used<" in page and 'class="num">1<' in page


def test_the_dashboard_counts_each_day(w):
    """D-140: By day: emails, follow-ups and replies per day in the sending time zone, newest first."""
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))
    fu.queue_due(w.db, w.s)
    write_all(w)
    send_row(w, rows(w.db, w.x.did)[0])
    msgid = outbox(w.db, w.x.did)[0]["provider_message_id"]
    w.t.inbox.append(inbound(902, RECIPIENT, in_reply_to=msgid))
    w.t.texts[902] = "Tell me more."
    w.rt.llm = ScriptedGateway({"reply_classifier": {"label": "QUESTION", "meeting_requested": False, "summary": "Asks (FIXTURE)."}})
    MailboxMonitor(w.rt).poll()
    w.db.run("UPDATE outbox SET accepted_at = accepted_at - interval '3 days', created_at = created_at - interval '3 days' "
             "WHERE engine_draft_id=%s AND engine_followup_step IS NULL", (w.x.did,))          # the first email went 3 days ago
    tz = w.rt.settings.sending_timezone
    days = dash.per_day(w.db, dry=False, tz=tz)
    assert [(d["emails"], d["followups"], d["replies"]) for d in days] == [(0, 1, 1), (1, 0, 0)]
    assert days[0]["day"] > days[1]["day"] and (days[0]["day"] - days[1]["day"]).days in (2, 3, 4)
    week = dash.per_day(w.db, dry=False, tz=tz, since=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1))
    assert [(d["emails"], d["followups"]) for d in week] == [(0, 1)]                     # the period filter applies
    page = TestClient(create_app(w.rt)).get("/dashboard").text
    by_day = page.split('id="days-head"', 1)[1].split("</section>", 1)[0]
    assert "<th class=\"num\">Emails</th>" in by_day and by_day.count("<tr><td class=\"nowrap\">") == 2


def test_the_dates_picked_and_the_period_buttons_set_the_window():
    """D-145: From / To (inclusive, in the sending time zone) win over the period buttons; one date shows that day."""
    today = dt.date(2026, 12, 25)
    w7 = dash.window(start="", end="", period="7", tz="Asia/Dubai", today=today)
    assert (w7["start"], w7["end"], w7["period"]) == (dt.date(2026, 12, 19), today, "7")
    one = dash.window(start="2026-12-21", end="2026-12-21", period="7", tz="Asia/Dubai", today=today)
    assert one["period"] == "custom" and one["until"] - one["since"] == dt.timedelta(days=1)
    assert one["since"].isoformat() == "2026-12-21T00:00:00+04:00"
    flipped = dash.window(start="2026-12-24", end="2026-12-01", period="all", tz="Asia/Dubai", today=today)
    assert (flipped["start"], flipped["end"]) == (dt.date(2026, 12, 1), dt.date(2026, 12, 24))
    junk = dash.window(start="not a date", end="", period="bogus", tz="Asia/Dubai", today=today)
    assert (junk["since"], junk["until"], junk["period"]) == (None, None, "all")


def test_days_add_up_by_week_and_by_month():
    day = lambda d, n: {"day": d, "emails": n, "followups": 1, "linkedin": 0, "replies": 0, "bounced": 0}   # noqa: E731
    days = [day(dt.date(2027, 1, 2), 3), day(dt.date(2026, 12, 29), 2), day(dt.date(2026, 12, 27), 5)]   # Sat, Tue, Sun
    weeks = dash.grouped(days, "week")
    assert [(g["label"], g["emails"], g["followups"]) for g in weeks] == [
        ("Week of Mon 28 Dec 2026", 5, 2), ("Week of Mon 21 Dec 2026", 5, 1)]
    months = dash.grouped(days, "month")
    assert [(g["label"], g["emails"]) for g in months] == [("January 2027", 3), ("December 2026", 7)]
    assert dash.grouped(days, "day")[0]["label"] == "Sat 02 Jan 2027"


def test_the_dashboard_page_shows_the_view_and_dates_chosen(w):
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))
    client = TestClient(create_app(w.rt))
    today = dt.datetime.now(ZoneInfo(w.rt.settings.sending_timezone)).date()
    page = client.get(f"/dashboard?view=month&start={today.isoformat()}&end={today.isoformat()}").text
    assert '<option value="month" selected>By month</option>' in page and f'name="start" value="{today.isoformat()}"' in page
    assert f"Showing {today.strftime('%a %d %b %Y')}." in page and 'id="days-head">By month' in page and "<th>Month</th>" in page
    assert today.strftime("%B %Y") in page and "Clear dates" in page
    gone = client.get("/dashboard?start=2001-01-01&end=2001-01-02").text
    assert "Nothing sent in these dates." in gone and "Showing Mon 01 Jan 2001 to Tue 02 Jan 2001." in gone
