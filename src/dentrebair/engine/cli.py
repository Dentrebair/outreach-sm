"""`dentrebair engine ...`: queue, work and status for the pipeline. Nothing here sends,
except D-063's LinkedIn route (`engine linkedin --send`, and `engine work`): the connection request, first message and
email the operator approved, only while live sending is permitted."""
from __future__ import annotations

import argparse
import json
import sys

from dentrebair.config import get_policy


def _runtime(db):
    from dentrebair.engine.runtime import build_engine, email_verifier, image_generator, reachhunt_provider
    from dentrebair.telemetry.usage import UsageRecorder
    return build_engine(db, usage=UsageRecorder(db, get_policy()), email=email_verifier(), image=image_generator(),
                        reachhunt=reachhunt_provider(db=db))


def cmd_outreach(a) -> None:
    """Queue buyer discovery for solved opportunities that have none (catches ones a failed task left behind)."""
    from dentrebair.engine.buyers import queue_buyer
    from dentrebair.persistence.db import get_db
    db = get_db()
    rows = db.all("SELECT DISTINCT ON (s.opportunity_id) s.opportunity_id, s.company_id, s.recommended, o.title FROM engine_solutions s "
                  "JOIN engine_opportunities o ON o.id=s.opportunity_id WHERE s.campaign_id=%s AND o.state='candidate' "
                  "ORDER BY s.opportunity_id, s.created_at DESC", (a.campaign,))
    print(json.dumps({r["title"]: queue_buyer(db, a.campaign, str(r["company_id"]), str(r["opportunity_id"]))
                      for r in rows if r["recommended"] != "no_change"}, indent=2, default=str))


def cmd_redraft(a) -> None:
    """D-057: queue a fresh model version of each draft (run `engine work` afterwards)."""
    from dentrebair.engine.drafts import DraftError, queue_redraft
    from dentrebair.persistence.db import get_db
    db = get_db()
    out = {}
    for did in a.draft:
        try:
            out[did] = queue_redraft(db, did, actor=a.actor)
        except DraftError as exc:
            out[did] = {"error": str(exc)}
    print(json.dumps(out, indent=2, default=str))


def cmd_image(a) -> None:
    """D-058: queue the workflow image (or a new one) for drafts (run `engine work` afterwards)."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.drafts import DraftError
    from dentrebair.engine.images import queue_image
    from dentrebair.persistence.db import get_db
    db, cfg, out = get_db(), EngineConfig.load(get_policy()), {}
    for did in a.draft:
        try:
            out[did] = queue_image(db, cfg, did, actor=a.actor)
        except DraftError as exc:
            out[did] = {"error": str(exc)}
    print(json.dumps(out, indent=2, default=str))


def cmd_rank(a) -> None:
    import datetime as dt
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.sales import metrics, rank
    from dentrebair.persistence.db import get_db
    db = get_db()
    print(json.dumps({"ranking": rank(db, a.campaign, EngineConfig.load(get_policy()), dt.date.today()), "metrics": metrics(db, a.campaign)},
                     indent=2, default=str))


def cmd_work(a) -> None:
    from dentrebair.engine.tasks import recover_stale, run_one
    from dentrebair.persistence.db import get_db
    db = get_db()
    rt = _runtime(db)
    print("providers:", json.dumps(rt.providers))
    recovered = recover_stale(db, rt.budget)
    if recovered:
        print(f"recovered {len(recovered)} stale task(s)")
    for _ in range(a.max_tasks):
        out = run_one(db, rt.gateway, rt.handlers, lease_seconds=rt.cfg.lease_seconds, campaign_id=a.campaign)
        if out is None:
            print("queue empty")
            checked = _linkedin_checks(db)
            if checked is not None:
                print("linkedin checks:", json.dumps(checked, default=str))
            looked = _lookups(db)
            if looked is not None:
                print("email lookups:", json.dumps(looked, default=str))
            sent = _outreach(db)
            if sent is not None:
                print("linkedin outreach:", json.dumps(sent, default=str))
            if (checked or {}).get("texts_queued"):      # a buyer just confirmed for LinkedIn: write their texts now
                continue
            return
        tid, status = out
        t = db.one("SELECT kind, termination_reason, result, last_error FROM engine_research_tasks WHERE id=%s", (tid,))
        summary = {k: v for k, v in (t["result"] or {}).items() if k not in ("notes",)}
        print(f"{t['kind']:<16} {status.value:<14} {t['termination_reason'] or '':<22} {json.dumps(summary, default=str)[:300]}")
        if t["last_error"] and status.value != "completed":
            print(f"  error: {t['last_error'][:300]}")
    print(f"stopped after {a.max_tasks} tasks")


def _lookups(db) -> dict | None:
    """D-062: move ReachHunt email lookups on by one step; D-120: then FullEnrich's, which take over what ReachHunt
    could not find (or everything, when ReachHunt is not set up). None when neither is configured."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.email_lookup import hand_over, run_fullenrich, run_lookups
    from dentrebair.engine.runtime import email_verifier, fullenrich_provider, reachhunt_provider
    cfg = EngineConfig.load(get_policy())
    rh, fe = reachhunt_provider(db=db), fullenrich_provider()
    fe_on = fe is not None and cfg.buyers.fullenrich.enabled
    if rh is None and not fe_on:
        return None
    out: dict = {}
    if rh is not None:
        out = run_lookups(db, cfg, rh, verifier=email_verifier(), fallback=fe_on)
    elif fe_on:
        out["handed_to_fullenrich"] = hand_over(db)
    if fe_on:
        out["fullenrich"] = run_fullenrich(db, cfg, fe)
    return out


