"""`dentrebair engine ...`: source, import, research, exception, work and status for the new pipeline. Nothing here sends,
except D-063's LinkedIn route (`engine linkedin --send`, and `engine work`): the connection request, first message and
email the operator approved, only while live sending is permitted."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dentrebair.config import get_policy


def _runtime(db):
    from dentrebair.engine.runtime import build_engine, email_verifier, image_generator, reachhunt_provider
    from dentrebair.telemetry.usage import UsageRecorder
    return build_engine(db, usage=UsageRecorder(db, get_policy()), email=email_verifier(), image=image_generator(),
                        reachhunt=reachhunt_provider(db=db))


def _campaign(db, cfg, a) -> str:
    from dentrebair.engine.repo import create_campaign
    from dentrebair.engine.tasks import start_campaign
    if a.campaign:
        return a.campaign
    cid = create_campaign(db, a.name or f"{a.term} in {a.city}", cfg, actor=a.actor)
    start_campaign(db, cid, a.actor)
    return cid


def cmd_source(a) -> None:
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.sourcing import maps_search_task
    from dentrebair.engine.tasks import enqueue
    from dentrebair.persistence.db import get_db
    db = get_db()
    cid = _campaign(db, EngineConfig.load(get_policy()), a)
    tid, created = enqueue(db, maps_search_task(cid, term=a.term, city=a.city, country=a.country, max_places=a.max))
    print(json.dumps({"campaign": cid, "task": tid, "created": created}, indent=2))


def cmd_import(a) -> None:
    from dentrebair.engine.sourcing import import_csv
    from dentrebair.persistence.db import get_db
    report = import_csv(get_db(), a.campaign, Path(a.file).read_text(encoding="utf-8"))
    print(json.dumps(report.__dict__, indent=2))


def cmd_research(a) -> None:
    """Queue research for screened companies that have none yet (companies screened before Phase 2, for example)."""
    from dentrebair.engine.research import queue_research
    from dentrebair.persistence.db import get_db
    print(json.dumps(queue_research(get_db(), a.campaign, retry_failed=a.retry_failed), indent=2))


def cmd_exception(a) -> None:
    """D-048 (b): let a below-threshold opportunity be enriched; routing then runs for its company."""
    from dentrebair.engine.playbooks import mark_exception
    from dentrebair.persistence.db import get_db
    db = get_db()
    rt = _runtime(db)
    from dentrebair.engine.runtime import after_routing
    o = db.one("SELECT campaign_id, company_id FROM engine_opportunities WHERE id=%s", (a.opportunity,))
    if o is None:
        sys.exit("no opportunity with that ID")
    decision = mark_exception(db, rt.budget, rt.cfg, a.opportunity, a.reason, actor=a.actor)
    print(json.dumps(after_routing(db, decision, str(o["campaign_id"]), str(o["company_id"])), indent=2, default=str))


def cmd_verify(a) -> None:
    """Queue verification for researched companies with no pending playbook (catches companies a failed task left behind)."""
    from dentrebair.engine.verification import queue_verification
    from dentrebair.persistence.db import get_db
    db = get_db()
    rows = db.all("SELECT c.id, c.name FROM engine_campaign_companies cc JOIN engine_companies c ON c.id=cc.company_id "
                  "WHERE cc.campaign_id=%s AND c.state='researched'", (a.campaign,))
    print(json.dumps({r["name"]: queue_verification(db, a.campaign, str(r["id"])) for r in rows}, indent=2, default=str))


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
                print("reachhunt email lookups:", json.dumps(looked, default=str))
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
    """D-062: move ReachHunt email lookups on by one step (None when ReachHunt is not configured)."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.email_lookup import run_lookups
    from dentrebair.engine.runtime import email_verifier, reachhunt_provider
    rh = reachhunt_provider(db=db)
    return None if rh is None else run_lookups(db, EngineConfig.load(get_policy()), rh, verifier=email_verifier())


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


