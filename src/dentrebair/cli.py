"""Command-line entry point: `dentrebair <command>`."""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dentrebair.config import ROOT, get_policy, get_settings


def _rt():
    from dentrebair.orchestrator.runtime import build_runtime
    from dentrebair.telemetry.tracing import init_tracing
    s = get_settings()
    init_tracing("dentrebair-agent", s.phoenix_project_name, s.otel_exporter_otlp_endpoint, s.telemetry_log_payloads)
    return build_runtime()


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_init(a) -> None:
    from dentrebair.execution.mailboxes import sync_mailboxes
    from dentrebair.persistence.db import get_db
    print("applied migrations:", get_db().migrate() or "none")
    rt = _rt()
    for m in sync_mailboxes(rt):
        print(f"mailbox {m['address']}: id={m['provider_ref'] or 'NOT SET'} authorised={m['authorised']} status={m['status']}")


def cmd_mailboxes(a) -> None:
    from dentrebair.execution.mailboxes import authorise_mailbox, sync_mailboxes
    s = get_settings()
    if a.action == "discover":
        if not s.hostinger_mail_api_token:
            sys.exit("HOSTINGER_MAIL_API_TOKEN is not set")
        from dentrebair.integrations.hostinger.client import HostingerMailClient
        me = HostingerMailClient(s.hostinger_mail_api_token.get_secret_value()).me()
        print("Mailboxes this token can manage (put the IDs in .env):")
        for m in me.get("mailboxes", []):
            print(f"  {m['address']}: {m['resourceId']}")
        return
    rt = _rt()
    if a.action == "health":
        from dentrebair.execution.monitor import MailboxMonitor
        _print(MailboxMonitor(rt).check_health())
    elif a.action == "authorise":
        row = rt.db.one("SELECT id FROM mailboxes WHERE address=%s", (a.address,))
        if not row:
            sys.exit("unknown mailbox; run `dentrebair init` first")
        authorise_mailbox(rt.db, str(row["id"]), a.actor)
        print(f"authorised {a.address}")
    else:
        _print(sync_mailboxes(rt))


def cmd_campaign(a) -> None:
    from dentrebair.schemas.campaign import CampaignParams
    rt = _rt()
    if a.action == "create":
        data = json.loads(Path(a.params).read_text()) if a.params else {}
        data.setdefault("industry", a.industry or "general")
        params = CampaignParams(**data)
        cid = rt.repo.create_campaign(a.name or data.get("name", "campaign"), params.model_dump(mode="json"), params.sending_mode.value,
                                      params.daily_send_limit)
        print(cid)
    elif a.action in ("start", "pause", "stop"):
        rt.repo.set_campaign_status(a.id, {"start": "RUNNING", "pause": "PAUSED", "stop": "STOPPED"}[a.action], a.actor)
        print("ok")
    else:
        for c in rt.repo.list_campaigns():
            print(f"{c['id']}  {c['status']:<9} {c['mode']:<18} {c['name']}")


def cmd_import(a) -> None:
    from dentrebair.persistence.excel import import_workbook
    _print(import_workbook(_rt(), a.campaign, a.file, actor=a.actor))


def cmd_export(a) -> None:
    from dentrebair.persistence.excel import export_workbook
    print(export_workbook(_rt(), a.campaign, Path(a.out) if a.out else None))


def cmd_run(a) -> None:
    from dentrebair.orchestrator.runner import Orchestrator
    _print(Orchestrator(_rt()).run_campaign(a.campaign, discover_companies=not a.no_discovery, max_prospects=a.max))


def cmd_send_due(a) -> None:
    from dentrebair.execution.service import ExecutionService
    reports = ExecutionService(_rt()).send_due(a.campaign)
    _print([{"message": r.message_id, "status": r.status, "detail": r.detail[:200]} for r in reports])


def cmd_poll(a) -> None:
    from dentrebair.execution.monitor import MailboxMonitor
    from dentrebair.execution.service import ExecutionService
    rt = _rt()
    _print({"reconciled": ExecutionService(rt).reconcile_pending(), "inbox": MailboxMonitor(rt).poll()})


