"""Runs campaigns from the operator UI, one company at a time, in a background thread.

One thread per campaign at most. The orchestrator claims prospects one by one with leases, so this can run alongside
`dentrebair worker` without processing anything twice. Pausing or stopping the campaign (or the emergency stop) ends
the run after the current company.
"""
from __future__ import annotations

import threading
import traceback
from datetime import datetime, timezone

from dentrebair.orchestrator.runner import Orchestrator


class CampaignRunner:
    def __init__(self, runtime_factory):
        self._runtime = runtime_factory
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._status: dict[str, dict] = {}

    def is_running(self, campaign_id: str) -> bool:
        t = self._threads.get(campaign_id)
        return bool(t and t.is_alive())

    def start(self, campaign_id: str) -> bool:
        with self._lock:
            if self.is_running(campaign_id):
                return False
            self._status[campaign_id] = {"running": True, "started_at": datetime.now(timezone.utc), "summary": None, "error": None}
            t = threading.Thread(target=self._run, args=(campaign_id,), name=f"campaign-{campaign_id[:8]}", daemon=True)
            self._threads[campaign_id] = t
            t.start()
            return True

    def _run(self, campaign_id: str) -> None:
        status = self._status[campaign_id]
        try:
            status["summary"] = Orchestrator(self._runtime()).run_campaign(campaign_id, max_prospects=100_000)
        except Exception as exc:     # surfaced on the campaign page
            status["error"] = f"{type(exc).__name__}: {exc}"
            status["trace"] = traceback.format_exc(limit=5)
        finally:
            status["running"] = False
            status["finished_at"] = datetime.now(timezone.utc)

    def status(self, campaign_id: str) -> dict | None:
        s = self._status.get(campaign_id)
        return dict(s, running=self.is_running(campaign_id)) if s else None


def start_preview(runtime_factory, preview_id: str) -> threading.Thread:
    """A playbook preview takes about a minute (scope design, drafting, review); the page refreshes until it is done."""
    from dentrebair.agents import playbook_preview
    t = threading.Thread(target=playbook_preview.run, args=(runtime_factory(), preview_id), name=f"preview-{preview_id[:8]}", daemon=True)
    t.start()
    return t
