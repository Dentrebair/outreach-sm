"""D-100: today's daily limits, used and left, for the list page and the Send buttons.

The limits themselves are enforced where the work happens (the LinkedIn sender, the LinkedIn check, the email lookup and
the email sender); this module only counts against the same rules so the operator can see what is left.

LinkedIn and ReachHunt counts reset at midnight UTC (the database day the senders use); emails reset on the sending
day in SENDING_TIMEZONE, as the mailbox counters do.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from dentrebair.config import HARD_MAX_GLOBAL, HARD_MAX_PER_MAILBOX
from dentrebair.engine.config import EngineConfig
from dentrebair.execution.mailboxes import sending_day
from dentrebair.persistence.db import Database


@dataclass(frozen=True)
class Limit:
    key: str            # linkedin_requests, emails, linkedin_checks (email lookups have no cap, D-106)
    label: str
    used: int
    cap: int
    short: str = ""                 # D-138: the list page's compact name
    since: dt.datetime | None = None    # D-138: when "today" began for this count (it resets a day later)

    @property
    def left(self) -> int:
        return max(0, self.cap - self.used)

    @property
    def reached(self) -> bool:
        return self.left == 0


def _count(db: Database, sql: str) -> int:
    return int(db.one(sql)["n"])


def today(db: Database, cfg: EngineConfig, settings, *, dry_run: bool) -> dict[str, Limit]:
    start = "date_trunc('day', now())"
    li_since = db.one(f"SELECT {start} AS s")["s"].astimezone(dt.timezone.utc)
    li = _count(db, f"SELECT count(*) AS n FROM engine_linkedin_outreach WHERE inviting_at >= {start}")
    checks = _count(db, f"SELECT count(*) AS n FROM engine_linkedin_outreach WHERE started_at >= {start}")
    day = sending_day(settings.sending_timezone)
    mail_since = dt.datetime.combine(day, dt.time(), ZoneInfo(settings.sending_timezone))
    sent = int(db.one("SELECT COALESCE(SUM(sent_count), 0) AS n FROM mailbox_daily_counters WHERE day=%s AND dry_run=%s",
                      (day, dry_run))["n"])
    per_box = min(settings.daily_limit_per_mailbox, HARD_MAX_PER_MAILBOX)
    boxes = sum(min(int(m["daily_limit"]), per_box) for m in
                db.all("SELECT daily_limit FROM mailboxes WHERE status='ACTIVE' AND daily_limit > 0"))
    email_cap = min(boxes, settings.daily_global_email_limit, HARD_MAX_GLOBAL)
    return {l.key: l for l in (
        Limit("linkedin_requests", "LinkedIn connection requests", li, cfg.linkedin.send.max_requests_per_day,
              "LinkedIn requests", li_since),
        Limit("emails", "Emails", sent, email_cap, "Emails", mail_since),
        Limit("linkedin_checks", "LinkedIn checks on ReachHunt", checks, cfg.linkedin.max_checks_per_day,
              "LinkedIn checks", li_since))}
