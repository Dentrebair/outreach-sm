"""Message lifecycle: creation, versioned edits, approval and its invalidation.

The approval binds to a SHA-256 content hash over recipient, sender mailbox, subject, body,
signature and footer. Any edit creates a new version and invalidates the active approval;
the pre-send check recomputes the hash from stored fields and refuses on any mismatch.
"""
from __future__ import annotations

from dentrebair.persistence.db import J, Database
from dentrebair.policies.outreach_rules import content_hash

EDITABLE = ("DRAFT", "NEEDS_OPERATOR", "APPROVAL_REQUIRED", "APPROVED", "EVALUATION_FAILED")


class MessageStateError(Exception):
    pass


def _mailbox_address(c, mailbox_id) -> str:
    return c.execute("SELECT address FROM mailboxes WHERE id=%s", (mailbox_id,)).fetchone()["address"]


def recompute_hash(db: Database, message_id: str) -> str:
    with db.tx() as c:
        m = c.execute("SELECT * FROM messages WHERE id=%s", (message_id,)).fetchone()
        return content_hash(m["recipient"], _mailbox_address(c, m["mailbox_id"]), m["subject"], m["body"], m["signature"], m["footer"],
                            m["image_sha256"])


def create_message(db: Database, *, opportunity_id: str, contact_id: str, contact_email_id: str | None, thread_id: str,
                   mailbox_id: str, recipient: str, subject: str, body: str, signature: str, footer: str, status: str,
                   evaluation: dict | None, evaluation_passed: bool, revision_count: int, claims: list, created_by: str,
                   sequence_step: int = 0) -> str:
    with db.tx() as c:
        h = content_hash(recipient, _mailbox_address(c, mailbox_id), subject, body, signature, footer)
        row = c.execute(
            "INSERT INTO messages(opportunity_id, contact_id, contact_email_id, thread_id, mailbox_id, sequence_step, recipient, subject, "
            "body, signature, footer, content_hash, status, evaluation, evaluation_hash, evaluation_passed, revision_count, claims, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,lower(%s),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (opportunity_id, contact_id, contact_email_id, thread_id, mailbox_id, sequence_step, recipient, subject, body, signature,
             footer, h, status, J(evaluation) if evaluation else None, h if evaluation is not None else None, evaluation_passed,
             revision_count, J(claims), created_by)).fetchone()
        c.execute("INSERT INTO message_versions(message_id, version, subject, body, content_hash, edited_by) VALUES (%s,1,%s,%s,%s,%s)",
                  (row["id"], subject, body, h, created_by))
    return str(row["id"])


def edit_message(db: Database, message_id: str, *, subject: str, body: str, actor: str) -> str:
    """Operator edit: new version, approval invalidated, evaluation reset. Returns the new content hash."""
    with db.tx() as c:
        m = c.execute("SELECT * FROM messages WHERE id=%s FOR UPDATE", (message_id,)).fetchone()
        if m is None:
            raise MessageStateError("message not found")
        if m["status"] not in EDITABLE:
            raise MessageStateError(f"message in status {m['status']} cannot be edited")
        h = content_hash(m["recipient"], _mailbox_address(c, m["mailbox_id"]), subject, body, m["signature"], m["footer"], m["image_sha256"])
        if h == m["content_hash"]:
            return h
        version = m["version"] + 1
        c.execute("UPDATE message_approvals SET status='INVALIDATED', invalidated_reason=%s WHERE message_id=%s AND status='ACTIVE'",
                  (f"edited to version {version} by {actor}", message_id))
        c.execute("UPDATE messages SET subject=%s, body=%s, content_hash=%s, version=%s, status='DRAFT', evaluation_passed=false, "
                  "updated_at=now() WHERE id=%s", (subject, body, h, version, message_id))
        c.execute("INSERT INTO message_versions(message_id, version, subject, body, content_hash, edited_by) VALUES (%s,%s,%s,%s,%s,%s)",
                  (message_id, version, subject, body, h, actor))
        c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'message:edit','message',%s,"
                  "jsonb_build_object('version',%s::int))", (actor, message_id, version))
        c.execute("INSERT INTO feedback(target_type, target_id, category, label, comment, actor) VALUES "
                  "('message',%s,'OPERATOR_EDIT',NULL,%s,%s)",
                  (message_id, f"v{m['version']} -> v{version}\n--- before ---\n{m['subject']}\n{m['body']}\n--- after ---\n{subject}\n{body}"[:8000], actor))
    return h