def _followups(db) -> dict:
    """D-112: queue the writing of every email follow-up due within five minutes (the operator sends them)."""
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.followups import queue_due
    from dentrebair.engine.sending import EngineSender
    from dentrebair.orchestrator.runtime import build_runtime
    return queue_due(db, EngineSender(build_runtime(db=db), EngineConfig.load(get_policy())))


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
    out["reachhunt"] = _lookups(db) or "not configured (ENRICHMENT_PROVIDER=reachhunt and REACHHUNT_API_KEY)"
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
            "SELECT c.id, c.name, c.state, c.termination_reason, c.identity_status, c.industry, a.score, a.coverage, a.route "
            "FROM engine_campaign_companies cc JOIN engine_companies c ON c.id=cc.company_id "
            "LEFT JOIN LATERAL (SELECT * FROM engine_company_assessments x WHERE x.company_id=c.id ORDER BY version DESC LIMIT 1) a ON TRUE "
            "WHERE cc.campaign_id=%s ORDER BY a.score DESC NULLS LAST, c.name", (k["id"],))
        for r in rows:
            score = "-" if r["score"] is None else f"{r['score']}"
            print(f"  {r['name'][:40]:<40} {r['state']:<10} {r['route'] or '':<22} score {score:<5} cov {r['coverage'] or '-'} "
                  f"{r['termination_reason'] or ''} {'(identity: review)' if r['identity_status'] != 'confirmed' else ''}")
            for o in db.all("SELECT id, title, category, score, coverage, enrichment_eligible, exception_by FROM engine_opportunities "
                            "WHERE company_id=%s AND campaign_id=%s ORDER BY score DESC NULLS LAST", (r["id"], k["id"])):
                flag = (" (enrichment eligible)" if o["enrichment_eligible"] else
                        f" ({o['exception_by']} exception)" if o["exception_by"] else "")
                print(f"      opportunity {o['id']}: {o['title'][:60]} [{o['category']}] "
                      f"score {o['score'] if o['score'] is not None else '-'} cov {o['coverage']}{flag}")
                for g in db.all("SELECT severity, kind, status, item FROM engine_intelligence_gaps WHERE opportunity_id=%s "
                                "AND severity IN ('critical','material') ORDER BY severity, seq", (o["id"],)):
                    print(f"        gap [{g['severity']}, {g['kind'] or 'no kind'}, {g['status']}]: {g['item'][:70]}")
                for run in db.all("SELECT playbook_id, playbook_version, status, outcome, cost_usd FROM engine_playbook_runs "
                                  "WHERE opportunity_id=%s ORDER BY created_at", (o["id"],)):
                    print(f"        playbook {run['playbook_id']} v{run['playbook_version']}: {run['status']} "
                          f"{run['outcome'] or ''} ${run['cost_usd']}")
            ns = db.one("SELECT nothing_solid FROM engine_company_research WHERE company_id=%s AND campaign_id=%s "
                        "ORDER BY version DESC LIMIT 1", (r["id"], k["id"]))
            if ns and ns["nothing_solid"]:
                print(f"      nothing solid: {ns['nothing_solid']['reason'][:100]}")


def add_parser(sub: argparse._SubParsersAction) -> None:
    e = sub.add_parser("engine", help="new pipeline: source, import, research, exception, verify, work, status")
    es = e.add_subparsers(dest="engine_cmd", required=True)
    s = es.add_parser("source", help="queue a Google Maps search (creates and starts a campaign unless --campaign is given)")
    s.add_argument("--term", required=True)
    s.add_argument("--city", required=True)
    s.add_argument("--country", required=True, help="two-letter code, e.g. AE")
    s.add_argument("--max", type=int, default=5, help="places to read (each about $0.01)")
    s.add_argument("--campaign")
    s.add_argument("--name")
    s.add_argument("--actor", default="cli-operator")
    s.set_defaults(fn=cmd_source)
    s = es.add_parser("import", help="import companies from CSV (name, country, website | place_id, city, phone)")
    s.add_argument("file")
    s.add_argument("--campaign", required=True)
    s.set_defaults(fn=cmd_import)
    s = es.add_parser("research", help="queue research for screened companies in a campaign that have none yet")
    s.add_argument("--campaign", required=True)
    s.add_argument("--retry-failed", action="store_true", help="also give a new task to companies whose research failed")
    s.set_defaults(fn=cmd_research)
    s = es.add_parser("exception", help="let a below-threshold opportunity get a playbook (D-048), then route it")
    s.add_argument("--opportunity", required=True)
    s.add_argument("--reason", required=True)
    s.add_argument("--actor", default="cli-operator")
    s.set_defaults(fn=cmd_exception)
    s = es.add_parser("verify", help="queue verification for researched companies in a campaign")
    s.add_argument("--campaign", required=True)
    s.set_defaults(fn=cmd_verify)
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