def _linkedin_checks(db) -> dict | None:
    """D-063: move LinkedIn checks on by one step (None when ReachHunt is not configured)."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.linkedin import run_checks
    from dentrebair.engine.runtime import email_verifier, reachhunt_provider
    rh = reachhunt_provider(db=db)
    return None if rh is None else run_checks(db, EngineConfig.load(get_policy()), rh, verifier=email_verifier())


def _outreach(db) -> dict | None:
    """D-063 (L3): move approved LinkedIn-route prospects on by one step (None when ReachHunt is not configured)."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.linkedin_send import run_outreach
    from dentrebair.engine.runtime import email_verifier, reachhunt_provider
    from dentrebair.engine.sending import EngineSender
    from dentrebair.orchestrator.runtime import build_runtime
    rh = reachhunt_provider(db=db)
    if rh is None:
        return None
    cfg = EngineConfig.load(get_policy())
    return run_outreach(db, cfg, rh, EngineSender(build_runtime(db=db), cfg, verifier=email_verifier()))


def _send_batches(db) -> dict | None:
    """D-135: send the emails of Send selected batches, finding an address first where there is none (every pass).
    None when nothing is open."""
    if db.one("SELECT 1 FROM engine_send_batch_items WHERE channel='email' AND outcome IS NULL LIMIT 1") is None:
        return None
    from dentrebair.engine import send_batches
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.email_lookup import find_now
    from dentrebair.engine.runtime import email_verifier, fullenrich_provider, reachhunt_provider
    from dentrebair.engine.sending import EngineSender, SendError
    from dentrebair.orchestrator.runtime import build_runtime
    cfg = EngineConfig.load(get_policy())
    verifier = email_verifier()
    sender = EngineSender(build_runtime(db=db), cfg, verifier=verifier)
    rh, fe = reachhunt_provider(db=db), fullenrich_provider()

    def send(draft_id: str) -> str:
        p = sender.preview(draft_id)
        rep = sender.send(draft_id, mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, jurisdiction_ack=False,
                          actor=send_batches.ACTOR)
        if rep.status in ("BLOCKED", "LIMIT_REACHED", "DUPLICATE"):
            raise SendError("not sent: " + (rep.detail or rep.status.lower()))
        if rep.status == "FAILED":
            raise SendError("not sent: the mail service refused it (" + (rep.detail or "")[:300] + ")")
        return {"SENT": "sent", "DRY_RUN_RECORDED": "dry_run"}.get(rep.status, "unconfirmed")

    def lookup(opportunity_id: str, contact_id: str) -> dict:
        return find_now(db, cfg, rh, verifier, opportunity_id=opportunity_id, contact_id=contact_id,
                        actor=send_batches.ACTOR, fe=fe)

    return send_batches.run(db, send, lookup, fullenrich_on=fe is not None and cfg.buyers.fullenrich.enabled)


def _send_waits(db) -> dict | None:
    """D-143: send every company Send selected started without drafts, once its drafts are written (every pass).
    None when nothing waits."""
    if db.one("SELECT 1 FROM engine_send_batch_waits WHERE outcome IS NULL LIMIT 1") is None:
        return None
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.runtime import email_verifier, reachhunt_provider
    from dentrebair.engine.send_selected import advance_waits
    from dentrebair.engine.sending import EngineSender, SendError
    from dentrebair.orchestrator.runtime import build_runtime
    cfg, deps = EngineConfig.load(get_policy()), []

    def outreach():
        if not deps:
            rh = reachhunt_provider(db=db)
            if rh is None:
                raise SendError("not sent: ReachHunt is not configured, so nothing can go on LinkedIn")
            deps.append((rh, EngineSender(build_runtime(db=db), cfg, verifier=email_verifier())))
        return deps[0]

    return advance_waits(db, cfg, outreach)