def cmd_worker(a) -> None:
    """Long-running loop: run active campaigns, send what is due, reconcile, poll mailboxes."""
    w = Worker(_rt(), discover=not a.no_discovery, where="worker")
    print(f"worker started (interval {a.interval}s); Ctrl+C to stop")
    while True:
        try:
            for line in w.tick():
                print(line)
        except KeyboardInterrupt:
            raise
        except Exception as exc:   # noqa: BLE001  keep the loop alive
            print("worker error:", type(exc).__name__, exc, file=sys.stderr)
        if a.once:
            break
        time.sleep(a.interval)


class Worker:
    """One pass of the worker: old campaigns, due sends, the new pipeline's tasks and hourly LinkedIn step, mailbox
    polling. D-070: run by `dentrebair worker` or, on Railway, by a thread inside `dentrebair serve --with-worker`. Each
    pass records a heartbeat (`system_controls.worker_heartbeat`) so the pages can say when work was last taken."""

    def __init__(self, rt, *, discover: bool = True, where: str = "worker") -> None:
        from dentrebair.execution.monitor import MailboxMonitor
        from dentrebair.execution.service import ExecutionService
        from dentrebair.orchestrator.runner import Orchestrator
        self.rt, self.discover, self.where = rt, discover, where
        self.orch, self.ex, self.mon = Orchestrator(rt), ExecutionService(rt), MailboxMonitor(rt)
        self.engine = EngineLoop(rt.db)
        self.last_health = 0.0

    def tick(self) -> list[str]:
        rt, out, error = self.rt, [], None
        started = datetime.now(timezone.utc)
        try:
            if time.time() - self.last_health > 3600:
                self.mon.check_health()
                self.last_health = time.time()
            if rt.usage is not None:
                for al in rt.usage.check_all():
                    out.append(f"USAGE ALERT: {al['service']} has used {al['percent']}% of its budget "
                               f"({float(al['used']):,.2f} of {float(al['budget']):,.2f} {al['unit']})")
            if attestation_due(rt):
                passed, tail = run_control_tests(rt, "worker")
                out.append(f"controls {'PASSED' if passed else 'FAILED (sending paused until they pass)'} {tail}")
            stopped = rt.repo.emergency_stopped()
            if not stopped:
                for c in rt.db.all("SELECT id FROM campaigns WHERE status='RUNNING' AND name NOT LIKE 'bench:%%'"):
                    out.append(f"campaign {c['id']} {self.orch.run_campaign(str(c['id']), discover_companies=self.discover)}")
                for r in self.ex.send_due():
                    out.append(f"send {r.message_id} {r.status} {r.detail[:120]}")
                out += self.engine.tick()        # D-065: the new pipeline's tasks, and the hourly LinkedIn step
            out.append(f"poll {self.mon.poll()} {self.ex.reconcile_pending()}")
            if rt.enrichment.asynchronous:
                from dentrebair.execution.reachhunt_sync import sync_all
                out.append(f"reachhunt {sync_all(rt)}")
        except KeyboardInterrupt:
            raise
        except Exception as exc:   # keep the loop alive; the error is in the trace and printed here
            error = f"{type(exc).__name__}: {exc}"[:300]
            print("worker error:", error, file=sys.stderr)
        finished = datetime.now(timezone.utc)
        beat = {"at": finished.isoformat(), "started": started.isoformat(), "where": self.where, "error": error,
                "tasks": sum(1 for line in out if line.startswith("engine task ")), "emergency_stop": rt.repo.emergency_stopped()}
        from dentrebair.persistence.db import J
        try:
            rt.db.run("INSERT INTO system_controls(key, value, updated_by) VALUES ('worker_heartbeat', %s, %s) ON CONFLICT (key) "
                      "DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
                      (J(beat), self.where))
        except Exception as exc:  # noqa: BLE001  the database may be the thing that is down
            print("worker heartbeat not saved:", type(exc).__name__, exc, file=sys.stderr)
        return out


WAKE = __import__("threading").Event()         # D-081: Run on the board wakes the in-process worker at once


def wake_worker() -> None:
    WAKE.set()


