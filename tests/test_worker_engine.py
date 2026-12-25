"""D-065: the worker runs the new pipeline: queued tasks every tick, the LinkedIn steps once per poll_minutes (2, D-080)."""
from __future__ import annotations

from types import SimpleNamespace

from dentrebair import cli
from dentrebair.engine import cli as ecli
from dentrebair.engine import tasks


def test_worker_runs_tasks_and_the_linkedin_steps_every_two_minutes(monkeypatch):
    queue = ["t1", "t2"]
    calls = {"linkedin": 0, "batches": 0}
    rt = SimpleNamespace(budget=None, gateway=None, handlers={}, cfg=SimpleNamespace(lease_seconds=60, parallel_tasks=1))
    monkeypatch.setattr(ecli, "_runtime", lambda db: rt)
    monkeypatch.setattr(tasks, "recover_stale", lambda db, budget: [])
    monkeypatch.setattr(tasks, "run_one", lambda *a, **k: (queue.pop(0), SimpleNamespace(value="completed")) if queue else None)

    def step(db):
        calls["linkedin"] += 1
        return {}
    for name in ("_linkedin_checks", "_lookups", "_outreach", "_followups"):
        monkeypatch.setattr(ecli, name, step)

    def batches(db):
        calls["batches"] += 1
        return None
    monkeypatch.setattr(ecli, "_send_batches", batches)
    monkeypatch.setattr(ecli, "_send_waits", lambda db: None)      # D-143

    loop = cli.EngineLoop(db=None)
    first = loop.tick(now=10_000)
    assert [x for x in first if x.startswith("engine task")] == ["engine task t1 completed", "engine task t2 completed"]
    assert calls["linkedin"] == 4                                   # checks, lookups, outreach, follow-ups: once
    queue.append("t3")
    second = loop.tick(now=10_000 + 120)                             # D-080: two minutes later, LinkedIn steps again
    assert "engine task t3 completed" in second and calls["linkedin"] == 8
    loop.tick(now=10_000 + 150)                                      # sooner than poll_minutes: tasks only
    assert calls["linkedin"] == 8
    assert calls["batches"] == 3                                     # D-135: Send selected emails, every pass


def test_the_worker_runs_tasks_side_by_side_and_never_one_twice(monkeypatch):
    """D-079: parallel lanes share the tick's task limit; each claimed task runs once."""
    import threading
    import time as _t
    queue, lock, running, peak, ran = list(range(10)), threading.Lock(), [0], [0], []

    def run_one(*a, owner=None, **k):
        with lock:
            if not queue:
                return None
            t = queue.pop(0)
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        _t.sleep(0.05)
        with lock:
            running[0] -= 1
            ran.append((t, owner))
        return t, SimpleNamespace(value="completed")

    monkeypatch.setattr(tasks, "run_one", run_one)
    monkeypatch.setattr(tasks, "recover_stale", lambda *a: [])
    for name in ("_linkedin_checks", "_lookups", "_outreach", "_followups", "_send_batches", "_send_waits"):
        monkeypatch.setattr(ecli, name, lambda db: {})
    loop = cli.EngineLoop(db=None, max_tasks=8)
    loop.rt = SimpleNamespace(budget=None, gateway=None, handlers={}, cfg=SimpleNamespace(lease_seconds=60, parallel_tasks=4))
    out = loop.tick(now=0)
    assert sum(1 for line in out if line.startswith("engine task")) == 8 and len(queue) == 2   # the tick's limit holds
    assert peak[0] == 4 and len({t for t, _ in ran}) == 8 and len({o for _, o in ran}) == 4