def _followups(db) -> dict:
    """D-112: queue the writing of every email follow-up due within five minutes (the operator sends them). D-124: then
    send the ones the operator asked to go now, once written."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.followups import queue_due, send_flagged
    from dentrebair.engine.sending import EngineSender
    from dentrebair.orchestrator.runtime import build_runtime
    sender = EngineSender(build_runtime(db=db), EngineConfig.load(get_policy()))
    out = queue_due(db, sender)
    out["sent_now"] = send_flagged(db, sender)
    return out


def cmd_linkedin(a) -> None:
    """D-063: decide LinkedIn or email for each chosen buyer. --queue-existing first queues buyers chosen before the
    check existed (open opportunities not yet sent). Then every open check moves on one step; run it again later
    for people ReachHunt is still adding."""
    from dentrebair.engine.linkedin import queue_existing
    from dentrebair.persistence.db import get_db
    db = get_db()
    out: dict = {}
    if a.queue_existing:
        out["queued"] = queue_existing(db, campaign_id=a.campaign)
    if a.loop:                                # L3: keep the 4-hour waits moving until stopped (Ctrl-C)
        import time
        from dentrebair.engine.config import EngineConfig
        minutes = max(5, a.every) if a.every else EngineConfig.load(get_policy()).linkedin.send.poll_minutes
        while True:
            out = {"at": __import__("datetime").datetime.now().isoformat(timespec="seconds"), "checks": _linkedin_checks(db),
                   "lookups": _lookups(db), "outreach": _outreach(db)}
            print(json.dumps(out, default=str), flush=True)
            time.sleep(minutes * 60)
    out["checks"] = _linkedin_checks(db) or "not configured (ENRICHMENT_PROVIDER=reachhunt and REACHHUNT_API_KEY)"
    if a.send:
        out["outreach"] = _outreach(db)
    if a.texts:                               # L2: note and first message for LinkedIn-route drafts that have none
        from dentrebair.engine.linkedin_texts import queue_if_planned
        out["texts_queued"] = [r["opportunity_id"] for r in db.all(
            "SELECT DISTINCT opportunity_id FROM engine_linkedin_outreach WHERE route='linkedin'")
            if (queue_if_planned(db, str(r["opportunity_id"])) or {}).get("queued")]
    out["routes"] = db.all("SELECT co.name AS company, ct.full_name AS buyer, l.state, l.route, l.reason, l.waiting_for, l.credits "
                           "FROM engine_linkedin_outreach l JOIN engine_contacts ct ON ct.id=l.contact_id "
                           "JOIN engine_opportunities o ON o.id=l.opportunity_id JOIN engine_companies co ON co.id=o.company_id "
                           "WHERE (%s::uuid IS NULL OR o.campaign_id=%s::uuid) ORDER BY l.created_at", (a.campaign, a.campaign))
    print(json.dumps(out, indent=2, default=str))


def cmd_emails(a) -> None:
    """D-062: find buyers' emails. --retry runs steps 1 and 2 again for contact-pending buyers (published address,
    Reacher's patterns); a real failure queues ReachHunt. Then every open ReachHunt lookup moves on one step."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.email_lookup import retry_pending
    from dentrebair.engine.runtime import email_verifier, reachhunt_provider
    from dentrebair.persistence.db import get_db
    db, cfg = get_db(), EngineConfig.load(get_policy())
    out: dict = {}
    if a.retry:
        rh_on = reachhunt_provider(db=db) is not None and cfg.buyers.reachhunt.enabled
        out["retry"] = retry_pending(db, cfg, email_verifier(), reachhunt=rh_on, campaign_id=a.campaign)
    out["lookups"] = _lookups(db) or "not configured (REACHHUNT_API_KEY or FULLENRICH_API_KEY)"
    print(json.dumps(out, indent=2, default=str))


