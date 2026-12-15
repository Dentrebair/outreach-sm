"""Mailbox monitoring: replies, bounces, opt-outs and mailbox health.

Hostinger's Mail API documents no bounce endpoint or delivery events, so bounces are detected
from delivery-status notifications arriving in INBOX (RFC 3464 parsing).
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from dentrebair.agents.llm import WorkerFailed
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.execution.mailboxes import set_mailbox_status
from dentrebair.execution.suppression import is_opt_out, suppress
from dentrebair.integrations.hostinger.transport import InboundMessage, looks_like_bounce, parse_bounce
from dentrebair.persistence.db import J
from dentrebair.policies.injection import UNTRUSTED_NOTICE, screen, wrap_untrusted
from dentrebair.schemas.outreach import ReplyClassification
from dentrebair.telemetry.tracing import span

CLASSIFIER = "reply_classifier"


class MailboxMonitor:
    def __init__(self, rt):
        self.rt = rt
        self.db = rt.db
        self.tools = rt.tools.for_principal("mailbox_monitor")

    def check_health(self) -> dict[str, dict]:
        out = {}
        for mb in self.db.all("SELECT * FROM mailboxes"):
            if not mb["provider_ref"] or not self.rt.transport.is_live:
                health = {"ok": not self.rt.transport.is_live, "reason": "dry run transport" if not self.rt.transport.is_live else "no mailbox id"}
            else:
                try:
                    health = self.tools.invoke("mail.health", {"mailbox_ref": mb["provider_ref"]}).data
                except Exception as exc:
                    health = {"ok": False, "reason": f"health check failed: {exc}"}
            self.db.run("UPDATE mailboxes SET health=%s, last_health_check_at=now() WHERE id=%s", (J(health), mb["id"]))
            out[mb["address"]] = health
        return out

    def poll(self) -> dict[str, int]:
        stats = {"replies": 0, "bounces": 0, "opt_outs": 0, "unmatched": 0}
        if not self.rt.transport.is_live:
            return stats
        for mb in self.db.all("SELECT * FROM mailboxes WHERE provider_ref IS NOT NULL"):
            state = self.db.one("SELECT * FROM mailbox_poll_state WHERE mailbox_id=%s AND folder='INBOX'", (mb["id"],))
            after = int(state["last_uid"]) if state else 0
            since = (state["polled_at"].date() - timedelta(days=2)) if state and state["polled_at"] else date.today() - timedelta(days=30)
            with span("execution.poll", "CHAIN", mailbox=mb["address"]):
                res = self.tools.invoke("mail.list_new", {"mailbox_ref": mb["provider_ref"], "folder": "INBOX", "after_uid": after, "since": since})
            max_uid = after
            for d in res.messages:
                msg = InboundMessage(**d)
                max_uid = max(max_uid, msg.uid)
                kind = self._process(mb, msg)
                stats[kind] = stats.get(kind, 0) + 1
            self.db.run("INSERT INTO mailbox_poll_state(mailbox_id, folder, last_uid, polled_at) VALUES (%s,'INBOX',%s,now()) "
                        "ON CONFLICT (mailbox_id, folder) DO UPDATE SET last_uid=EXCLUDED.last_uid, polled_at=now()", (mb["id"], max_uid))
            self._bounce_health(mb)
        return stats

    def _event(self, mb, msg, kind, outbox_id=None, contact_id=None, classification=None, details=None) -> bool:
        row = self.db.one(
            "INSERT INTO mailbox_events(mailbox_id, folder, provider_uid, kind, from_address, subject, in_reply_to, outbox_id, contact_id, "
            "classification, details, received_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (mailbox_id, folder, provider_uid) DO NOTHING RETURNING id",
            (mb["id"], msg.folder, msg.uid, kind, msg.from_address, msg.subject, msg.in_reply_to, outbox_id, contact_id, classification,
             J(details or {}), msg.date))
        return row is not None

    def _process(self, mb: dict, msg) -> str:
        if looks_like_bounce(msg):
            source = self.tools.invoke("mail.get_source", {"mailbox_ref": mb["provider_ref"], "folder": msg.folder, "uid": msg.uid}).text
            recipients, hard = parse_bounce(source)
            for rcpt in recipients:
                ob = self.db.one("SELECT o.id FROM outbox o "
                                 "WHERE lower(o.recipient)=%s AND o.mailbox_id=%s AND o.status='ACCEPTED' AND o.dry_run=false "
                                 "ORDER BY o.accepted_at DESC LIMIT 1", (rcpt, mb["id"]))
                if not ob:
                    continue
                if hard:
                    self.db.run("UPDATE outbox SET status='BOUNCED', updated_at=now() WHERE id=%s", (ob["id"],))
                    suppress(self.db, reason="HARD_BOUNCE", source="mailbox_monitor", email=rcpt)
                self._event(mb, msg, "BOUNCE", ob["id"], None, "HARD" if hard else "SOFT", {"recipient": rcpt})
            return "bounces"

        ob = None
        if msg.in_reply_to:
            ob = self.db.one("SELECT o.id FROM outbox o WHERE o.provider_message_id=%s AND o.dry_run=false", (msg.in_reply_to,))
        if ob is None and msg.from_address:
            ob = self.db.one("SELECT o.id FROM outbox o WHERE lower(o.recipient)=%s AND o.mailbox_id=%s AND o.status IN ('ACCEPTED','UNCERTAIN') "
                             "AND o.dry_run=false ORDER BY o.accepted_at DESC NULLS LAST LIMIT 1", (msg.from_address.lower(), mb["id"]))
        if ob is None:
            self._event(mb, msg, "UNMATCHED")
            return "unmatched"

        text = self.tools.invoke("mail.get_text", {"mailbox_ref": mb["provider_ref"], "folder": msg.folder, "uid": msg.uid}).text
        if is_opt_out(text):
            suppress(self.db, reason="OPT_OUT", source="reply", email=msg.from_address)
            self._event(mb, msg, "OPT_OUT", ob["id"], None, "OPT_OUT")
            return "opt_outs"

        label, summary, meeting = "UNCLASSIFIED", None, False
        result = self._classify(text)
        if result is not None:
            label, summary, meeting = result.label.value, result.summary, result.meeting_requested
            if label == "OPT_OUT":
                suppress(self.db, reason="OPT_OUT", source="reply_classifier", email=msg.from_address)
        self._event(mb, msg, "REPLY", ob["id"], None, label, {"summary": summary, "meeting_requested": meeting})
        return "replies"

    def _classify(self, text: str) -> ReplyClassification | None:
        """Label a reply with the AI. None when no model is configured or it gives no valid answer."""
        if self.rt.llm is None:
            return None
        prompt = load_file_prompt(CLASSIFIER)
        cfg = self.rt.worker_cfg(CLASSIFIER)
        schema = json.dumps(ReplyClassification.model_json_schema(), separators=(",", ":"))
        system = (f"{prompt.text}\n\n## Data handling\n{UNTRUSTED_NOTICE}\n\n"
                  f"## Output\nReturn a single JSON object that validates against this JSON Schema. No prose.\n{schema}")
        try:
            res = self.rt.llm.structured(
                worker=CLASSIFIER, system=system, user=wrap_untrusted("R1", "mailbox reply", screen(text[:4000]).text),
                output_model=ReplyClassification, tier=cfg.get("tier", "light"), max_tokens=int(cfg.get("max_tokens", 600)),
                prompt_version=prompt.label, budget=None, semantic=None, temperature=float(cfg.get("temperature", 0.2)), images=None)
        except WorkerFailed:
            return None
        return res.output

    def _bounce_health(self, mb: dict) -> None:
        window = int(self.rt.policy.get("sending.bounce_window_sends", 40))
        threshold = float(self.rt.policy.get("sending.bounce_rate_pause_threshold", 0.05))
        rows = self.db.all("SELECT status FROM outbox WHERE mailbox_id=%s AND dry_run=false AND status IN ('ACCEPTED','BOUNCED') "
                           "ORDER BY created_at DESC LIMIT %s", (mb["id"], window))
        if len(rows) >= 10:
            rate = sum(1 for r in rows if r["status"] == "BOUNCED") / len(rows)
            if rate > threshold and mb["status"] == "ACTIVE":
                set_mailbox_status(self.db, str(mb["id"]), "PAUSED", f"hard-bounce rate {rate:.1%} over last {len(rows)} sends", "system")
