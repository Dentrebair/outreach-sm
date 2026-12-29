"""D-112: email follow-ups written by the AI from the operator's prompts, sent on the operator's Send. Companies,
people and addresses are synthetic fixtures; the mailbox is `FakeTransport`, which sends nothing anywhere, and the AI
is the `ScriptedGateway`."""
from __future__ import annotations

import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from dentrebair.api.app import create_app
from dentrebair.engine import followups as fu
from dentrebair.execution.monitor import MailboxMonitor
from tests.engine_kit import drafted, opp_row, outreach  # noqa: F401
from tests.engine_kit import work  # noqa: F401
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.sending import EngineSender
from tests.test_engine_sending import RECIPIENT, SUBJECT, build, inbound, outbox, send

NOW = dt.datetime.now(dt.timezone.utc)
DAYS = [3, 4, None, None]
PROMPTS = ["A gentle nudge (FIXTURE).", "If they accepted on LinkedIn, say so (FIXTURE).", "", ""]
TEXT = "Hi Sara,\n\nBringing this back up in case it slipped by (FIXTURE).\n\nWorth a short look?"



def due_counts(db, sender) -> dict[int, int]:
    """Per follow-up number, how many people it is next for and not sent yet (was followups.due_counts, D-128; only
    these tests read it since the Follow-ups page counts its own panels, D-141)."""
    out = {k: 0 for k in range(1, fu.STEPS + 1)}
    for u in fu.upcoming(db, sender):
        out[u["step"]] += 1
    for r in db.all("SELECT step, count(*) AS n FROM engine_followups WHERE status IN ('writing','ready','failed') GROUP BY step"):
        out[int(r["step"])] += int(r["n"])
    return out

def wrote(body=TEXT, echo=None):
    def fn(user):
        did = re.search(r"^draft_id: (\S+)$", user, re.M).group(1)
        return {"draft_id": echo or did, "body": body}
    return fn


@pytest.fixture
def w(db, policy, drafted):
    w = build(db, policy, drafted)
    assert send(w).status == "SENT"
    EngineSender(w.rt, EngineConfig.load(w.rt.policy)).reconcile_pending()            # learns the first email's place in the Sent folder
    w.x.llm.responses["engine_followup"] = wrote()
    return w


def turn_on(db, days=DAYS, prompts=PROMPTS, at=None):
    fu.save(db, days, prompts, [True] * 4, "Be brief (FIXTURE).", actor="operator")
    if at is not None:
        db.run("UPDATE system_controls SET value = value || jsonb_build_object('started_at', %s::text) WHERE key=%s",
               (at.isoformat(), fu.KEY))


def write_all(w):
    while work(w.db, w.x.rt, kinds=[fu.KIND]) is not None:
        pass


def rows(db, did):
    return db.all("SELECT * FROM engine_followups WHERE draft_id=%s ORDER BY step", (did,))


def sent_followups(db, did):
    return [o for o in outbox(db, did) if o["engine_followup_step"] is not None]


def send_row(w, row, body=None):
    return fu.send(w.db, w.s, str(row["id"]), body=row["body"] if body is None else body, seen=fu.body_hash(row["body"]), actor="operator")


def test_nothing_is_written_until_the_operator_saves_the_sequence(w):
    assert fu.queue_due(w.db, w.s, NOW + dt.timedelta(days=30)).get("off")
    assert rows(w.db, w.x.did) == []


