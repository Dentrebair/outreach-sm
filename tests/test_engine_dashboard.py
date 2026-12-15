"""D-113: the outreach dashboard. Synthetic fixtures; `FakeTransport` sends nothing anywhere."""
from __future__ import annotations

import datetime as dt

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
    assert "Emails sent" in page and "No reply" in page and 'href="/dashboard"' in page and f"/engine/opportunities/{w.x.oid}" in page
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
