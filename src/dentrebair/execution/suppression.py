"""Global suppression list, shared by every mailbox. Matches email, domain, contact and LinkedIn profile URL."""
from __future__ import annotations

import re

from dentrebair.persistence.db import Database

OPT_OUT_RE = re.compile(
    r"\b(unsubscribe|opt[\s-]?out|remove me|take me off|stop (emailing|contacting|sending)|do not (contact|email)|"
    r"don'?t (contact|email)|no more emails|not interested,? (please )?(stop|remove))\b", re.IGNORECASE)


def is_opt_out(text: str) -> bool:
    # Only consider the new part of a reply, not the quoted original (which contains our own footer).
    fresh = re.split(r"\n\s*(On .+wrote:|-----Original Message-----|>)", text or "", maxsplit=1)[0]
    return bool(OPT_OUT_RE.search(fresh[:3000]))


def is_suppressed(db: Database, *, email: str | None = None, contact_id: str | None = None,
                  linkedin_url: str | None = None) -> dict | None:
    email = (email or "").strip().lower() or None
    domain = email.split("@", 1)[1] if email and "@" in email else None
    return db.one(
        "SELECT * FROM suppressions WHERE (%s::text IS NOT NULL AND lower(email)=%s) OR (%s::text IS NOT NULL AND lower(domain)=%s) "
        "OR (%s::uuid IS NOT NULL AND contact_id=%s) OR (%s::text IS NOT NULL AND linkedin_url=%s) LIMIT 1",
        (email, email, domain, domain, contact_id, contact_id, linkedin_url, linkedin_url))


def suppress(db: Database, *, reason: str, source: str, email: str | None = None, contact_id: str | None = None,
             domain: str | None = None, linkedin_url: str | None = None) -> None:
    """Suppress the address and, when known, the contact and their LinkedIn profile, then cancel pending sends."""
    with db.tx() as c:
        if contact_id and not linkedin_url:
            row = c.execute("SELECT linkedin_url FROM contacts WHERE id=%s", (contact_id,)).fetchone()
            linkedin_url = row["linkedin_url"] if row else None
        c.execute("INSERT INTO suppressions(email, domain, linkedin_url, contact_id, reason, source) VALUES (%s,%s,%s,%s,%s,%s)",
                  ((email or "").lower() or None, (domain or "").lower() or None, linkedin_url, contact_id, reason, source))
        targets = []
        if contact_id:
            targets.append(("contact_id=%s", contact_id))
        if email:
            targets.append(("lower(recipient)=%s", email.lower()))
        for cond, val in targets:
            c.execute(f"UPDATE messages SET status='CANCELLED', updated_at=now() WHERE {cond} AND status IN "
                      "('DRAFT','APPROVAL_REQUIRED','APPROVED','NEEDS_OPERATOR','QUEUED')", (val,))
            c.execute(f"UPDATE message_approvals SET status='INVALIDATED', invalidated_reason='recipient suppressed' "
                      f"WHERE status='ACTIVE' AND message_id IN (SELECT id FROM messages WHERE {cond})", (val,))
        if contact_id:
            c.execute("UPDATE threads SET status='SUPPRESSED' WHERE contact_id=%s", (contact_id,))
        c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'suppress','contact',%s,"
                  "jsonb_build_object('email',%s::text,'reason',%s::text))", (source, contact_id, email, reason))