def start_background_worker(interval: int) -> None:
    """D-070: the worker as a daemon thread of the web process, so one Railway service does both. D-081: it also runs
    at once when woken (Run on the board)."""
    import threading

    def loop() -> None:
        time.sleep(5)                     # let the web server come up first
        w = Worker(_rt(), where="web")
        while True:
            try:
                for line in w.tick():
                    print(line, flush=True)
            except Exception as exc:      # noqa: BLE001  never let the thread die
                print("worker error:", type(exc).__name__, exc, file=sys.stderr, flush=True)
            WAKE.wait(interval)
            WAKE.clear()

    threading.Thread(target=loop, name="dentrebair-worker", daemon=True).start()
    print(f"worker running inside the web service (every {interval}s)", flush=True)


class EngineLoop:
    """D-065: the worker runs the new pipeline. Every tick: queued research tasks (budget-bounded, as with
    `engine work`). Every engine.linkedin.send.poll_minutes (2, so every tick, D-080): LinkedIn checks, email lookups and
    outreach (as with `engine linkedin --loop`). The caller skips it under the emergency stop."""

    def __init__(self, db, max_tasks: int = 25) -> None:
        self.db, self.max_tasks, self.rt, self.last_linkedin = db, max_tasks, None, 0.0

    def _run_tasks(self, run_one) -> list[str]:
        """D-079: up to cfg.parallel_tasks tasks at once, max_tasks in all. Claims use FOR UPDATE SKIP LOCKED and spending
        takes a per-campaign lock, so parallel runs never share a task or overspend."""
        import threading
        from concurrent.futures import ThreadPoolExecutor
        lock, left, out = threading.Lock(), [self.max_tasks], []
        base = f"{socket.gethostname()}:{os.getpid()}"

        def lane(n: int) -> None:
            while True:
                with lock:
                    if left[0] <= 0:
                        return
                    left[0] -= 1
                done = run_one(self.db, self.rt.gateway, self.rt.handlers, owner=f"{base}:{n}",
                               lease_seconds=self.rt.cfg.lease_seconds)
                if done is None:
                    return
                with lock:
                    out.append(f"engine task {done[0]} {done[1].value}")

        lanes = max(1, min(self.rt.cfg.parallel_tasks, self.max_tasks))
        with ThreadPoolExecutor(max_workers=lanes) as pool:
            for f in [pool.submit(lane, n) for n in range(lanes)]:
                f.result()
        return out

    def tick(self, now: float | None = None) -> list[str]:
        import json
        from dentrebair.config import get_policy
        from dentrebair.engine import cli as ecli
        from dentrebair.engine.config import EngineConfig
        from dentrebair.engine.tasks import recover_stale, run_one
        now = now or time.time()
        out: list[str] = []
        if self.rt is None:
            self.rt = ecli._runtime(self.db)
        recovered = recover_stale(self.db, self.rt.budget)
        if recovered:
            out.append(f"engine: recovered {len(recovered)} stale task(s)")
        out += self._run_tasks(run_one)
        minutes = EngineConfig.load(get_policy()).linkedin.send.poll_minutes
        if now - self.last_linkedin >= minutes * 60:
            self.last_linkedin = now
            step = {"checks": ecli._linkedin_checks(self.db), "lookups": ecli._lookups(self.db), "outreach": ecli._outreach(self.db)}
            out.append("linkedin " + json.dumps(step, default=str))
        return out


def run_control_tests(rt, actor: str) -> tuple[bool, str]:
    """Run every critical control test; record the result as the attestation required for live/auto sending."""
    proc = subprocess.run([sys.executable, "-m", "pytest", "-m", "critical", "-p", "no:cacheprovider"], cwd=ROOT,
                          capture_output=True, text=True)
    import re
    lines = [ln for ln in proc.stdout.splitlines() if re.search(r"\d+ (passed|failed|error)", ln)]
    tail = lines[-1].strip("= ") if lines else (proc.stdout + proc.stderr)[-300:]
    passed = proc.returncode == 0 and bool(lines) and "failed" not in tail and "error" not in tail
    rt.repo.set_control("controls_attestation", {"passed": passed, "summary": tail}, actor)
    rt.db.run("INSERT INTO eval_runs(kind, config, summary, passed) VALUES ('controls_attestation','{}'::jsonb, %s, %s)",
              (json.dumps({"summary": tail}), passed))
    return passed, tail


