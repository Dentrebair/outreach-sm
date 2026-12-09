"""Execution service: the only component permitted to send external communications.

Send protocol (one logical send = one outbox row, keyed by an idempotency key):
  1. Run the 12 mandatory pre-send checks. Any failure blocks the send.
  2. In one transaction: lock the mailbox row, re-count today's mailbox / global / campaign
     counters, reserve a slot (increment counters) and insert or reuse the outbox row.
  3. Call the provider once (no automatic retries for communication tools).
  4. Record the outcome:
       ACCEPTED  -> provider accepted for delivery (not "delivered"); approval consumed.
       FAILED    -> definitely not sent; slot released; may be retried later.
       UNCERTAIN -> timeout/5xx after the request may have reached the provider; slot stays
                    reserved; NO retry until reconciliation searches the Sent folder.
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from dentrebair.config import HARD_MAX_GLOBAL, HARD_MAX_PER_MAILBOX, OutreachMode, automation_threshold, most_restrictive
from dentrebair.execution.brand import signature_logo
from dentrebair.execution.mailboxes import sending_day
from dentrebair.execution.render import LOGO_MARKER, render
from dentrebair.execution.suppression import is_suppressed
from dentrebair.integrations.enrichment.adapter import is_role_account
from dentrebair.orchestrator.state import S, transition
from dentrebair.orchestrator.tools import ToolTimeout
from dentrebair.persistence.db import J
from dentrebair.policies.jurisdiction import JurisdictionRule, rule_for
from dentrebair.policies.outreach_rules import content_hash
from dentrebair.telemetry.tracing import correlation, span


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class SendReport:
    status: str                      # SENT | DRY_RUN_RECORDED | BLOCKED | LIMIT_REACHED | DUPLICATE | FAILED | UNCERTAIN
    message_id: str
    checks: list[Check] = field(default_factory=list)
    outbox_id: str | None = None
    detail: str = ""

    @property
    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]


class ExecutionService:
    def __init__(self, rt):
        self.rt = rt
        self.db = rt.db
        self.tools = rt.tools.for_principal("execution")

    # ------------------------------------------------------------------ modes
    def _campaign_for_message(self, message_id: str) -> dict:
        return self.db.one("SELECT c.* FROM messages m JOIN opportunities o ON o.id=m.opportunity_id "
                           "JOIN prospects p ON p.id=o.prospect_id JOIN campaigns c ON c.id=p.campaign_id WHERE m.id=%s", (message_id,))

    def requested_mode(self, campaign: dict) -> OutreachMode:
        return most_restrictive(OutreachMode(self.rt.settings.outreach_mode), OutreachMode(campaign["mode"]))

    def is_dry_run(self, campaign: dict) -> bool:
        return (self.requested_mode(campaign) == OutreachMode.DRY_RUN or not self.rt.settings.live_sending_enabled
                or not self.rt.transport.is_live)

    def auto_send_permitted(self, campaign: dict) -> tuple[bool, str]:
        if self.requested_mode(campaign) != OutreachMode.AUTO_SEND:
            return False, "AUTO_SEND not enabled for both environment and campaign"
        act = self.rt.repo.get_control("auto_send_activation")
        if not act or not act["value"].get("active"):
            return False, "operator has not activated AUTO_SEND"
        ok, why = self.attestation_current()
        return (True, "AUTO_SEND permitted") if ok else (False, why)

    def attestation_current(self) -> tuple[bool, str]:
        """The critical control tests passed recently enough (`dentrebair verify-controls`; the worker renews it daily)."""
        att = self.rt.repo.get_control("controls_attestation")
        max_age = int(self.rt.policy.get("sending.controls_attestation_max_age_days", 1))
        if not att or not att["value"].get("passed"):
            return False, "critical control tests have not passed (run `dentrebair verify-controls`)"
        if att["updated_at"] < datetime.now(timezone.utc) - timedelta(days=max_age):
            return False, f"critical control attestation older than {max_age} day(s) (run `dentrebair verify-controls`)"
        return True, "critical control tests passed"

    def live_permitted(self) -> tuple[bool, str]:
        """Live sending requires the env switch, a live transport and a recent passing controls attestation."""
        if not self.rt.settings.live_sending_enabled:
            return False, "LIVE_SENDING_ENABLED=false"
        if not self.rt.transport.is_live:
            return False, "mail transport is not live"
        ok, why = self.attestation_current()
        return (True, "live sending permitted") if ok else (False, why)

    # ------------------------------------------------------------------ checks
    def limits(self, mailbox: dict, campaign: dict) -> tuple[int, int, int]:
        s = self.rt.settings
        return (min(int(mailbox["daily_limit"]), s.daily_limit_per_mailbox, HARD_MAX_PER_MAILBOX),
                min(s.daily_global_email_limit, HARD_MAX_GLOBAL),
                min(int(campaign["daily_send_limit"]), HARD_MAX_GLOBAL))

    def _usage(self, c, mailbox_id, campaign_id, day, dry_run) -> tuple[int, int, int]:
        mb = c.execute("SELECT COALESCE(SUM(sent_count),0) AS n FROM mailbox_daily_counters WHERE mailbox_id=%s AND day=%s AND dry_run=%s",
                       (mailbox_id, day, dry_run)).fetchone()["n"]
        gl = c.execute("SELECT COALESCE(SUM(sent_count),0) AS n FROM mailbox_daily_counters WHERE day=%s AND dry_run=%s",
                       (day, dry_run)).fetchone()["n"]
        cp = c.execute("SELECT COALESCE(SUM(sent_count),0) AS n FROM campaign_daily_counters WHERE campaign_id=%s AND day=%s AND dry_run=%s",
                       (campaign_id, day, dry_run)).fetchone()["n"]
        return int(mb), int(gl), int(cp)

    def idempotency_key(self, m: dict, dry_run: bool) -> str:
        raw = f"{'dry' if dry_run else 'live'}:{m['recipient'].lower()}:{m['thread_id']}:{m['sequence_step']}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def checks(self, message_id: str, dry_run: bool | None = None) -> list[Check]:
        rt, db = self.rt, self.db
        m = db.one("SELECT * FROM messages WHERE id=%s", (message_id,))
        if m is None:
            return [Check("message_exists", False, "message not found")]
        campaign = self._campaign_for_message(message_id)
        dry = self.is_dry_run(campaign) if dry_run is None else dry_run
        opp = rt.repo.get_opportunity(str(m["opportunity_id"]))
        contact = rt.repo.get_contact(str(m["contact_id"]))
        email = rt.repo.get_contact_email(str(m["contact_email_id"])) if m["contact_email_id"] else None
        mailbox = db.one("SELECT * FROM mailboxes WHERE id=%s", (m["mailbox_id"],))
        prospect = rt.repo.get_prospect(str(opp["prospect_id"]))
        approval = db.one("SELECT * FROM message_approvals WHERE message_id=%s AND status='ACTIVE'", (message_id,))
        t = automation_threshold(rt.settings, rt.policy)
        out: list[Check] = []

        # 1 opportunity remains qualified
        ok = opp["decision"] == "QUALIFIED" and not opp["invalidated"]
        out.append(Check("opportunity_qualified", ok, f"decision={opp['decision']} invalidated={opp['invalidated']}"))

        # 2 automation scope above threshold (conservative and central)
        cons, cen = opp["scope_conservative"], opp["scope_central"]
        ok = cons is not None and cen is not None and float(cons) > t and float(cen) > t
        out.append(Check("automation_scope", ok, f"conservative={cons} central={cen} threshold>{t}"))

        # 3 contact verified and eligible
        detail = "no verified email linked"
        ok = False
        if email is not None:
            allowed = set(rt.policy.get("contacts.eligible_verification_statuses") or ["VALID"])
            max_age = int(rt.policy.get("contacts.max_verification_age_days", 30))
            fresh = email["verified_at"] is not None and email["verified_at"] > datetime.now(timezone.utc) - timedelta(days=max_age)
            role_ok = rt.policy.get("contacts.allow_role_accounts", False) or not is_role_account(email["email"])
            mock_ok = dry or not email["is_mock"]
            ok = (email["email"] == m["recipient"] and email["verification_status"] in allowed and fresh and role_ok and mock_ok)
            detail = (f"status={email['verification_status']} provider={email['provider']} fresh={fresh} role_ok={role_ok} "
                      f"mock={'allowed (dry run)' if email['is_mock'] and dry else email['is_mock']} matches_recipient={email['email'] == m['recipient']}")
        out.append(Check("contact_verified", ok, detail))

        # 4 not suppressed (any channel)
        sup = is_suppressed(db, email=m["recipient"], contact_id=str(m["contact_id"]), linkedin_url=contact.get("linkedin_url"))
        out.append(Check("not_suppressed", sup is None, f"suppressed: {sup['reason']}" if sup else "not suppressed"))

        # 5 passed independent evaluation for this exact content
        ok = bool(m["evaluation_passed"]) and m["evaluation_hash"] == m["content_hash"]
        out.append(Check("evaluation_passed", ok, "evaluation applies to current content" if ok else "no passing evaluation for current content"))

        # 6 approval or explicit authorisation
        out.append(Check("approval", approval is not None,
                         f"{approval['approval_kind']} approval by {approval['approved_by']}" if approval else "no active approval"))

        # 7 content matches approved version
        recomputed = content_hash(m["recipient"], mailbox["address"], m["subject"], m["body"], m["signature"], m["footer"], m["image_sha256"])
        ok = approval is not None and recomputed == m["content_hash"] == approval["content_hash"]
        detail = "exact approved content" if ok else "content differs from approved version"
        if ok and m["image_sha256"]:
            asset = db.one("SELECT bytes FROM message_assets WHERE message_id=%s AND status='ACTIVE'", (message_id,))
            if asset is None or hashlib.sha256(bytes(asset["bytes"])).hexdigest() != m["image_sha256"]:
                ok, detail = False, "approved image missing or altered"
            else:
                detail = "exact approved content and image"
        out.append(Check("content_matches_approval", ok, detail))

        # 8 sending limits
        day = sending_day(rt.settings.sending_timezone)
        with db.tx() as c:
            mb_used, gl_used, cp_used = self._usage(c, m["mailbox_id"], campaign["id"], day, dry)
        mb_lim, gl_lim, cp_lim = self.limits(mailbox, campaign)
        ok = mb_used < mb_lim and gl_used < gl_lim and cp_used < cp_lim
        out.append(Check("sending_limits", ok, f"mailbox {mb_used}/{mb_lim}, global {gl_used}/{gl_lim}, campaign {cp_used}/{cp_lim}"))

        # 9 mailbox authorised and healthy
        health = mailbox["health"] or {}
        problems = []
        if not mailbox["authorised"]:
            problems.append("not authorised by operator")
        if mailbox["status"] != "ACTIVE":
            problems.append(f"status {mailbox['status']}: {mailbox['status_reason']}")
        if not dry:
            if not mailbox["provider_ref"]:
                problems.append("no Hostinger mailbox id configured")
            recent = mailbox["last_health_check_at"] and mailbox["last_health_check_at"] > datetime.now(timezone.utc) - timedelta(hours=24)
            if not recent or not health.get("ok"):
                problems.append("no passing health check in the last 24h")
        out.append(Check("mailbox_ready", not problems, "; ".join(problems) or f"{mailbox['address']} ready"))

        # 10 campaign and global controls
        problems = []
        if rt.repo.emergency_stopped():
            problems.append("emergency stop active")
        if campaign["status"] != "RUNNING":
            problems.append(f"campaign is {campaign['status']}")
        if not dry:
            ok_live, why = self.live_permitted()
            if not ok_live:
                problems.append(why)
        out.append(Check("controls_permit", not problems, "; ".join(problems) or ("dry run" if dry else "live sending permitted")))

        # 11 not a duplicate
        key = self.idempotency_key(m, dry)
        problems = []
        prior = db.one("SELECT status FROM outbox WHERE idempotency_key=%s", (key,))
        if prior and prior["status"] not in ("FAILED",):
            problems.append(f"already {prior['status']} for this recipient/thread/step")
        if m["sequence_step"] == 0:
            other = db.one("SELECT o.id FROM outbox o LEFT JOIN messages mm ON mm.id=o.message_id WHERE lower(o.recipient)=%s "
                           "AND o.status IN ('ACCEPTED','UNCERTAIN','SENDING','RESERVED') AND o.dry_run=%s "
                           "AND (mm.sequence_step=0 OR o.engine_draft_id IS NOT NULL) "
                           "AND o.message_id IS DISTINCT FROM %s::uuid LIMIT 1", (m["recipient"].lower(), dry, message_id))
            if other:
                problems.append("recipient already received an initial message")
            gap = int(rt.policy.get("contacts.min_days_between_company_contacts", 30))
            sib = db.one("SELECT o.id FROM outbox o JOIN messages mm ON mm.id=o.message_id JOIN contacts ct ON ct.id=mm.contact_id "
                         "WHERE ct.company_id=%s AND mm.contact_id<>%s AND o.dry_run=%s AND o.status IN ('ACCEPTED','UNCERTAIN','SENDING','RESERVED') "
                         "AND o.created_at > now() - make_interval(days => %s) LIMIT 1",
                         (contact["company_id"], m["contact_id"], dry, gap))
            if sib:
                problems.append(f"another person at this company was contacted in the last {gap} days")
        out.append(Check("not_duplicate", not problems, "; ".join(problems) or "no prior send"))

        # 12 jurisdiction and communication requirements
        country = contact.get("country") or prospect.get("country")
        rule = rule_for(country, rt.policy)
        problems = []
        if rule == JurisdictionRule.BLOCK:
            problems.append(f"policy blocks cold email to {country or 'unknown country'}")
        elif rule == JurisdictionRule.REVIEW and not (approval and approval["approval_kind"] == "OPERATOR" and approval["jurisdiction_ack"]):
            problems.append(f"{country or 'unknown country'} requires explicit operator jurisdiction acknowledgement")
        if "unsubscribe" not in m["footer"].lower():
            problems.append("footer lacks an opt-out mechanism")
        if rt.settings.sender_company_name.lower() not in m["footer"].lower():
            problems.append("footer lacks sender identity")
        if not dry and not rt.settings.sender_postal_address.strip():
            problems.append("SENDER_POSTAL_ADDRESS is required for live sending")
        out.append(Check("jurisdiction_requirements", not problems, "; ".join(problems) or f"{country}: {rule.value}"))
        return out

    # ------------------------------------------------------------------ send
    def _payload(self, m: dict, mailbox: dict) -> dict:
        """What is sent, minus image bytes (those are attached at dispatch from the approved asset)."""
        asset = self.db.one("SELECT sha256, cid, alt_text, media_type FROM message_assets WHERE message_id=%s AND status='ACTIVE'",
                            (m["id"],)) if m["image_sha256"] else None
        logo = signature_logo(self.rt.policy) if LOGO_MARKER in (m["signature"] or "") else None
        html_doc, text = render(m["body"], m["signature"], m["footer"], image_cid=asset["cid"] if asset else None,
                                image_alt=asset["alt_text"] if asset else "", logo_cid=logo["cid"] if logo else None,
                                logo_width=logo["width"] if logo else 120)
        payload = {"to": m["recipient"], "subject": m["subject"], "display_name": mailbox["display_name"], "text": text, "html": html_doc}
        if asset:
            payload["image"] = {"sha256": asset["sha256"], "cid": asset["cid"], "media_type": asset["media_type"],
                                "filename": "workflow.jpg"}
        if logo:   # the logo file's hash is fixed here; a different file at send time is refused
            payload["signature_logo"] = {k: logo[k] for k in ("sha256", "cid", "media_type", "filename")}
        if m["sequence_step"] > 0:
            prev = self.db.one("SELECT o.provider_sent_uid FROM outbox o JOIN messages mm ON mm.id=o.message_id WHERE mm.thread_id=%s "
                               "AND o.status='ACCEPTED' AND o.provider_sent_uid IS NOT NULL AND o.dry_run=false ORDER BY o.accepted_at DESC LIMIT 1",
                               (m["thread_id"],))
            if prev:
                payload["in_reply_to"] = {"uid": int(prev["provider_sent_uid"]), "folder": "INBOX.Sent"}
        return payload

    def _with_attachments(self, payload: dict) -> dict:
        atts = []
        img = payload.get("image")
        if img:
            row = self.db.one("SELECT bytes FROM message_assets WHERE sha256=%s AND status='ACTIVE'", (img["sha256"],))
            data = bytes(row["bytes"])
            if hashlib.sha256(data).hexdigest() != img["sha256"]:
                raise RuntimeError("approved image bytes do not match their hash")
            atts.append({"filename": img["filename"], "content": base64.b64encode(data).decode(), "contentType": img["media_type"],
                         "cid": img["cid"], "encoding": "base64"})
        lg = payload.get("signature_logo")
        if lg:
            current = signature_logo(self.rt.policy)
            if current is None or current["sha256"] != lg["sha256"]:
                raise RuntimeError("signature logo file changed since this email was queued")
            atts.append({"filename": lg["filename"], "content": base64.b64encode(current["path"].read_bytes()).decode(),
                         "contentType": lg["media_type"], "cid": lg["cid"], "encoding": "base64"})
        return {**payload, "attachments": atts} if atts else payload

    def send(self, message_id: str, actor: str = "execution") -> SendReport:
        with correlation(message_id=message_id, stage="execution"), span("stage.execution.send", "CHAIN") as sp:
            report = self._send(message_id, actor)
            sp.set_attribute("dentrebair.send_status", report.status)
            sp.set_attribute("dentrebair.failed_checks", [c.name for c in report.failed_checks])
            return report

    def _send(self, message_id: str, actor: str) -> SendReport:
        db, rt = self.db, self.rt
        m = db.one("SELECT * FROM messages WHERE id=%s", (message_id,))
        if m is None:
            return SendReport("BLOCKED", message_id, detail="message not found")
        campaign = self._campaign_for_message(message_id)
        dry = self.is_dry_run(campaign)
        with span("execution.presend_checks", "GUARDRAIL") as sp:
            checks = self.checks(message_id, dry)
            sp.set_attribute("dentrebair.checks_passed", all(c.passed for c in checks))
        if not all(c.passed for c in checks):
            rt.repo.audit(actor, "send:blocked", "message", message_id, {"failed": [c.__dict__ for c in checks if not c.passed]})
            return SendReport("BLOCKED", message_id, checks, detail="; ".join(f"{c.name}: {c.detail}" for c in checks if not c.passed))

        mailbox = db.one("SELECT * FROM mailboxes WHERE id=%s", (m["mailbox_id"],))
        key = self.idempotency_key(m, dry)
        day = sending_day(rt.settings.sending_timezone)
        payload = self._payload(m, mailbox)
        mb_lim, gl_lim, cp_lim = self.limits(mailbox, campaign)
        max_attempts = int(rt.policy.get("sending.max_send_attempts", 3))

        # ---- reserve (atomic)
        with db.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('send-counters'))")
            c.execute("SELECT id FROM mailboxes WHERE id=%s FOR UPDATE", (m["mailbox_id"],))
            mb_used, gl_used, cp_used = self._usage(c, m["mailbox_id"], campaign["id"], day, dry)
            if not (mb_used < mb_lim and gl_used < gl_lim and cp_used < cp_lim):
                return SendReport("LIMIT_REACHED", message_id, checks,
                                  detail=f"mailbox {mb_used}/{mb_lim}, global {gl_used}/{gl_lim}, campaign {cp_used}/{cp_lim}")
            existing = c.execute("SELECT * FROM outbox WHERE idempotency_key=%s FOR UPDATE", (key,)).fetchone()
            if existing:
                if existing["status"] != "FAILED" or existing["attempts"] >= max_attempts or "retryable" not in (existing["last_error"] or ""):
                    return SendReport("DUPLICATE", message_id, checks, str(existing["id"]), f"outbox already {existing['status']}")
                outbox_id = existing["id"]
                c.execute("UPDATE outbox SET status='SENDING', attempts=attempts+1, last_attempt_at=now(), counter_day=%s, "
                          "content_hash=%s, payload=%s, updated_at=now() WHERE id=%s", (day, m["content_hash"], J(payload), outbox_id))
            else:
                outbox_id = c.execute(
                    "INSERT INTO outbox(message_id, idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, "
                    "attempts, last_attempt_at, payload) VALUES (%s,%s,%s,%s,%s,%s,%s,'SENDING',1,now(),%s) RETURNING id",
                    (message_id, key, m["content_hash"], m["mailbox_id"], m["recipient"], dry, day, J(payload))).fetchone()["id"]
            c.execute("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,%s,1) "
                      "ON CONFLICT (mailbox_id, day, dry_run) DO UPDATE SET sent_count=mailbox_daily_counters.sent_count+1",
                      (m["mailbox_id"], day, dry))
            c.execute("INSERT INTO campaign_daily_counters(campaign_id, day, dry_run, sent_count) VALUES (%s,%s,%s,1) "
                      "ON CONFLICT (campaign_id, day, dry_run) DO UPDATE SET sent_count=campaign_daily_counters.sent_count+1",
                      (campaign["id"], day, dry))
            c.execute("UPDATE messages SET status='QUEUED', updated_at=now() WHERE id=%s", (message_id,))
        outbox_id = str(outbox_id)

        # ---- dispatch (exactly one provider call)
        if dry:
            status, detail, retryable = "DRY_RUN", "dry run: recorded, not sent", False
        else:
            try:
                res = self.tools.invoke("mail.send", {"mailbox_ref": mailbox["provider_ref"], "payload": self._with_attachments(payload)})
                status, detail, retryable = res.status, res.detail, res.retryable
            except ToolTimeout as exc:
                status, detail, retryable = "UNCERTAIN", f"timeout: {exc}", False
            except Exception as exc:  # unknown failure after dispatch began: treat as uncertain
                status, detail, retryable = "UNCERTAIN", f"error during send: {exc}", False

        return self._finalise(outbox_id, message_id, status, detail, retryable, actor, checks)

    def _finalise(self, outbox_id: str, message_id: str, status: str, detail: str, retryable: bool, actor: str,
                  checks: list[Check]) -> SendReport:
        db = self.db
        with db.tx() as c:
            ob = c.execute("SELECT * FROM outbox WHERE id=%s FOR UPDATE", (outbox_id,)).fetchone()
            if status == "ACCEPTED":
                c.execute("UPDATE outbox SET status='ACCEPTED', accepted_at=now(), last_error=NULL, updated_at=now() WHERE id=%s", (outbox_id,))
                c.execute("UPDATE messages SET status='SENT', updated_at=now() WHERE id=%s", (message_id,))
                c.execute("UPDATE message_approvals SET status='CONSUMED' WHERE message_id=%s AND status='ACTIVE'", (message_id,))
                result = "SENT"
            elif status == "DRY_RUN":
                c.execute("UPDATE outbox SET status='DRY_RUN_RECORDED', updated_at=now() WHERE id=%s", (outbox_id,))
                c.execute("UPDATE messages SET status='APPROVED', updated_at=now() WHERE id=%s", (message_id,))
                result = "DRY_RUN_RECORDED"
            elif status == "FAILED":
                c.execute("UPDATE outbox SET status='FAILED', last_error=%s, updated_at=now() WHERE id=%s",
                          (("retryable: " if retryable else "permanent: ") + detail[:900], outbox_id))
                self._release(c, ob)
                c.execute("UPDATE messages SET status='APPROVED', updated_at=now() WHERE id=%s", (message_id,))
                result = "FAILED"
            else:
                c.execute("UPDATE outbox SET status='UNCERTAIN', last_error=%s, updated_at=now() WHERE id=%s", (detail[:900], outbox_id))
                c.execute("UPDATE message_approvals SET status='CONSUMED' WHERE message_id=%s AND status='ACTIVE'", (message_id,))
                result = "UNCERTAIN"
        if result == "SENT":
            self._mark_contacted(message_id, actor)
        self._update_failure_health(outbox_id)
        self.rt.repo.audit(actor, f"send:{result.lower()}", "message", message_id, {"outbox_id": outbox_id, "detail": detail[:300]})
        return SendReport(result, message_id, checks, outbox_id, detail)

    @staticmethod
    def _release(c, ob: dict) -> None:
        c.execute("UPDATE mailbox_daily_counters SET sent_count=GREATEST(sent_count-1,0) WHERE mailbox_id=%s AND day=%s AND dry_run=%s",
                  (ob["mailbox_id"], ob["counter_day"], ob["dry_run"]))
        row = c.execute("SELECT p.campaign_id FROM messages m JOIN opportunities o ON o.id=m.opportunity_id JOIN prospects p ON p.id=o.prospect_id "
                        "WHERE m.id=%s", (ob["message_id"],)).fetchone()
        c.execute("UPDATE campaign_daily_counters SET sent_count=GREATEST(sent_count-1,0) WHERE campaign_id=%s AND day=%s AND dry_run=%s",
                  (row["campaign_id"], ob["counter_day"], ob["dry_run"]))

    def _mark_contacted(self, message_id: str, actor: str) -> None:
        row = self.db.one("SELECT o.prospect_id, p.state FROM messages m JOIN opportunities o ON o.id=m.opportunity_id "
                          "JOIN prospects p ON p.id=o.prospect_id WHERE m.id=%s", (message_id,))
        if row and row["state"] == S.AWAITING_APPROVAL.value:
            transition(self.db, str(row["prospect_id"]), S.CONTACTED, reason=f"message {message_id} accepted by provider", actor=actor)

    def _update_failure_health(self, outbox_id: str) -> None:
        ob = self.db.one("SELECT mailbox_id, dry_run FROM outbox WHERE id=%s", (outbox_id,))
        if ob["dry_run"]:
            return
        n = int(self.rt.policy.get("sending.consecutive_failures_pause", 3))
        recent = self.db.all("SELECT status FROM outbox WHERE mailbox_id=%s AND dry_run=false ORDER BY last_attempt_at DESC NULLS LAST LIMIT %s",
                             (ob["mailbox_id"], n))
        if len(recent) == n and all(r["status"] == "FAILED" for r in recent):
            from dentrebair.execution.mailboxes import set_mailbox_status
            set_mailbox_status(self.db, str(ob["mailbox_id"]), "PAUSED", f"{n} consecutive send failures", "system")

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self, outbox_id: str, actor: str = "reconciler") -> str:
        db = self.db
        src = db.one("SELECT engine_draft_id FROM outbox WHERE id=%s", (outbox_id,))
        if src and src["engine_draft_id"]:          # an engine draft (D-053): its own state changes, same Sent-folder search
            from dentrebair.engine.config import EngineConfig
            from dentrebair.engine.sending import EngineSender
            return EngineSender(self.rt, EngineConfig.load(self.rt.policy)).reconcile(outbox_id, actor)
        ob = db.one("SELECT o.*, m.subject, m.body, mb.provider_ref FROM outbox o JOIN messages m ON m.id=o.message_id "
                    "JOIN mailboxes mb ON mb.id=o.mailbox_id WHERE o.id=%s", (outbox_id,))
        if ob is None or ob["dry_run"]:
            return ob["status"] if ob else "MISSING"
        if ob["status"] not in ("UNCERTAIN", "ACCEPTED", "SENDING") or (ob["status"] == "ACCEPTED" and ob["provider_sent_uid"]):
            return ob["status"]
        since = (ob["last_attempt_at"] or ob["created_at"]).date() - timedelta(days=1)
        with span("execution.reconcile", "CHAIN", outbox_id=outbox_id, prior_status=ob["status"]):
            found = self.tools.invoke("mail.find_sent", {"mailbox_ref": ob["provider_ref"], "recipient": ob["recipient"],
                                                         "subject": ob["subject"], "body": ob["payload"]["text"], "since": since})
        if found.found:
            with db.tx() as c:
                c.execute("UPDATE outbox SET status='ACCEPTED', accepted_at=COALESCE(accepted_at, now()), provider_sent_uid=%s, "
                          "provider_message_id=%s, updated_at=now() WHERE id=%s", (found.uid, found.message_id, outbox_id))
                c.execute("UPDATE messages SET status='SENT', updated_at=now() WHERE id=%s", (ob["message_id"],))
            if ob["status"] != "ACCEPTED":
                self._mark_contacted(str(ob["message_id"]), actor)
            self.rt.repo.audit(actor, "reconcile:found", "outbox", outbox_id, {"uid": found.uid})
            return "ACCEPTED"
        if ob["status"] in ("UNCERTAIN", "SENDING"):
            grace = int(self.rt.policy.get("sending.reconcile_grace_minutes", 10))
            last = ob["last_attempt_at"] or ob["created_at"]
            if last < datetime.now(timezone.utc) - timedelta(minutes=grace):
                with db.tx() as c:
                    c.execute("UPDATE outbox SET status='FAILED', last_error=%s, updated_at=now() WHERE id=%s",
                              (f"retryable: not found in Sent folder {grace} min after attempt", outbox_id))
                    self._release(c, ob)
                    c.execute("UPDATE message_approvals SET status='ACTIVE' WHERE id = (SELECT id FROM message_approvals WHERE "
                              "message_id=%s AND status='CONSUMED' AND content_hash=%s ORDER BY created_at DESC LIMIT 1)",
                              (ob["message_id"], ob["content_hash"]))
                    c.execute("UPDATE messages SET status='APPROVED', updated_at=now() WHERE id=%s", (ob["message_id"],))
                self.rt.repo.audit(actor, "reconcile:not_found", "outbox", outbox_id)
                return "FAILED"
        return ob["status"]

    def reconcile_pending(self) -> dict[str, str]:
        rows = self.db.all("SELECT id FROM outbox WHERE dry_run=false AND (status IN ('UNCERTAIN','SENDING') OR "
                           "(status='ACCEPTED' AND provider_sent_uid IS NULL AND accepted_at > now() - interval '3 days'))")
        out = {}
        for r in rows:
            try:
                out[str(r["id"])] = self.reconcile(str(r["id"]))
            except Exception as exc:
                out[str(r["id"])] = f"error: {exc}"
        return out

    # ------------------------------------------------------------------ batch
    def auto_approve(self, campaign: dict) -> int:
        ok, _ = self.auto_send_permitted(campaign)
        if not ok:
            return 0
        from dentrebair.execution.messages import approve
        n = 0
        rows = self.db.all("SELECT m.id, ct.country, pr.company_id FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
                           "JOIN opportunities o ON o.id=m.opportunity_id JOIN prospects pr ON pr.id=o.prospect_id "
                           "WHERE pr.campaign_id=%s AND m.status='APPROVAL_REQUIRED' AND m.evaluation_passed", (campaign["id"],))
        for r in rows:
            company = self.rt.repo.get_company(str(r["company_id"]))
            if rule_for(r["country"] or company.get("country"), self.rt.policy) != JurisdictionRule.ALLOW:
                continue
            approve(self.db, str(r["id"]), "auto_send", kind="AUTO_SEND")
            n += 1
        return n

    def send_due(self, campaign_id: str | None = None, actor: str = "scheduler", max_messages: int = 60) -> list[SendReport]:
        self.reconcile_pending()
        reports: list[SendReport] = []
        if self.rt.repo.emergency_stopped():
            return reports
        sql = ("SELECT m.id, c.id AS campaign_id FROM messages m JOIN opportunities o ON o.id=m.opportunity_id JOIN prospects p ON p.id=o.prospect_id "
               "JOIN campaigns c ON c.id=p.campaign_id WHERE m.status='APPROVED' AND c.status='RUNNING'")
        params: list = []
        if campaign_id:
            sql += " AND c.id=%s"
            params.append(campaign_id)
        running = self.db.all("SELECT * FROM campaigns WHERE status='RUNNING'" + (" AND id=%s" if campaign_id else ""),
                              [campaign_id] if campaign_id else [])
        for c in running:
            self.auto_approve(c)
        rows = self.db.all(sql + " ORDER BY o.priority DESC NULLS LAST, m.created_at LIMIT %s", params + [max_messages])
        for r in rows:
            if self.rt.repo.emergency_stopped():
                break
            rep = self.send(str(r["id"]), actor)
            reports.append(rep)
            if rep.status == "LIMIT_REACHED" and "global" in rep.detail:
                gl = rep.detail.split("global ")[1].split(",")[0]
                used, lim = (int(x) for x in gl.split("/"))
                if used >= lim:
                    break
        return reports