def cmd_status(a) -> None:
    from dentrebair.persistence.db import get_db
    db = get_db()
    camps = db.all("SELECT * FROM engine_research_campaigns WHERE (%s::uuid IS NULL OR id=%s::uuid) ORDER BY created_at DESC LIMIT 5",
                   (a.campaign, a.campaign))
    for k in camps:
        spent = {r["stage"]: float(r["s"]) for r in db.all(
            "SELECT stage, SUM(amount) AS s FROM budget_ledger WHERE scope='engine' AND kind='cost_usd' AND engine_campaign_id=%s "
            "GROUP BY stage", (k["id"],))}
        tasks = {r["status"]: r["n"] for r in db.all(
            "SELECT status, count(*) AS n FROM engine_research_tasks WHERE campaign_id=%s GROUP BY status", (k["id"],))}
        print(f"\n{k['name']} ({k['id']}) {k['status']}{' - ' + k['pause_reason'] if k['pause_reason'] else ''}")
        print(f"  spend by stage (USD): {json.dumps(spent)}; research pool {k['budget_usd']}, sourcing pool {k['sourcing_budget_usd']}")
        print(f"  tasks: {json.dumps(tasks)}")
        rows = db.all(
            "SELECT c.id, c.name, c.state, c.termination_reason, c.identity_status FROM engine_campaign_companies cc "
            "JOIN engine_companies c ON c.id=cc.company_id WHERE cc.campaign_id=%s ORDER BY cc.added_at, c.name", (k["id"],))
        for r in rows:
            print(f"  {r['name'][:40]:<40} {r['state']:<10} {r['termination_reason'] or ''} "
                  f"{'(identity: review)' if r['identity_status'] != 'confirmed' else ''}")
            for o in db.all("SELECT id, title, score, state FROM engine_opportunities WHERE company_id=%s AND campaign_id=%s "
                            "ORDER BY score DESC NULLS LAST", (r["id"], k["id"])):
                print(f"      opportunity {o['id']}: {o['title'][:60]} {o['state']} "
                      f"score {o['score'] if o['score'] is not None else '-'}")


def add_parser(sub: argparse._SubParsersAction) -> None:
    e = sub.add_parser("engine", help="the pipeline: outreach, redraft, image, rank, work, emails, linkedin, status")
    es = e.add_subparsers(dest="engine_cmd", required=True)
    s = es.add_parser("outreach", help="queue buyer discovery and drafting for solved opportunities in a campaign")
    s.add_argument("--campaign", required=True)
    s.set_defaults(fn=cmd_outreach)
    s = es.add_parser("redraft", help="queue a fresh model version of drafts (D-057); then run `engine work`")
    s.add_argument("draft", nargs="+")
    s.add_argument("--actor", default="operator")
    s.set_defaults(fn=cmd_redraft)
    s = es.add_parser("image", help="queue the workflow image (or a new one) for drafts (D-058); then run `engine work`")
    s.add_argument("draft", nargs="+")
    s.add_argument("--actor", default="operator")
    s.set_defaults(fn=cmd_image)
    s = es.add_parser("rank", help="ranked companies (30-day tier, then score) and FR-08 metrics for a campaign")
    s.add_argument("--campaign", required=True)
    s.set_defaults(fn=cmd_rank)
    s = es.add_parser("work", help="run queued tasks until the queue is empty")
    s.add_argument("--campaign")
    s.add_argument("--max-tasks", type=int, default=50)
    s.set_defaults(fn=cmd_work)
    s = es.add_parser("emails", help="find buyers' emails: --retry steps 1-2 for contact-pending buyers, then move ReachHunt lookups on (D-062)")
    s.add_argument("--campaign")
    s.add_argument("--retry", action="store_true", help="check the published address and Reacher's patterns again first")
    s.set_defaults(fn=cmd_emails)
    s = es.add_parser("linkedin", help="decide LinkedIn or email for each chosen buyer (D-063): free search, activity filter, add lead")
    s.add_argument("--campaign")
    s.add_argument("--queue-existing", action="store_true", help="also check buyers chosen before the LinkedIn check existed")
    s.add_argument("--texts", action="store_true",
                   help="queue the LinkedIn note and first message for LinkedIn-route drafts without them; then run `engine work`")
    s.add_argument("--send", action="store_true",
                   help="L3: move approved prospects on one step (request, first message on acceptance, email when no answer)")
    s.add_argument("--loop", action="store_true",
                   help="repeat the checks, email lookups and --send until stopped, every engine.linkedin.send.poll_minutes (2)")
    s.add_argument("--every", type=int, default=0, metavar="MINUTES", help="with --loop: another interval, at least 5 minutes")
    s.set_defaults(fn=cmd_linkedin)
    s = es.add_parser("status", help="campaign spend, tasks and screened companies")
    s.add_argument("--campaign")
    s.set_defaults(fn=cmd_status)


if __name__ == "__main__":
    sys.exit("run as: dentrebair engine ...")
