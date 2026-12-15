"""A simulated mailbox and a runtime built on fixtures, for tests."""
from __future__ import annotations

from datetime import datetime, timezone

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.integrations.hostinger.transport import InboundMessage, MailTransport, SendOutcome, SendStatus, SentCopy
from dentrebair.integrations.enrichment.adapter import MockEnrichment
from dentrebair.integrations.search.fetch import FixtureFetcher
from dentrebair.integrations.search.fixture import FixtureCorpus, FixtureSearch
from dentrebair.orchestrator.runtime import build_runtime


class FakeTransport(MailTransport):
    """Simulated Hostinger mailbox. mode: accept | fail | fail_retryable | timeout_after_accept | timeout_before_accept."""

    is_live = True

    def __init__(self):
        self.mode = "accept"
        self.calls: list[tuple[str, dict]] = []
        self.sent_folder: list[dict] = []
        self.inbox: list[InboundMessage] = []
        self.texts: dict[int, str] = {}
        self.sources: dict[int, str] = {}
        self._uid = 100

    def send(self, mailbox_ref, payload):
        self.calls.append((mailbox_ref, payload))
        if self.mode in ("accept", "timeout_after_accept"):
            self._uid += 1
            self.sent_folder.append({"uid": self._uid, "mailbox": mailbox_ref, "to": payload["to"], "subject": payload["subject"],
                                     "text": payload["text"], "message_id": f"<{self._uid}@hostinger.test>"})
        if self.mode == "accept":
            return SendOutcome(SendStatus.ACCEPTED, "204")
        if self.mode == "fail":
            return SendOutcome(SendStatus.FAILED, "422 validation", retryable=False)
        if self.mode == "fail_retryable":
            return SendOutcome(SendStatus.FAILED, "429 rate limited", retryable=True)
        return SendOutcome(SendStatus.UNCERTAIN, "504 gateway timeout")

    def find_sent(self, mailbox_ref, recipient, subject, body, since):
        for m in self.sent_folder:
            if m["mailbox"] == mailbox_ref and m["to"] == recipient and m["subject"] == subject and body[:200] in m["text"]:
                return SentCopy(uid=m["uid"], message_id=m["message_id"], date=datetime.now(timezone.utc).isoformat())
        return None

    def list_new(self, mailbox_ref, folder, after_uid, since):
        return [m for m in self.inbox if m.uid > after_uid and m.to and m.to[0] == mailbox_ref]

    def get_text(self, mailbox_ref, folder, uid):
        return self.texts.get(uid, "")

    def get_source(self, mailbox_ref, folder, uid):
        return self.sources.get(uid, "")

    def health(self, mailbox_ref):
        return {"ok": True}


def make_rt(db, settings, policy, *, llm=None, sources=None, transport=None, enrichment=None, images=None):
    corpus = FixtureCorpus(sources or [])
    return build_runtime(settings, policy, db, llm=llm or ScriptedGateway({}), search=FixtureSearch(corpus),
                         fetcher=FixtureFetcher(corpus, list(policy.get("research.blocked_fetch_domains"))),
                         enrichment=enrichment or MockEnrichment(), transport=transport, images=images)