def test_the_ai_writes_a_follow_up_just_before_it_is_due_and_it_goes_only_on_send(w):
    sent_at = outbox(w.db, w.x.did)[0]["accepted_at"]
    turn_on(w.db, at=sent_at - dt.timedelta(hours=1))      # on before the email went
    assert fu.queue_due(w.db, w.s, sent_at + dt.timedelta(days=3, minutes=-6))["queued"] == 0    # more than 5 minutes early
    assert fu.queue_due(w.db, w.s, sent_at + dt.timedelta(days=3, minutes=-4))["queued"] == 1    # 5 minutes before day 3
    assert fu.queue_due(w.db, w.s, sent_at + dt.timedelta(days=3, minutes=-2))["queued"] == 0    # never twice
    write_all(w)
    [row] = rows(w.db, w.x.did)
    assert (row["status"], row["step"], row["body"]) == ("ready", 1, TEXT)
    call = w.x.llm.calls[-1]
    assert call["worker"] == "engine_followup" and "A gentle nudge (FIXTURE)." in call["user"] and "Be brief (FIXTURE)." in call["user"]
    assert "First email, subject: " in call["user"]
    assert sent_followups(w.db, w.x.did) == []                                                   # nothing went on its own
    assert send_row(w, row) == "sent"
    [ob] = sent_followups(w.db, w.x.did)
    assert ob["engine_followup_step"] == 1 and ob["status"] == "ACCEPTED"
    payload = w.t.calls[-1][1]
    assert payload["subject"] == f"Re: {SUBJECT}" and "slipped by (FIXTURE)" in payload["text"]
    assert payload["in_reply_to"]["folder"] == "INBOX.Sent" and w.t.calls[-1][0] == w.t.calls[0][0]     # same thread, same mailbox
    assert rows(w.db, w.x.did)[0]["status"] == "sent"
    with pytest.raises(fu.FollowupError, match="already sent"):
        send_row(w, row)
    second_due = ob["accepted_at"] + dt.timedelta(days=4)
    assert fu.queue_due(w.db, w.s, second_due - dt.timedelta(minutes=4))["queued"] == 1         # 4 days after follow-up 1
    write_all(w)
    assert "Follow-up 1 already sent: " in w.x.llm.calls[-1]["user"] and "If they accepted on LinkedIn" in w.x.llm.calls[-1]["user"]
    assert fu.queue_due(w.db, w.s, second_due + dt.timedelta(days=30))["queued"] == 0              # 3 and 4 are off


def test_the_operators_edit_is_what_goes(w):
    turn_on(w.db, at=NOW + dt.timedelta(hours=1))           # emails sent earlier get follow-up 1 at once
    assert fu.queue_due(w.db, w.s, NOW + dt.timedelta(hours=1, minutes=1))["queued"] == 1
    write_all(w)
    [row] = rows(w.db, w.x.did)
    assert send_row(w, row, body="Hi Sara,\n\nA shorter nudge of mine (FIXTURE).") == "sent"
    assert "A shorter nudge of mine" in w.t.calls[-1][1]["text"] and rows(w.db, w.x.did)[0]["edited"]


def test_a_text_rewritten_after_the_page_was_opened_is_not_sent_unseen(w):
    turn_on(w.db, at=NOW + dt.timedelta(hours=1))
    fu.queue_due(w.db, w.s, NOW + dt.timedelta(hours=2))
    write_all(w)
    [row] = rows(w.db, w.x.did)
    with pytest.raises(fu.FollowupError, match="changed since you opened"):
        fu.send(w.db, w.s, str(row["id"]), body=row["body"], seen="stale", actor="operator")
    assert sent_followups(w.db, w.x.did) == []


def test_ai_texts_that_break_a_rule_are_not_stored(w):
    w.x.llm.responses["engine_followup"] = wrote(body="Hi Sara, we saved clients 40% (FIXTURE). See https://example.test")
    turn_on(w.db, at=NOW + dt.timedelta(hours=1))
    fu.queue_due(w.db, w.s, NOW + dt.timedelta(hours=2))
    write_all(w)
    [row] = rows(w.db, w.x.did)
    assert row["status"] == "failed" and row["body"] is None
    assert fu.text_problems("Hi, we saved 40% (FIXTURE).", "no numbers here") == ["the number 40% is not in the first email or the sheet"]
    assert fu.text_problems("Hi {first_name}", "") == ["it contains { or }: a fill-in was left in"]