def attestation_due(rt, now: datetime | None = None) -> bool:
    """The worker re-runs the control tests before the daily attestation lapses (hourly after a failure)."""
    att = rt.repo.get_control("controls_attestation")
    if not att:
        return True
    age = (now or datetime.now(timezone.utc)) - att["updated_at"]
    max_age = timedelta(days=int(rt.policy.get("sending.controls_attestation_max_age_days", 1)))
    return age > (max_age - timedelta(hours=4) if att["value"].get("passed") else timedelta(hours=1))


def cmd_verify_controls(a) -> None:
    passed, tail = run_control_tests(_rt(), a.actor)
    print(("PASSED: " if passed else "FAILED: ") + tail)
    sys.exit(0 if passed else 1)


def cmd_bench(a) -> None:
    from dentrebair.agents.evaluation.benchmark import load_cases, run_benchmark
    rt = _rt()
    tiers = a.tiers.split(",")
    variants = {m: {"model_overrides": {t: [m] for t in tiers}} for m in a.models.split(",")} if a.models else {"current": {}}
    summary = run_benchmark(rt, load_cases(a.cases), variants, datasets=tuple(a.datasets.split(",")))
    for name, v in summary["variants"].items():
        print(f"{name:<45} pass {v['pass_rate']:.0%}  errors {v['error_rate']:.0%}  latency {v['mean_latency_ms']} ms  cost ${v['total_cost_usd']:.4f}")
    print(f"details: evals/results/benchmark-{summary['run_id']}.json")


def cmd_learn(a) -> None:
    from dentrebair.agents.learning.loop import evaluate_proposal, failure_summary, propose_from_feedback
    rt = _rt()
    if a.action == "summary":
        _print(failure_summary(rt))
    elif a.action == "propose":
        print(propose_from_feedback(rt) or "no attributed feedback yet")
    elif a.action == "evaluate":
        _print(evaluate_proposal(rt, a.id))


def cmd_check(a) -> None:
    """One real call to a provider, printing response field names so mappings can be verified (no secrets printed)."""
    s = get_settings()
    if a.provider == "search":
        from dentrebair.integrations.search.base import SearchQuery
        from dentrebair.integrations.search.brave import BraveSearch
        from dentrebair.integrations.search.exa import ExaSearch
        if not s.search_api_key:
            sys.exit("SEARCH_API_KEY not set")
        q = SearchQuery(query=a.query or "Dentrebair", count=3)
        if s.search_provider == "exa":
            raw = ExaSearch(s.search_api_key.get_secret_value()).raw(q)
            res = raw.get("results") or []
            _print({"top_level_keys": sorted(raw), "result_keys": sorted(res[0]) if res else [], "results": len(res),
                    "cost_usd": (raw.get("costDollars") or {}).get("total"), "first": {k: res[0].get(k) for k in ("title", "url", "publishedDate")} if res else None,
                    "first_highlight": ((res[0].get("highlights") or [""])[0][:200]) if res else None})
        else:
            raw = BraveSearch(s.search_api_key.get_secret_value()).raw(q)
            res = (raw.get("web") or {}).get("results", [])
            _print({"top_level_keys": sorted(raw), "result_keys": sorted(res[0]) if res else [], "results": len(res)})
    elif a.provider == "openrouter":
        from dentrebair.integrations.openrouter.client import OpenRouterClient
        if not s.openrouter_api_key:
            sys.exit("OPENROUTER_API_KEY not set")
        c = OpenRouterClient(s.openrouter_api_key.get_secret_value())
        models = c.models()
        configured = {t: get_policy().get(f"models.{t}") for t in ("light", "reasoning", "evaluator")}
        report = {t: {m: (m in models and models[m].supports_structured_output) for m in ms} for t, ms in configured.items()}
        r = c.chat(model=configured["light"][0], messages=[{"role": "user", "content": "Reply with {\"ok\": true}"}], max_tokens=20)
        _print({"configured_models_available_with_structured_output": report, "usage_fields": sorted(r.raw_usage), "cost": r.cost_usd})
    elif a.provider == "hostinger":
        from dentrebair.integrations.hostinger.client import SENT_FOLDER, HostingerMailClient
        if not s.hostinger_mail_api_token:
            sys.exit("HOSTINGER_MAIL_API_TOKEN not set")
        c = HostingerMailClient(s.hostinger_mail_api_token.get_secret_value())
        me = c.me()
        out = {"mailboxes": [m["address"] for m in me.get("mailboxes", [])]}
        if me.get("mailboxes"):
            mid = me["mailboxes"][0]["resourceId"]
            page = c.list_messages(mid, SENT_FOLDER, per_page=1)
            out["sent_message_keys"] = sorted(page["data"][0]) if page.get("data") else []
            out["quota_keys"] = sorted(c.quota(mid))
        _print(out)


