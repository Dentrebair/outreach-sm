"""Repository functions for audit, operator controls and campaigns.

Sending-related tables (messages, approvals, outbox, counters) are handled in
dentrebair.execution, next to the transactional logic that protects them.
"""
from __future__ import annotations

from typing import Any

from dentrebair.persistence.db import J, Database


class Repo:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------ audit & controls
    def audit(self, actor: str, action: str, target_type: str | None = None, target_id: str | None = None,
              details: dict | None = None) -> None:
        self.db.run("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,%s,%s,%s,%s)",
                    (actor, action, target_type, str(target_id) if target_id else None, J(details or {})))

    def get_control(self, key: str) -> dict | None:
        row = self.db.one("SELECT value, updated_by, updated_at FROM system_controls WHERE key=%s", (key,))
        return row

    def set_control(self, key: str, value: Any, actor: str) -> None:
        self.db.run("INSERT INTO system_controls(key, value, updated_by) VALUES (%s,%s,%s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
                    (key, J(value), actor))
        self.audit(actor, f"control:{key}", "system_controls", key, {"value": value})

    def emergency_stopped(self) -> bool:
        row = self.get_control("emergency_stop")
        return bool(row and row["value"].get("active"))

    # ------------------------------------------------------------ campaigns
    def create_campaign(self, name: str, params: dict, mode: str, daily_limit: int) -> str:
        row = self.db.one("INSERT INTO campaigns(name, params, mode, daily_send_limit) VALUES (%s,%s,%s,%s) RETURNING id",
                          (name, J(params), mode, daily_limit))
        return str(row["id"])
