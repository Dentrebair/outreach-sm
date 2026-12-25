"""Command-line entry point: `dentrebair <command>`."""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from datetime import datetime, timezone

from dentrebair.config import get_policy, get_settings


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


def _sender(rt):
    from dentrebair.engine.config import EngineConfig
    from dentrebair.engine.sending import EngineSender
    return EngineSender(rt, EngineConfig.load(rt.policy))


def cmd_poll(a) -> None:
    from dentrebair.execution.monitor import MailboxMonitor
    rt = _rt()
    _print({"reconciled": _sender(rt).reconcile_pending(), "inbox": MailboxMonitor(rt).poll()})


def cmd_worker(a) -> None:
    """Long-running loop: the pipeline's tasks, LinkedIn steps, follow-ups, reconciling and mailbox polling."""
    w = Worker(_rt(), where="worker")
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
    """One pass of the worker: the pipeline's tasks, the LinkedIn steps and follow-ups, reconciling and mailbox polling. D-070: run by `dentrebair worker` or, on Railway, by a thread inside `dentrebair serve --with-worker`. Each
    pass records a heartbeat (`system_controls.worker_heartbeat`) so the pages can say when work was last taken."""

    def __init__(self, rt, *, where: str = "worker") -> None:
        from dentrebair.execution.monitor import MailboxMonitor
        self.rt, self.where = rt, where
        self.sender, self.mon = _sender(rt), MailboxMonitor(rt)
        self.engine = EngineLoop(rt.db, background=where == "web")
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
            if not rt.repo.emergency_stopped():
                out += self.engine.tick()        # D-065: the pipeline's tasks and the LinkedIn step
            out.append(f"poll {self.mon.poll()} {self.sender.reconcile_pending()}")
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

    def __init__(self, db, max_tasks: int = 25, *, background: bool = False) -> None:
        self.db, self.max_tasks, self.rt, self.last_linkedin = db, max_tasks, None, 0.0
        # D-143: in the web service the tasks run on their own thread, so sending never waits for a pass of tasks
        self.background, self._pass = background, None
        if background:
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dentrebair-tasks")
            self._lanes = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dentrebair-lane")   # D-144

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
                if self.background and self.db.one("SELECT 1 FROM engine_send_batch_waits WHERE outcome IS NULL LIMIT 1"):
                    WAKE.set()                     # D-143: a company may now have its drafts; send it without waiting

        lanes = max(1, min(self.rt.cfg.parallel_tasks, self.max_tasks))
        with ThreadPoolExecutor(max_workers=lanes) as pool:
            for f in [pool.submit(lane, n) for n in range(lanes)]:
                f.result()
        return out

    def _tasks(self, run_one) -> list[str]:
        """A pass of tasks: inline, or (background) started on the task thread when the last pass has finished, whose
        lines are reported then. A finished pass that ran tasks wakes the loop, so the next one starts at once."""
        if not self.background:
            return self._run_tasks(run_one)
        out: list[str] = []
        if self._pass is not None:
            if not self._pass.done():
                return out
            try:
                out = self._pass.result()
            except Exception as exc:  # noqa: BLE001  a failed pass is reported, the next one still starts
                out = [f"engine tasks error: {type(exc).__name__}: {exc}"[:300]]

        def run() -> list[str]:
            lines = self._run_tasks(run_one)
            if lines:
                WAKE.set()
            return lines

        self._pass = self._pool.submit(run)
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
        out += self._tasks(run_one)

        def email_lane() -> list[str]:
            lines = []
            handed = ecli._send_waits(self.db)        # D-143: Send selected companies whose drafts are now written
            if handed:
                lines.append("send waits " + json.dumps(handed, default=str))
            sent = ecli._send_batches(self.db)        # D-135: Send selected emails, each pass
            if sent:
                lines.append("send batches " + json.dumps(sent, default=str))
            return lines

        def linkedin_lane() -> list[str]:
            step = {"checks": ecli._linkedin_checks(self.db), "lookups": ecli._lookups(self.db), "outreach": ecli._outreach(self.db),
                    "followups": ecli._followups(self.db)}
            return ["linkedin " + json.dumps(step, default=str)]

        lanes = [email_lane]
        minutes = EngineConfig.load(get_policy()).linkedin.send.poll_minutes
        if now - self.last_linkedin >= minutes * 60:
            self.last_linkedin = now
            lanes.append(linkedin_lane)
        if self.background and len(lanes) > 1:
            # D-144: the email lane and the LinkedIn lane side by side. Email sends take the send-counters lock and an
            # idempotency key; a LinkedIn request takes its own lock and is read again under it (linkedin_send)
            futures = [self._lanes.submit(lane) for lane in lanes]
            for f in futures:
                try:
                    out += f.result()
                except Exception as exc:  # noqa: BLE001  one lane's failure never stops the other
                    out.append(f"engine lane error: {type(exc).__name__}: {exc}"[:300])
        else:
            for lane in lanes:
                out += lane()
        return out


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
    elif a.provider == "fullenrich":                 # D-120: the docs' free test contact, so this costs nothing
        import time
        from dentrebair.integrations.fullenrich.client import TEST_CONTACT, FullEnrichClient, best_work_email
        if not s.fullenrich_api_key:
            sys.exit("FULLENRICH_API_KEY not set")
        c = FullEnrichClient(s.fullenrich_api_key.get_secret_value())
        before = c.credits()
        job = c.start("dentrebair check", [{**TEST_CONTACT, "custom": {"lookup_id": "check"}}])
        res = None
        for _ in range(24):                            # up to 2 minutes; the test contact answers quickly
            res = c.result(job)
            if res is not None:
                break
            time.sleep(5)
        item = ((res or {}).get("data") or [{}])[0]
        _print({"credits_before": before, "status": (res or {}).get("status") or "still running after 2 minutes",
                "top_level_keys": sorted(res or {}), "item_keys": sorted(item), "contact_info_keys": sorted(item.get("contact_info") or {}),
                "custom_echoed": item.get("custom"), "best_work_email": best_work_email(item) if item else None,
                "cost": (res or {}).get("cost"), "credits_after": c.credits()})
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

    sub.add_parser("poll", help="reconcile uncertain sends and read replies/bounces").set_defaults(fn=cmd_poll)
    s = sub.add_parser("worker", help="run the pipeline, LinkedIn steps, follow-ups and mailbox monitoring in a loop")
    s.add_argument("--interval", type=int, default=120)
    s.add_argument("--once", action="store_true")
    s.set_defaults(fn=cmd_worker)

    s = sub.add_parser("check", help="verify a provider integration with one real call")
    s.add_argument("provider", choices=["search", "openrouter", "hostinger", "fullenrich"])
    s.add_argument("--query")
    s.set_defaults(fn=cmd_check)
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

    from dentrebair.engine.cli import add_parser as add_engine_parser
    add_engine_parser(sub)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