def test_a_reply_stops_the_sequence_and_skips_the_written_one(w):
    turn_on(w.db, at=NOW + dt.timedelta(hours=1))
    fu.queue_due(w.db, w.s, NOW + dt.timedelta(hours=2))
    write_all(w)
    msgid = outbox(w.db, w.x.did)[0]["provider_message_id"]
    w.t.inbox.append(inbound(800, RECIPIENT, in_reply_to=msgid))
    w.t.texts[800] = "Thanks, let's talk next week."
    MailboxMonitor(w.rt).poll()
    [row] = rows(w.db, w.x.did)
    with pytest.raises(fu.FollowupError, match="not sent: they replied"):
        send_row(w, row)
    assert rows(w.db, w.x.did)[0]["status"] == "skipped" and sent_followups(w.db, w.x.did) == []


def test_an_opt_out_stops_it_too(w):
    turn_on(w.db)
    w.t.inbox.append(inbound(801, RECIPIENT))
    w.t.texts[801] = "Please unsubscribe me."
    MailboxMonitor(w.rt).poll()
    draft = w.db.one("SELECT * FROM engine_drafts WHERE id=%s", (w.x.did,))
    assert fu.plan(w.db, draft, fu.settings(w.db), False)["stopped"] == "they opted out"


def test_the_settings_are_checked_when_saved(db):
    with pytest.raises(fu.FollowupError, match="follow-up 1: write its prompt"):
        fu.save(db, [3, None, None, None], ["", "", "", ""], [False] * 4, "", actor="operator")
    with pytest.raises(fu.FollowupError, match="pick a day"):
        fu.save(db, [9, None, None, None], ["Hi", "", "", ""], [True] * 4, "", actor="operator")
    fu.save(db, [3, None, 5, 6], ["", "", "x", "y"], [True] * 4, "Shared rules (FIXTURE).", actor="operator")   # shared rules suffice
    conf = fu.settings(db)
    assert [s.days for s in conf["steps"]] == [3, None, None, None]      # Off ends the sequence
    assert fu.instructions(conf, 1) == "Rules for every follow-up: Shared rules (FIXTURE)."


def test_resaving_keeps_the_start(db):
    turn_on(db)
    start = fu.settings(db)["started_at"]
    turn_on(db)
    assert fu.settings(db)["started_at"] == start


def test_the_controls_page_saves_the_days_and_prompts(db, policy, drafted):
    w = build(db, policy, drafted)
    client = TestClient(create_app(w.rt))
    assert 'id="fu-settings"' not in client.get("/mailboxes").text          # D-140: moved to Follow-ups
    page = client.get("/followups")
    assert 'id="fu-settings"' in page.text and 'name="prompt4"' in page.text and 'name="shared"' in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post("/followups/settings", data={"csrf": csrf, "day1": "2", "day2": "5", "day3": "off", "day4": "off",
                                                 "prompt1": "One (FIXTURE).", "prompt2": "Two (FIXTURE).", "prompt3": "", "prompt4": "",
                                                 "shared1": "on", "shared": "Rules (FIXTURE)."}, follow_redirects=False)
    assert r.status_code == 303
    conf = fu.settings(db)
    assert conf["active"] and [s.days for s in conf["steps"]] == [2, 5, None, None]
    assert [s.shared for s in conf["steps"]][:2] == [True, False] and conf["shared"] == "Rules (FIXTURE)."
    assert r.headers["location"].startswith("/followups?saved=followups")
    assert "Follow-ups run for every sent email" in client.get("/followups?saved=followups").text