def set_image(db: Database, message_id: str, asset_id: str | None, actor: str) -> str:
    """Attach (asset_id) or remove (None) the infographic. New version; approval invalidated; evaluation reset."""
    with db.tx() as c:
        m = c.execute("SELECT * FROM messages WHERE id=%s FOR UPDATE", (message_id,)).fetchone()
        if m["status"] not in EDITABLE:
            raise MessageStateError(f"message in status {m['status']} cannot be changed")
        sha = None
        if asset_id:
            a = c.execute("SELECT sha256 FROM message_assets WHERE id=%s AND message_id=%s", (asset_id, message_id)).fetchone()
            if a is None:
                raise MessageStateError("image does not belong to this message")
            sha = a["sha256"]
        c.execute("UPDATE message_assets SET status='REPLACED' WHERE message_id=%s AND status='ACTIVE'", (message_id,))
        if asset_id:
            c.execute("UPDATE message_assets SET status='ACTIVE' WHERE id=%s", (asset_id,))
        h = content_hash(m["recipient"], _mailbox_address(c, m["mailbox_id"]), m["subject"], m["body"], m["signature"], m["footer"], sha)
        if h == m["content_hash"]:
            if sha is None and not m["image_waived"]:
                # No image was attached (e.g. every attempt failed review): record the operator's text-only decision.
                c.execute("UPDATE messages SET image_waived=true, updated_at=now() WHERE id=%s", (message_id,))
                c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'message:image_waived','message',%s,'{}')",
                          (actor, message_id))
            return h
        version = m["version"] + 1
        c.execute("UPDATE message_approvals SET status='INVALIDATED', invalidated_reason=%s WHERE message_id=%s AND status='ACTIVE'",
                  (f"image {'replaced' if sha else 'removed'} by {actor}", message_id))
        c.execute("UPDATE messages SET image_sha256=%s, image_waived=%s, content_hash=%s, version=%s, status='DRAFT', evaluation_passed=false, "
                  "updated_at=now() WHERE id=%s", (sha, sha is None, h, version, message_id))
        c.execute("INSERT INTO message_versions(message_id, version, subject, body, content_hash, edited_by) VALUES (%s,%s,%s,%s,%s,%s)",
                  (message_id, version, m["subject"], m["body"], h, actor))
        c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'message:image','message',%s,"
                  "jsonb_build_object('image_sha256',%s::text,'version',%s::int))", (actor, message_id, sha, version))
    return h


def active_asset(db: Database, message_id: str) -> dict | None:
    return db.one("SELECT * FROM message_assets WHERE message_id=%s AND status='ACTIVE'", (message_id,))


def record_evaluation(db: Database, message_id: str, evaluation: dict, passed: bool, evaluated_hash: str) -> None:
    with db.tx() as c:
        m = c.execute("SELECT content_hash, status FROM messages WHERE id=%s FOR UPDATE", (message_id,)).fetchone()
        if m["content_hash"] != evaluated_hash:
            raise MessageStateError("message changed during evaluation; re-evaluate")
        status = "APPROVAL_REQUIRED" if passed else "NEEDS_OPERATOR"
        c.execute("UPDATE messages SET evaluation=%s, evaluation_hash=%s, evaluation_passed=%s, status=%s, updated_at=now() WHERE id=%s",
                  (J(evaluation), evaluated_hash, passed, status, message_id))


def approve(db: Database, message_id: str, actor: str, *, jurisdiction_ack: bool = False, kind: str = "OPERATOR") -> str:
    with db.tx() as c:
        m = c.execute("SELECT * FROM messages WHERE id=%s FOR UPDATE", (message_id,)).fetchone()
        if m is None:
            raise MessageStateError("message not found")
        if m["status"] != "APPROVAL_REQUIRED":
            raise MessageStateError(f"only messages awaiting approval can be approved (status {m['status']})")
        if not m["evaluation_passed"] or m["evaluation_hash"] != m["content_hash"]:
            raise MessageStateError("message has not passed evaluation in its current form")
        c.execute("UPDATE message_approvals SET status='INVALIDATED', invalidated_reason='superseded' WHERE message_id=%s AND status='ACTIVE'",
                  (message_id,))
        row = c.execute("INSERT INTO message_approvals(message_id, content_hash, approved_by, approval_kind, jurisdiction_ack) "
                        "VALUES (%s,%s,%s,%s,%s) RETURNING id", (message_id, m["content_hash"], actor, kind, jurisdiction_ack)).fetchone()
        c.execute("UPDATE messages SET status='APPROVED', updated_at=now() WHERE id=%s", (message_id,))
        c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'message:approve','message',%s,"
                  "jsonb_build_object('hash',%s::text,'kind',%s::text))", (actor, message_id, m["content_hash"], kind))
    return str(row["id"])


def reject(db: Database, message_id: str, actor: str, reason: str, category: str = "OPERATOR_REJECTION",
           status: str = "REJECTED") -> None:
    with db.tx() as c:
        c.execute("UPDATE message_approvals SET status='INVALIDATED', invalidated_reason=%s WHERE message_id=%s AND status='ACTIVE'",
                  (f"{status.lower()} by {actor}", message_id))
        c.execute("UPDATE messages SET status=%s, updated_at=now() WHERE id=%s AND status NOT IN ('SENT','QUEUED')", (status, message_id))
        c.execute("INSERT INTO feedback(target_type, target_id, category, comment, actor) VALUES ('message',%s,%s,%s,%s)",
                  (message_id, category, reason, actor))
        c.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,%s,'message',%s,jsonb_build_object('reason',%s::text))",
                  (actor, f"message:{status.lower()}", message_id, reason))


def active_approval(db: Database, message_id: str) -> dict | None:
    return db.one("SELECT * FROM message_approvals WHERE message_id=%s AND status='ACTIVE'", (message_id,))
