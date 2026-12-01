"""Mail transport abstraction used only by the execution service and mailbox monitor.

HostingerTransport talks to the live Mail API. DryRunTransport never makes a network call.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import StrEnum

from dentrebair.integrations.hostinger.client import (SENT_FOLDER, FolderMessage, HostingerError, HostingerMailClient,
                                                      MessageRef, SendRequest)
from dentrebair.policies.evidence import normalise


class SendStatus(StrEnum):
    ACCEPTED = "ACCEPTED"        # provider accepted for delivery (NOT confirmed delivery)
    FAILED = "FAILED"            # definitely not sent
    UNCERTAIN = "UNCERTAIN"      # may or may not have been accepted: reconcile before any retry
    DRY_RUN = "DRY_RUN"


@dataclass
class SendOutcome:
    status: SendStatus
    detail: str = ""
    retryable: bool = False


@dataclass
class SentCopy:
    uid: int
    message_id: str | None
    date: str


@dataclass
class InboundMessage:
    uid: int
    folder: str
    date: str
    from_address: str | None
    from_name: str | None
    subject: str | None
    message_id: str | None
    in_reply_to: str | None
    to: list[str] = field(default_factory=list)


class MailTransport(ABC):
    is_live: bool

    @abstractmethod
    def send(self, mailbox_ref: str, payload: dict) -> SendOutcome: ...

    @abstractmethod
    def find_sent(self, mailbox_ref: str, recipient: str, subject: str, body: str, since: date) -> SentCopy | None: ...

    @abstractmethod
    def list_new(self, mailbox_ref: str, folder: str, after_uid: int, since: date) -> list[InboundMessage]: ...

    @abstractmethod
    def get_text(self, mailbox_ref: str, folder: str, uid: int) -> str: ...

    @abstractmethod
    def get_source(self, mailbox_ref: str, folder: str, uid: int) -> str: ...

    @abstractmethod
    def health(self, mailbox_ref: str) -> dict: ...


def _body_matches(sent_text: str, body: str) -> bool:
    a, b = normalise(sent_text), normalise(body)
    probe = b[:200]
    return bool(probe) and probe in a


class HostingerTransport(MailTransport):
    is_live = True

    def __init__(self, client: HostingerMailClient):
        self.client = client

    def send(self, mailbox_ref: str, payload: dict) -> SendOutcome:
        ref = payload.get("in_reply_to")
        req = SendRequest(to=[payload["to"]], subject=payload["subject"], text=payload["text"], html=payload.get("html"),
                          displayName=payload.get("display_name"), attachments=payload.get("attachments") or None,
                          inReplyTo=MessageRef(uid=ref["uid"], folder=ref["folder"]) if ref else None)
        try:
            self.client.send(mailbox_ref, req)
        except HostingerError as exc:
            if exc.ambiguous:
                return SendOutcome(SendStatus.UNCERTAIN, str(exc))
            return SendOutcome(SendStatus.FAILED, str(exc), retryable=exc.retryable)
        return SendOutcome(SendStatus.ACCEPTED, "204 accepted for delivery")

    def find_sent(self, mailbox_ref: str, recipient: str, subject: str, body: str, since: date) -> SentCopy | None:
        # Search fields subject/from/to/cc/body are OR-combined by the API, so search by `to` + date
        # and match subject and body locally.
        data = self.client.search_messages(mailbox_ref, SENT_FOLDER, {"to": recipient, "since": since.isoformat()}, per_page=100)
        for raw in data.get("data", []):
            m = FolderMessage.model_validate(raw)
            if (m.subject or "").strip() != subject.strip():
                continue
            if not any(a.address.lower() == recipient.lower() for a in m.to):
                continue
            text = self.client.get_text(mailbox_ref, SENT_FOLDER, m.uid).get("text", "")
            if _body_matches(text, body):
                return SentCopy(uid=m.uid, message_id=m.messageId, date=m.date)
        return None

    def list_new(self, mailbox_ref: str, folder: str, after_uid: int, since: date) -> list[InboundMessage]:
        out: list[InboundMessage] = []
        page = 1
        while page <= 20:
            data = self.client.search_messages(mailbox_ref, folder, {"since": since.isoformat(), "uid": f"{after_uid + 1}:*"},
                                               page=page, per_page=100, sort="uid")
            rows = [FolderMessage.model_validate(r) for r in data.get("data", [])]
            for m in rows:
                if m.uid <= after_uid:
                    continue
                out.append(InboundMessage(uid=m.uid, folder=folder, date=m.date,
                                          from_address=m.from_.address if m.from_ else None,
                                          from_name=m.from_.name if m.from_ else None, subject=m.subject,
                                          message_id=m.messageId, in_reply_to=m.inReplyTo,
                                          to=[a.address for a in m.to]))
            pag = data.get("pagination") or {}
            if page >= int(pag.get("totalPages") or 1):
                break
            page += 1
        return out

    def get_text(self, mailbox_ref: str, folder: str, uid: int) -> str:
        return self.client.get_text(mailbox_ref, folder, uid).get("text", "")

    def get_source(self, mailbox_ref: str, folder: str, uid: int) -> str:
        return self.client.get_source(mailbox_ref, folder, uid)

    def health(self, mailbox_ref: str) -> dict:
        me = self.client.me()
        refs = {m["resourceId"]: m["address"] for m in me.get("mailboxes", [])}
        if mailbox_ref not in refs:
            return {"ok": False, "reason": "token cannot manage this mailbox"}
        quota = self.client.quota(mailbox_ref)
        pct = quota.get("totalPercentage")
        ok = not (quota.get("supported") and pct is not None and pct >= 95)
        return {"ok": ok, "address": refs[mailbox_ref], "storage_pct": pct,
                "reason": None if ok else "mailbox storage nearly full", "checked_at": datetime.now(timezone.utc).isoformat()}


class DryRunTransport(MailTransport):
    """Records what would be sent. Makes no network calls."""

    is_live = False

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def send(self, mailbox_ref: str, payload: dict) -> SendOutcome:
        self.sent.append((mailbox_ref, payload))
        return SendOutcome(SendStatus.DRY_RUN, "dry run: not sent")

    def find_sent(self, *a, **k) -> SentCopy | None:
        return None

    def list_new(self, *a, **k) -> list[InboundMessage]:
        return []

    def get_text(self, *a, **k) -> str:
        return ""

    def get_source(self, *a, **k) -> str:
        return ""

    def health(self, mailbox_ref: str) -> dict:
        return {"ok": True, "reason": "dry run"}


BOUNCE_FROM = re.compile(r"(mailer-daemon|postmaster|mail delivery (subsystem|system))", re.IGNORECASE)
BOUNCE_SUBJECT = re.compile(r"(undeliver|delivery status notification \(failure\)|returned mail|delivery has failed|"
                            r"mail delivery failed|failure notice|could not be delivered)", re.IGNORECASE)


def looks_like_bounce(msg: InboundMessage) -> bool:
    return bool(BOUNCE_FROM.search((msg.from_address or "") + " " + (msg.from_name or ""))
                or BOUNCE_SUBJECT.search(msg.subject or ""))


def parse_bounce(source: str) -> tuple[list[str], bool]:
    """Return (failed recipients, is_hard_bounce) from an RFC 3464 delivery status notification."""
    recips = re.findall(r"^(?:Final|Original)-Recipient:\s*rfc822;\s*<?([^\s>]+)>?", source, re.IGNORECASE | re.MULTILINE)
    statuses = re.findall(r"^Status:\s*([245])\.\d+\.\d+", source, re.IGNORECASE | re.MULTILINE)
    hard = "5" in statuses or (not statuses and bool(recips))
    return sorted({r.lower() for r in recips}), hard