def test_the_follow_ups_page_sends_skips_and_rewrites(w):
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))          # after the email went: follow-up 1 is due now
    fu.queue_due(w.db, w.s)
    write_all(w)
    client = TestClient(create_app(w.rt))
    page = client.get("/followups").text
    assert "slipped by (FIXTURE)" in page and "Send all due" not in page and 'aria-label="1 ready to send"' in page
    written = page.split('id="written-head"', 1)[1].split("</section>", 1)[0]          # D-149: closed rows, one opens
    assert written.count('<details class="fu-card"') == 1 and "<details class=\"fu-card\" open" not in written
    assert '<summary class="fu-head">' in written and "<article" not in written
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    [row] = rows(w.db, w.x.did)
    r = client.post(f"/followups/{row['id']}/action", data={"csrf": csrf, "action": "regenerate"}, follow_redirects=False)
    assert r.status_code == 303 and rows(w.db, w.x.did)[0]["status"] == "writing"
    write_all(w)
    r = client.post(f"/followups/{row['id']}/action", data={"csrf": csrf, "action": "send", "body": TEXT, "seen": fu.body_hash(TEXT)},
                    follow_redirects=False)
    assert r.status_code == 303
    assert [o["engine_followup_step"] for o in sent_followups(w.db, w.x.did)] == [1]


def test_skip_stops_one_follow_up(w):
    turn_on(w.db, at=dt.datetime.now(dt.timezone.utc))          # after the email went: follow-up 1 is due now
    fu.queue_due(w.db, w.s)
    write_all(w)
    [row] = rows(w.db, w.x.did)
    fu.skip(w.db, str(row["id"]), actor="operator")
    with pytest.raises(fu.FollowupError, match="not written yet"):
        send_row(w, row)


def test_first_name_falls_back_politely():
    assert fu.first_name("Sara Fixture") == "Sara" and fu.first_name(None) == "there"


def test_the_draft_page_shows_where_the_follow_ups_stand(w):
    turn_on(w.db, at=NOW - dt.timedelta(minutes=1))
    page = TestClient(create_app(w.rt)).get(f"/engine/opportunities/{w.x.oid}").text
    assert "Follow-ups" in page and "Follow-up 1" in page and 'href="/followups"' in page


# ---------------------------------------------------------------- D-124: Send now, without waiting for the day
def test_send_now_writes_the_next_follow_up_at_once_and_sends_it(w):
    sent_at = outbox(w.db, w.x.did)[0]["accepted_at"]
    turn_on(w.db, at=sent_at - dt.timedelta(hours=1))      # follow-up 1 is due on day 3, not now
    assert fu.queue_due(w.db, w.s)["queued"] == 0
    [u] = fu.upcoming(w.db, w.s)
    assert (u["draft_id"], u["step"]) == (str(w.x.did), 1) and u["due_at"] > dt.datetime.now(dt.timezone.utc)
    assert fu.send_now(w.db, w.s, actor="operator") == {"writing": 1, "sending": 0}
    assert fu.upcoming(w.db, w.s) == [] and sent_followups(w.db, w.x.did) == []       # nothing goes before it is written
    write_all(w)
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}
    [ob] = sent_followups(w.db, w.x.did)
    row = rows(w.db, w.x.did)[0]
    assert ob["engine_followup_step"] == 1 and (row["status"], row["approved_by"]) == ("sent", "operator")
    assert fu.send_flagged(w.db, w.s) == {"sent": 0, "held": 0}                       # never twice


