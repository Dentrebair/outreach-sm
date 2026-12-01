"""Mailbox registry, round-robin allocation and daily counters."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from dentrebair.config import HARD_MAX_PER_MAILBOX
from dentrebair.persistence.db import Database


def sending_day(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()


def sync_mailboxes(rt) -> list[dict]:
    """Create/update mailbox rows from config. Authorisation is never granted here; the operator does that."""
    limit = min(rt.settings.daily_limit_per_mailbox, HARD_MAX_PER_MAILBOX)
    for mb in rt.policy.get("sending.mailboxes") or []:
        ref = rt.settings.mailbox_provider_ref(mb["env_id"])
        rt.db.run(
            "INSERT INTO mailboxes(key, address, display_name, provider_ref, daily_limit) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (key) DO UPDATE SET address=EXCLUDED.address, display_name=EXCLUDED.display_name, "
            "provider_ref=COALESCE(EXCLUDED.provider_ref, mailboxes.provider_ref), daily_limit=LEAST(mailboxes.daily_limit, EXCLUDED.daily_limit)",
            (mb["key"], mb["address"], mb.get("display_name"), ref, limit))
    return list_mailboxes(rt.db)


def list_mailboxes(db: Database) -> list[dict]:
    return db.all("SELECT * FROM mailboxes ORDER BY key")


def counts_today(db: Database, day: date, dry_run: bool) -> dict[str, int]:
    rows = db.all("SELECT mailbox_id, sent_count FROM mailbox_daily_counters WHERE day=%s AND dry_run=%s", (day, dry_run))
    return {str(r["mailbox_id"]): int(r["sent_count"]) for r in rows}


def assign_mailbox(db: Database, contact_id: str) -> tuple[str, str]:
    """Return (mailbox_id, thread_id). Existing conversations keep their mailbox; new ones rotate."""
    with db.tx() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('mailbox-assign'))")
        t = c.execute("SELECT id, mailbox_id FROM threads WHERE contact_id=%s AND channel='email'", (contact_id,)).fetchone()
        if t:
            return str(t["mailbox_id"]), str(t["id"])
        mb = c.execute("SELECT id FROM mailboxes WHERE status='ACTIVE' AND daily_limit > 0 "
                       "ORDER BY last_assigned_at ASC NULLS FIRST, key LIMIT 1").fetchone()
        if not mb:
            raise RuntimeError("no active mailbox available for allocation")
        c.execute("UPDATE mailboxes SET last_assigned_at=clock_timestamp() WHERE id=%s", (mb["id"],))
        t = c.execute("INSERT INTO threads(contact_id, mailbox_id) VALUES (%s,%s) RETURNING id", (contact_id, mb["id"])).fetchone()
        return str(mb["id"]), str(t["id"])


def set_mailbox_status(db: Database, mailbox_id: str, status: str, reason: str, actor: str) -> None:
    db.run("UPDATE mailboxes SET status=%s, status_reason=%s WHERE id=%s", (status, reason, mailbox_id))
    db.run("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,%s,'mailbox',%s,jsonb_build_object('reason',%s::text))",
           (actor, f"mailbox:{status}", str(mailbox_id), reason))


def authorise_mailbox(db: Database, mailbox_id: str, actor: str, authorised: bool = True) -> None:
    db.run("UPDATE mailboxes SET authorised=%s, authorised_by=%s, authorised_at=now() WHERE id=%s", (authorised, actor, mailbox_id))
    db.run("INSERT INTO audit_log(actor, action, target_type, target_id) VALUES (%s,%s,'mailbox',%s)",
           (actor, "mailbox:authorise" if authorised else "mailbox:deauthorise", str(mailbox_id)))


def set_daily_limit(db: Database, mailbox_id: str, limit: int, actor: str) -> None:
    if not 0 <= limit <= HARD_MAX_PER_MAILBOX:
        raise ValueError(f"mailbox limit must be 0..{HARD_MAX_PER_MAILBOX}")
    db.run("UPDATE mailboxes SET daily_limit=%s WHERE id=%s", (limit, mailbox_id))
    db.run("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'mailbox:limit','mailbox',%s,jsonb_build_object('limit',%s::int))",
           (actor, str(mailbox_id), limit))