def cmd_reachhunt(a) -> None:
    rt = _rt()
    if not rt.enrichment.asynchronous:
        sys.exit("Set ENRICHMENT_PROVIDER=reachhunt and REACHHUNT_API_KEY first")
    from dentrebair.execution.reachhunt_sync import dm_candidates, sync_all
    if a.action == "sync":
        _print(sync_all(rt, a.actor))
    elif a.action == "status":
        counts = rt.db.all("SELECT enrichment_status, COUNT(*) AS n FROM contacts GROUP BY 1 ORDER BY 1")
        waiting = rt.db.one("SELECT COUNT(*) AS n FROM prospects WHERE state='AWAITING_ENRICHMENT'")["n"]
        _print({"contacts_by_enrichment_status": {r["enrichment_status"]: r["n"] for r in counts},
                "prospects_awaiting_enrichment": waiting, "approved_not_yet_in_dm_list": len(dm_candidates(rt)),
                "lists": {k: rt.enrichment.lists.peek(k) or "not created yet (created on first use)" for k in ("enrich", "dm")}})
    elif a.action == "check":
        accts = rt.enrichment.client.accounts()
        _print({"accounts": [{k: x.get(k) for k in ("platform", "status", "throttledUntil")} for x in accts],
                "linkedin_account_used_for_imports": bool(rt.enrichment.account_id())})


def cmd_serve(a) -> None:
    """Local by default. Listening beyond this machine (Railway: --host 0.0.0.0, PORT from the environment) needs the
    password login (D-065): OPERATOR_PASSWORD_HASH must be set."""
    import os
    import uvicorn
    from dentrebair.api.app import create_app
    rt = _rt()
    port = a.port or int(os.environ.get("PORT", "8000"))
    if a.host not in ("127.0.0.1", "localhost", "::1") and not rt.settings.operator_password_hash.strip():
        sys.exit("Set OPERATOR_PASSWORD_HASH (dentrebair hash-password) before listening beyond this machine")
    if a.with_worker:
        start_background_worker(a.interval)
    uvicorn.run(create_app(), host=a.host, port=port, log_level="info", proxy_headers=True, forwarded_allow_ips="*")


def cmd_hash_password(a) -> None:
    """D-065: prompt for the operator password and print the value for OPERATOR_PASSWORD_HASH (the password itself
    is never stored or printed)."""
    import getpass
    from dentrebair.api.auth import hash_password
    pw = getpass.getpass("New operator password (12 characters or more): ")
    if pw != getpass.getpass("Same password again: "):
        sys.exit("The two passwords differ; nothing printed")
    try:
        print(hash_password(pw))
    except ValueError as exc:
        sys.exit(str(exc))


def cmd_stop(a) -> None:
    _rt().repo.set_control("emergency_stop", {"active": a.state == "on"}, a.actor)
    print(f"emergency stop {a.state}")