def test_send_now_holds_a_text_that_fails_a_check_for_the_operator(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    fu.send_now(w.db, w.s, actor="operator", draft_id=str(w.x.did))
    write_all(w)
    w.db.run("UPDATE outbox SET status='BOUNCED' WHERE engine_draft_id=%s", (w.x.did,))      # bounced meanwhile
    assert fu.send_flagged(w.db, w.s) == {"sent": 0, "held": 1}
    assert sent_followups(w.db, w.x.did) == []


def test_the_follow_ups_page_offers_send_now_and_send_all_now(w, monkeypatch):
    from dentrebair import cli
    monkeypatch.setattr(cli, "wake_worker", lambda: None)
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    client = TestClient(create_app(w.rt))
    page = client.get("/followups").text
    assert "Send all now (1)" in page and 'aria-label="Send follow-up 1 to' in page     # D-141: ticked in its panel
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post("/followups/send-now", data={"csrf": csrf, "draft": str(w.x.did)}, follow_redirects=False)
    assert r.status_code == 303 and "Going%3A%20the%20next%20follow-up%20to" in r.headers["location"]
    assert rows(w.db, w.x.did)[0]["send_now"] is True
    assert "sends when written" in client.get("/followups").text


# ---------------------------------------------------------------- D-126: failed ones get Send now; held ones say why
def test_send_now_writes_a_failed_follow_up_again_and_sends_it(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    fu.send_now(w.db, w.s, actor="operator", draft_id=str(w.x.did))
    w.db.run("UPDATE engine_followups SET status='failed', send_now=false, error='OpenRouter error 401' WHERE draft_id=%s",
             (w.x.did,))                                                       # the AI could not write it
    assert fu.upcoming(w.db, w.s) == []
    page = TestClient(create_app(w.rt)).get("/followups").text
    assert "Send all now (1)" in page and "The AI writes it again" in page
    assert fu.send_now(w.db, w.s, actor="operator") == {"writing": 1, "sending": 0}
    row = rows(w.db, w.x.did)[0]
    assert (row["status"], row["send_now"], row["error"]) == ("writing", True, None)
    write_all(w)
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}


def test_the_page_says_why_someone_gets_no_follow_up(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    w.db.run("UPDATE engine_opportunities SET state='closed' WHERE id=%s", (w.x.oid,))
    up, held = fu.overview(w.db, w.s)
    assert up == [] and [h["reason"] for h in held] == ["the opportunity is closed"]
    page = TestClient(create_app(w.rt)).get("/followups").text
    assert "No follow-up for 1 person" in page and "The opportunity is closed" in page and "Send all now" not in page


# ---------------------------------------------------------------- D-127: follow-ups outlive their list
def test_a_follow_up_is_written_and_sent_after_its_list_is_stopped(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    fu.send_now(w.db, w.s, actor="operator", draft_id=str(w.x.did))
    w.db.run("UPDATE engine_research_campaigns SET status='stopped' WHERE id=(SELECT campaign_id FROM engine_drafts WHERE id=%s)",
             (w.x.did,))                                     # the list was finished and a new sheet uploaded
    write_all(w)
    assert rows(w.db, w.x.did)[0]["status"] == "ready"
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}


def test_a_stopped_list_still_runs_nothing_else(w):
    from dentrebair.engine.tasks import claim
    camp = w.db.one("SELECT campaign_id FROM engine_drafts WHERE id=%s", (w.x.did,))["campaign_id"]
    w.db.run("UPDATE engine_research_campaigns SET status='stopped' WHERE id=%s", (camp,))
    w.db.run("UPDATE engine_research_tasks SET status='queued' WHERE campaign_id=%s AND kind<>%s", (camp, fu.KIND))
    kinds = [r["kind"] for r in w.db.all("SELECT DISTINCT kind FROM engine_research_tasks WHERE kind<>%s", (fu.KIND,))]
    assert kinds and claim(w.db, "test", 60, kinds) is None


def test_every_follow_up_card_offers_send_now(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    [u] = fu.upcoming(w.db, w.s)
    fu.queue_text(w.db, w.db.one("SELECT * FROM engine_drafts WHERE id=%s", (w.x.did,)), 1, u["due_at"])
    page = TestClient(create_app(w.rt)).get("/followups").text
    assert "Sends once written" in page and "Send all now (1)" in page
    w.db.run("UPDATE engine_research_tasks SET status='cancelled', termination_reason='campaign_not_running', finished_at=now() "
             "WHERE kind=%s", (fu.KIND,))                                                     # its task ended, no text
    assert fu.send_now(w.db, w.s, actor="operator", draft_id=str(w.x.did)) == {"writing": 0, "sending": 1}
    write_all(w)
    assert rows(w.db, w.x.did)[0]["status"] == "ready" and fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}


# ---------------------------------------------------------------- D-148: pick follow-ups by the day the last email went
def test_people_are_counted_by_the_day_their_last_email_went():
    utc = dt.timezone.utc
    people = [{"sent": [{"sent_at": dt.datetime(2026, 12, 20, 22, 0, tzinfo=utc)}]},          # 21 Dec in Kolkata
              {"sent": [{"sent_at": dt.datetime(2026, 12, 21, 1, 0, tzinfo=utc)},
                        {"sent_at": dt.datetime(2026, 12, 23, 5, 0, tzinfo=utc)}]},          # its follow-up 1 went on 23 Dec
              {"sent": [{"sent_at": dt.datetime(2026, 12, 21, 9, 0, tzinfo=utc)}]},
              {"sent": []}]
    months = fu.on_calendar(people, "Asia/Kolkata")
    assert [u["last_day"] for u in people] == ["2026-12-21", "2026-12-23", "2026-12-21", ""]
    assert [m["label"] for m in months] == ["December 2026"]
    days = {c["date"]: c["count"] for week in months[0]["weeks"] for c in week if c}
    assert days["2026-12-21"] == 2 and days["2026-12-23"] == 1 and days["2026-12-22"] == 0 and len(days) == 31
    assert all(len(week) == 7 for week in months[0]["weeks"]) and months[0]["weeks"][0][0] is None   # 1 Dec 2026 is a Tuesday
    assert fu.on_calendar([{"sent": []}], "Asia/Kolkata") == []


def test_the_follow_ups_page_shows_each_day_and_its_people(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    page = TestClient(create_app(w.rt)).get("/followups").text
    went = outbox(w.db, w.x.did)[0]["accepted_at"].astimezone(fu.ZoneInfo(w.rt.settings.sending_timezone)).date().isoformat()
    assert "Pick by the day their last email went" in page and f'data-cal-day="{went}"' in page
    assert f'<tr data-day="{went}">' in page and '<span class="fu-day-count">1</span>' in page


def page_form(page: str, step: int, picks: list, days=("3", "4", "off", "off"), prompts=None) -> dict:
    """The Follow-ups page's form as the browser sends it with Send to selected under follow-up `step` (D-141)."""
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    data = {"csrf": csrf, "step": str(step), "shared": "Be brief (FIXTURE).", f"pick{step}": [str(p) for p in picks]}
    for i, (d, pr) in enumerate(zip(days, prompts or PROMPTS), 1):
        data.update({f"day{i}": d, f"prompt{i}": pr, f"shared{i}": "on"})
    return data


# ---------------------------------------------------------------- D-128, D-141: follow-up N to the people ticked
def test_send_now_for_one_follow_up_number(w, monkeypatch):
    from dentrebair import cli
    monkeypatch.setattr(cli, "wake_worker", lambda: None)
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    assert due_counts(w.db, w.s) == {1: 1, 2: 0, 3: 0, 4: 0}
    assert fu.send_now(w.db, w.s, actor="operator", step=2) == {"writing": 0, "sending": 0}     # nobody is due follow-up 2
    client = TestClient(create_app(w.rt))
    page = client.get("/followups").text
    panel1 = page.split('id="fu-step-1"', 1)[1].split("</section>", 1)[0]
    assert 'name="prompt1"' in panel1 and f'name="pick1" value="{w.x.did}"' in panel1 and 'name="step" value="1"' in panel1
    assert "First email" in panel1 and "Not written" in panel1                 # what went to them, and when
    assert 'name="step" value="2"' not in page and "Nobody has follow-up 2 next yet" in page   # greyed, never hidden
    # D-142, D-149: one follow-up shown at a time, picked from tiles that carry the chain of counts
    assert 'id="fu-step-1" data-step="1" aria-labelledby="fu-step-head-1">' in page            # the one due: shown
    assert 'data-step="2" aria-labelledby="fu-step-head-2" hidden>' in page
    tile1 = page.split('data-step-tab="1"', 1)[1].split("</a>", 1)[0]
    assert 'aria-current="true"' in tile1 and "<strong>1</strong> to send" in tile1
    assert "First email went to 1" in tile1 and "Follow-up 1 sent to 0" in tile1
    tile2 = page.split('data-step-tab="2"', 1)[1].split("</a>", 1)[0]
    assert "<strong>0</strong> to send" in tile2 and "Follow-up 1 went to 0" in tile2
    assert 'data-step="2" aria-labelledby="fu-step-head-2">' in client.get("/followups?step=2").text
    r = client.post("/followups/send-selected", data=page_form(page, 1, []), follow_redirects=False)
    assert "Tick%20the%20people" in r.headers["location"] and due_counts(w.db, w.s)[1] == 1  # nothing without a tick
    r = client.post("/followups/send-selected", data=page_form(page, 1, [w.x.did]), follow_redirects=False)
    assert r.status_code == 303 and "Going%3A%20follow-up%201%20to%201%20person" in r.headers["location"]
    write_all(w)
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}
    assert [o["engine_followup_step"] for o in sent_followups(w.db, w.x.did)] == [1]
    assert due_counts(w.db, w.s) == {1: 0, 2: 1, 3: 0, 4: 0}                                # follow-up 2 is next now
    # D-140, D-141: the page lists the follow-up that went with its time; the person moves to follow-up 2's panel
    hist = fu.history(w.db, w.s.is_dry_run())
    assert [h["step"] for h in hist] == [1] and hist[0]["sent_at"] is not None
    page = client.get("/followups").text
    sent_part = page.split('id="sent-head"', 1)[1]
    assert "Follow-up 1" in sent_part and "data-local-time" in sent_part
    tile2 = page.split('data-step-tab="2"', 1)[1].split("</a>", 1)[0]                          # moved on by itself
    assert 'aria-current="true"' in tile2 and "<strong>1</strong> to send" in tile2 and "Follow-up 1 went to 1" in tile2
    tile1 = page.split('data-step-tab="1"', 1)[1].split("</a>", 1)[0]
    assert "<strong>0</strong> to send" in tile1 and "Follow-up 1 sent to 1" in tile1
    panel2 = page.split('id="fu-step-2"', 1)[1].split("</section>", 1)[0]
    assert f'name="pick2" value="{w.x.did}"' in panel2 and "First email" in panel2 and "Follow-up 1" in panel2


# ---------------------------------------------------------------- D-130: Send now works with automatic follow-ups off
def test_send_now_works_with_automatic_follow_ups_off(w, monkeypatch):
    from dentrebair import cli
    monkeypatch.setattr(cli, "wake_worker", lambda: None)
    fu.save(w.db, [None, None, None, None], PROMPTS, [True] * 4, "Be brief (FIXTURE).", actor="operator")   # all days Off
    assert fu.settings(w.db)["active"] is False and fu.queue_due(w.db, w.s).get("off")      # nothing goes by itself
    assert due_counts(w.db, w.s) == {1: 1, 2: 0, 3: 0, 4: 0}
    client = TestClient(create_app(w.rt))
    page = client.get("/followups").text
    assert 'name="step" value="1"' in page and "Turn follow-ups on" not in page and "no automatic day" in page
    r = client.post("/followups/send-selected", data=page_form(page, 1, [w.x.did], days=("off",) * 4), follow_redirects=False)
    assert r.status_code == 303 and "Going%3A%20follow-up%201%20to%201%20person" in r.headers["location"]
    write_all(w)
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}
    assert [o["engine_followup_step"] for o in sent_followups(w.db, w.x.did)] == [1]
    assert due_counts(w.db, w.s)[2] == 1 and fu.queue_due(w.db, w.s).get("off")         # 2 waits for Send now too


def test_send_to_selected_needs_a_prompt(w, monkeypatch):
    """D-141: no prompt and no shared rules for that follow-up: nothing is written or sent; the page says why."""
    from dentrebair import cli
    monkeypatch.setattr(cli, "wake_worker", lambda: None)
    turn_on(w.db, days=[None] * 4, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    client = TestClient(create_app(w.rt))
    data = page_form(client.get("/followups").text, 1, [w.x.did], days=("off",) * 4, prompts=["", "", "", ""])
    data.pop("shared1")
    r = client.post("/followups/send-selected", data=data, follow_redirects=False)
    assert "Write%20the%20prompt%20for%20follow-up%201" in r.headers["location"] and rows(w.db, w.x.did) == []


# ---------------------------------------------------------------- D-150: a Send shows a progress bar of what went
def test_a_send_shows_a_progress_bar_of_what_went(w, monkeypatch):
    from dentrebair import cli
    monkeypatch.setattr(cli, "wake_worker", lambda: None)
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    client = TestClient(create_app(w.rt))
    page = client.get("/followups").text
    assert fu.batch_progress(w.db) is None and 'id="fu-progress-head"' not in page
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    client.post("/followups/send-now", data={"csrf": csrf, "draft": str(w.x.did)}, follow_redirects=False)
    p = fu.batch_progress(w.db)
    assert (p["total"], p["sent"], p["failed"], p["counts"]["writing"], p["finished"]) == (1, 0, 0, 1, False)
    assert p["headline"] == "Sending follow-ups: 0 of 1 sent" and p["points"] == ["1 being written by the AI"]
    page = client.get("/followups").text
    bar = page.split('id="live-fu-progress"', 1)[1].split("</section>", 1)[0]
    assert 'data-live="3"' in bar and 'role="progressbar"' in bar and 'aria-valuenow="0"' in bar   # refreshed every 3 seconds
    assert 'data-bar="fu-sent" style="--s: 0.0000"' in bar and "<b>0</b> of 1 sent" in bar and "<b>1</b> to go" in bar
    write_all(w)
    assert fu.send_flagged(w.db, w.s) == {"sent": 1, "held": 0}
    p = fu.batch_progress(w.db)
    assert (p["sent"], p["failed"], p["finished"], p["headline"]) == (1, 0, True, "Follow-up sent")
    bar = client.get("/followups").text.split('id="live-fu-progress"', 1)[1].split("</section>", 1)[0]
    assert 'data-bar="fu-sent" style="--s: 1.0000"' in bar and 'aria-label="Close this progress bar"' in bar
    client.post("/followups/progress/dismiss", data={"csrf": csrf, "batch": p["id"]})
    assert fu.batch_progress(w.db) is None


def test_the_progress_bar_counts_what_failed_and_says_why(w):
    turn_on(w.db, at=outbox(w.db, w.x.did)[0]["accepted_at"] - dt.timedelta(hours=1))
    touched: list = []
    fu.send_now(w.db, w.s, actor="operator", step=1, touched=touched)
    assert touched == [(str(w.x.did), 1)] and fu.start_batch(w.db, touched, actor="operator")
    assert fu.start_batch(w.db, [], actor="operator") is None                  # a Send that set nothing going: no bar
    w.db.run("UPDATE engine_followups SET status='failed', send_now=false, error='OpenRouter error 401: API key expired.' "
             "WHERE draft_id=%s", (w.x.did,))
    p = fu.batch_progress(w.db)
    assert (p["sent"], p["failed"], p["finished"], p["headline"]) == (0, 1, True, "Finished: 0 sent, 1 failed")
    assert p["failed_items"][0]["step"] == 1 and "API key expired" in p["failed_items"][0]["reason"]
    page = TestClient(create_app(w.rt)).get("/followups").text
    assert "Why 1 failed" in page and 'data-bar="fu-failed" style="--s: 0.0000; --f: 1.0000"' in page
