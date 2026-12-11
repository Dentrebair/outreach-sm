"""D-065: the worker runs the new pipeline: queued tasks every tick, the LinkedIn step once per poll_minutes."""
from __future__ import annotations

from types import SimpleNamespace

from dentrebair import cli
from dentrebair.engine import cli as ecli
from dentrebair.engine import tasks


def test_worker_runs_tasks_every_tick_and_linkedin_hourly(monkeypatch):
    queue = ["t1", "t2"]
    calls = {"linkedin": 0}
    rt = SimpleNamespace(budget=None, gateway=None, handlers={}, cfg=SimpleNamespace(lease_seconds=60))
    monkeypatch.setattr(ecli, "_runtime", lambda db: rt)
    monkeypatch.setattr(tasks, "recover_stale", lambda db, budget: [])
    monkeypatch.setattr(tasks, "run_one", lambda *a, **k: (queue.pop(0), SimpleNamespace(value="completed")) if queue else None)

    def step(db):
        calls["linkedin"] += 1
        return {}
    for name in ("_linkedin_checks", "_lookups", "_outreach"):
        monkeypatch.setattr(ecli, name, step)

    loop = cli.EngineLoop(db=None)
    first = loop.tick(now=10_000)
    assert [x for x in first if x.startswith("engine task")] == ["engine task t1 completed", "engine task t2 completed"]
    assert calls["linkedin"] == 3                                   # checks, lookups, outreach: once
    queue.append("t3")
    second = loop.tick(now=10_000 + 120)                             # two minutes later: tasks yes, LinkedIn no
    assert "engine task t3 completed" in second and calls["linkedin"] == 3
    loop.tick(now=10_000 + 3600)                                     # an hour later: LinkedIn again
    assert calls["linkedin"] == 6