def cmd_metrics(a) -> None:
    from dentrebair.telemetry.metrics import compute
    for m in compute(_rt().db, a.campaign):
        val = "-" if m["value"] is None else m["value"]
        print(f"{m['stage']:<16} {m['name']:<38} {val!s:<10} ({m['source']}: {m['numerator']} / {m['denominator']})")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="dentrebair", description="Business opportunity intelligence agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    actor = {"default": "cli-operator"}

    sub.add_parser("init", help="apply migrations and register configured mailboxes").set_defaults(fn=cmd_init)
    s = sub.add_parser("mailboxes", help="discover IDs, list, health-check or authorise mailboxes")
    s.add_argument("action", choices=["list", "discover", "health", "authorise"])
    s.add_argument("--address")
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_mailboxes)

    s = sub.add_parser("campaign", help="create/list/start/pause/stop campaigns")
    s.add_argument("action", choices=["list", "create", "start", "pause", "stop"])
    s.add_argument("--id")
    s.add_argument("--name")
    s.add_argument("--industry")
    s.add_argument("--params", help="JSON file with CampaignParams")
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_campaign)

    s = sub.add_parser("import-excel", aliases=["import"], help="import companies and contacts from .xlsx or .csv")
    s.add_argument("campaign")
    s.add_argument("file")
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_import)
    s = sub.add_parser("export-excel")
    s.add_argument("campaign")
    s.add_argument("--out")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("run", help="one pass of a RUNNING campaign (stages 1-5)")
    s.add_argument("campaign")
    s.add_argument("--no-discovery", action="store_true")
    s.add_argument("--max", type=int)
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("send-due", help="send approved messages (all checks apply)")
    s.add_argument("--campaign")
    s.set_defaults(fn=cmd_send_due)
    sub.add_parser("poll", help="reconcile uncertain sends and read replies/bounces").set_defaults(fn=cmd_poll)
    s = sub.add_parser("worker", help="run campaigns, sending and mailbox monitoring in a loop")
    s.add_argument("--interval", type=int, default=120)
    s.add_argument("--once", action="store_true")
    s.add_argument("--no-discovery", action="store_true")
    s.set_defaults(fn=cmd_worker)

    s = sub.add_parser("verify-controls", help="run critical control tests and record the attestation")
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_verify_controls)
    s = sub.add_parser("bench", help="benchmark models/prompts on labelled cases (no live web or sending)")
    s.add_argument("--cases", default=str(ROOT / "evals" / "cases"))
    s.add_argument("--models", help="comma-separated OpenRouter model ids; one variant per model")
    s.add_argument("--tiers", default="light,reasoning", help="tiers the --models replace")
    s.add_argument("--datasets", default="dev")
    s.set_defaults(fn=cmd_bench)
    s = sub.add_parser("learn")
    s.add_argument("action", choices=["summary", "propose", "evaluate"])
    s.add_argument("--id")
    s.set_defaults(fn=cmd_learn)
    s = sub.add_parser("check", help="verify a provider integration with one real call")
    s.add_argument("provider", choices=["search", "openrouter", "hostinger"])
    s.add_argument("--query")
    s.set_defaults(fn=cmd_check)
    s = sub.add_parser("reachhunt", help="sync found emails / DM audience with ReachHunt, show status, or check the key")
    s.add_argument("action", choices=["sync", "status", "check"])
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_reachhunt)
    s = sub.add_parser("serve", help="start the operator UI")
    s.add_argument("--host", default="127.0.0.1", help="0.0.0.0 on Railway (needs OPERATOR_PASSWORD_HASH)")
    s.add_argument("--port", type=int, default=0, help="default: $PORT, else 8000")
    s.add_argument("--with-worker", action="store_true", help="also run the worker in this process (Railway, D-070)")
    s.add_argument("--interval", type=int, default=120, help="seconds between worker passes with --with-worker")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("hash-password", help="print the OPERATOR_PASSWORD_HASH value for a new operator password")
    s.set_defaults(fn=cmd_hash_password)
    s = sub.add_parser("emergency-stop")
    s.add_argument("state", choices=["on", "off"])
    s.add_argument("--actor", **actor)
    s.set_defaults(fn=cmd_stop)
    s = sub.add_parser("metrics")
    s.add_argument("--campaign")
    s.set_defaults(fn=cmd_metrics)

    from dentrebair.engine.cli import add_parser as add_engine_parser
    add_engine_parser(sub)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
