"""Sending approved engine drafts (Phase 5b: FR-11, FR-13, D-002, D-027, D-053).

One email at a time, started by the operator. It uses the shared `outbox` ledger and mailbox counters (the
per-mailbox and global daily limits), the Hostinger transport behind the `execution` tool principal, rendering, the
unsubscribe footer, suppression, jurisdiction rules and the emergency stop.

Protocol:
  1. `preview` shows the complete email as it will leave: sender mailbox, recipient, subject, body, signature and
     footer. Its `send_hash` covers all of that; the send must carry the same hash, so the operator's click is bound
     to the exact email (the D-052 approval binds recipient, subject and body).
  2. A typed (operator-supplied) address, or a verified one older than `verified_max_age_days`, is checked by the
     free mail-server check (Reacher) before a live send; an address the server rejects is refused (D-053).
  3. Every check runs again; any failure blocks.
  4. One transaction: lock the counters, re-count, reserve a slot and insert the outbox row (idempotency key per draft).
  5. Exactly one provider call. ACCEPTED -> the draft is sent and the opportunity moves to `sent`. FAILED -> the slot
     is released. UNCERTAIN -> nothing is retried until reconciliation searches the Sent folder.
With live sending off (or OUTREACH_MODE=DRY_RUN, or no live transport) step 5 records a dry run and calls nothing.
"""
from __future__ import annotations

import base64
import re
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from dentrebair.config import HARD_MAX_GLOBAL, HARD_MAX_PER_MAILBOX, OutreachMode
from dentrebair.engine import drafts as dr
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import DraftStatus, OpportunityState, Outcome
from dentrebair.engine.states import audit, transition_opportunity
from dentrebair.execution.brand import signature_logo
from dentrebair.execution.mailboxes import sending_day
from dentrebair.execution.render import LOGO_MARKER, place_marker, render
from dentrebair.execution.suppression import is_suppressed
from dentrebair.orchestrator.tools import ToolTimeout
from dentrebair.persistence.db import J
from dentrebair.policies.jurisdiction import JurisdictionRule, rule_for
from dentrebair.telemetry.tracing import span

IN_FLIGHT = ("RESERVED", "SENDING", "ACCEPTED", "UNCERTAIN")


def build_footer(sender_company: str, postal_address: str, mailbox_address: str) -> str:
    """The opt-out footer every outreach email carries."""
    addr = f"\n{postal_address}" if postal_address else ""
    return (f"--\n{sender_company}{addr}\n"
            f"You're receiving this one-off note because of publicly available information about your business.\n"
            f"Prefer not to hear from us? Reply \"unsubscribe\" and we won't contact you again.")


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
COUNTED = IN_FLIGHT + ("DRY_RUN_RECORDED", "BOUNCED")


class SendError(Exception):
    pass


@dataclass
class Preview:
    draft_id: str
    mailbox: dict
    recipient: str | None
    subject: str
    text: str
    send_hash: str
    dry_run: bool
    country: str | None
    rule: JurisdictionRule
    address_check: str | None            # why the mail-server check will run before a live send, or None
    checks: list[Check] = field(default_factory=list)


@dataclass
class SendReport:
    status: str                          # SENT | DRY_RUN_RECORDED | BLOCKED | LIMIT_REACHED | DUPLICATE | FAILED | UNCERTAIN
    draft_id: str
    checks: list[Check] = field(default_factory=list)
    outbox_id: str | None = None
    detail: str = ""

    @property
    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]


class EngineSender:
    """`rt` is the legacy Runtime (settings, policy, transport, tools, repo). `verifier` is the Reacher finder, or None
    when EMAIL_FINDER is not reacher (then a typed address cannot go out live)."""

    def __init__(self, rt, cfg: EngineConfig, verifier=None):
        self.rt, self.db, self.cfg, self.verifier = rt, rt.db, cfg, verifier
        self.tools = rt.tools.for_principal("execution")

    # ------------------------------------------------------------------ mode and content
    def is_dry_run(self) -> bool:
        s = self.rt.settings
        return (OutreachMode(s.outreach_mode) == OutreachMode.DRY_RUN or not s.live_sending_enabled
                or not self.rt.transport.is_live)

    def _draft(self, draft_id: str) -> dict:
        row = self.db.one("SELECT d.*, co.country, co.name AS company FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id "
                          "WHERE d.id=%s", (draft_id,))
        if row is None:
            raise SendError("draft not found")
        return row

    def mailbox_for(self, draft: dict) -> dict:
        """The person's mailbox if they were written to before; otherwise the next one in rotation (not reserved here).
        D-125: the rotation skips a mailbox that is full for the day (follow-ups can fill one), so a new person goes from
        one with room. When every mailbox is full, the next in rotation is returned and the send reports the limit."""
        if draft["contact_id"]:
            row = self.db.one("SELECT mb.* FROM engine_contacts ct JOIN mailboxes mb ON mb.id=ct.mailbox_id WHERE ct.id=%s",
                              (draft["contact_id"],))
            if row:
                return row
        s = self.rt.settings
        cap = min(s.daily_limit_per_mailbox, HARD_MAX_PER_MAILBOX)
        row = self.db.one(
            "SELECT mb.* FROM mailboxes mb LEFT JOIN mailbox_daily_counters dc "
            "ON dc.mailbox_id=mb.id AND dc.day=%s AND dc.dry_run=%s "
            "WHERE mb.status='ACTIVE' AND mb.authorised AND mb.daily_limit > 0 "
            "ORDER BY (COALESCE(dc.sent_count, 0) >= LEAST(mb.daily_limit, %s)), "
            "mb.last_assigned_at ASC NULLS FIRST, mb.key LIMIT 1",
            (sending_day(s.sending_timezone), self.is_dry_run(), cap))
        if row is None:
            raise SendError("no authorised, active mailbox to send from")
        return row

    def compose(self, draft: dict, mailbox: dict) -> tuple[dict, str]:
        """(payload, send_hash). Deterministic: the same draft and mailbox always give the same email and hash."""
        s, policy = self.rt.settings, self.rt.policy
        signature = (mailbox.get("signature") or "").strip() or (policy.get("outreach.signature") or "").strip() \
            or f"{mailbox.get('display_name') or s.sender_company_name}\n{mailbox['address']}"
        footer = build_footer(s.sender_company_name, s.sender_postal_address, mailbox["address"])
        logo = signature_logo(policy) if LOGO_MARKER in signature else None
        image = self._image(draft)
        body = place_marker(draft["body"]) if image else draft["body"]      # the image sits before the closing question
        html_doc, text = render(body, signature, footer, logo_cid=logo["cid"] if logo else None,
                                logo_width=logo["width"] if logo else 120,
                                image_cid=image["cid"] if image else None, image_alt=image["alt_text"] if image else "",
                                image_width=self.cfg.outreach.images.display_width,
                                image_link=draft.get("image_link") if image else None)
        payload = {"to": draft["recipient"], "subject": draft["subject"], "display_name": mailbox.get("display_name"),
                   "text": text, "html": html_doc}
        if image:   # bytes are attached at dispatch from the approved image, checked against this hash (D-058)
            payload["image"] = {"sha256": image["sha256"], "cid": image["cid"], "media_type": image["media_type"],
                                "filename": "workflow.jpg"}
        if logo:
            payload["signature_logo"] = {k: logo[k] for k in ("sha256", "cid", "media_type", "filename")}
        canonical = json.dumps({"from": mailbox["address"], **payload}, sort_keys=True, ensure_ascii=False)
        return payload, hashlib.sha256(canonical.encode()).hexdigest()

    def _address_check_reason(self, draft: dict) -> str | None:
        em = self.db.one("SELECT * FROM engine_contact_emails WHERE id=%s", (draft["contact_email_id"],)) \
            if draft["contact_email_id"] else None
        if em is None:
            return None
        if em["source"] == "operator" and em["status"] != "VALID":
            return "you typed this address; the mail server is asked whether it exists before a live send"
        if em["status"] == "VALID" and (em["checked_at"] is None or em["checked_at"] <
                                        datetime.now(timezone.utc) - timedelta(days=self.cfg.sending.verified_max_age_days)):
            return f"the address was verified more than {self.cfg.sending.verified_max_age_days} days ago; it is checked again before a live send"
        return None

    def preview(self, draft_id: str, *, jurisdiction_ack: bool = False) -> Preview:
        draft = self._draft(draft_id)
        mailbox = self.mailbox_for(draft)
        payload, h = self.compose(draft, mailbox)
        dry = self.is_dry_run()
        p = Preview(str(draft["id"]), mailbox, draft["recipient"], draft["subject"], payload["text"], h, dry, draft["country"],
                    rule_for(draft["country"], self.rt.policy), self._address_check_reason(draft))
        p.checks = self.checks(draft, mailbox, dry, send_hash=h, jurisdiction_ack=jurisdiction_ack, address_ok=None)
        return p

    # ------------------------------------------------------------------ checks
    def limits(self, mailbox: dict) -> tuple[int, int, int]:
        s = self.rt.settings
        return (min(int(mailbox["daily_limit"]), s.daily_limit_per_mailbox, HARD_MAX_PER_MAILBOX),
                min(s.daily_global_email_limit, HARD_MAX_GLOBAL),
                min(self.cfg.sending.campaign_daily_limit, HARD_MAX_GLOBAL))

    @staticmethod
    def _usage(c, mailbox_id, campaign_id, day, dry) -> tuple[int, int, int]:
        mb = c.execute("SELECT COALESCE(SUM(sent_count),0) AS n FROM mailbox_daily_counters WHERE mailbox_id=%s AND day=%s AND dry_run=%s",
                       (mailbox_id, day, dry)).fetchone()["n"]
        gl = c.execute("SELECT COALESCE(SUM(sent_count),0) AS n FROM mailbox_daily_counters WHERE day=%s AND dry_run=%s",
                       (day, dry)).fetchone()["n"]
        cp = c.execute("SELECT count(*) AS n FROM outbox o JOIN engine_drafts d ON d.id=o.engine_draft_id WHERE d.campaign_id=%s "
                       "AND o.counter_day=%s AND o.dry_run=%s AND o.status = ANY(%s)", (campaign_id, day, dry, list(COUNTED))).fetchone()["n"]
        return int(mb), int(gl), int(cp)

    @staticmethod
    def idempotency_key(draft_id: str, dry: bool) -> str:
        return hashlib.sha256(f"{'dry' if dry else 'live'}:engine-draft:{draft_id}".encode()).hexdigest()

    def checks(self, draft: dict, mailbox: dict, dry: bool, *, send_hash: str, jurisdiction_ack: bool,
               address_ok: tuple[bool, str] | None) -> list[Check]:
        """`address_ok`: the result of the send-time mail-server check, or None when it has not run (preview)."""
        db, rt, out = self.db, self.rt, []
        did = str(draft["id"])

        # 1 approved, and the approval still matches the stored content
        ap = dr.active_approval(db, did)
        recomputed = dr.draft_hash(draft)
        ok = draft["status"] == DraftStatus.APPROVED and ap is not None and ap["content_hash"] == dr.email_hash(draft) and \
            recomputed == draft["content_hash"]
        out.append(Check("draft_approved", ok, f"approved by {ap['approved_by']}, version {draft['version']}" if ok else
                         f"draft is {draft['status']}" + ("" if ap else "; no active approval") +
                         ("" if recomputed == draft["content_hash"] else "; stored content does not match its hash")))

        # 1b the image: sent only when the operator ticked the box, and then it must be a reviewed image
        why = dr.image_problem(self.cfg, draft) if draft["status"] != DraftStatus.SENT else None
        out.append(Check("image_ready", why is None, why or ("reviewed image attached" if draft.get("include_image")
                                                             else "no image (the box is unticked)")))

        # 2 the draft still passes every check (text, claims still approved, verdict)
        found = dr.problems(db, self.cfg, draft, part="email") if draft["status"] != DraftStatus.SENT else []
        out.append(Check("draft_still_passes", not found, "; ".join(found) or "text, claims and verdict checks pass"))

        # 3 the opportunity is approved
        opp = db.one("SELECT state FROM engine_opportunities WHERE id=%s", (draft["opportunity_id"],))
        out.append(Check("opportunity_approved", opp["state"] == OpportunityState.APPROVED, f"opportunity is {opp['state']}"))

        # 4 the recipient may be written to
        why = dr.recipient_problem(db, draft)
        problems = [why] if why else []
        ct = db.one("SELECT is_mock FROM engine_contacts WHERE id=%s", (draft["contact_id"],)) if draft["contact_id"] else None
        if not dry and ct and ct["is_mock"]:
            problems.append("a fixture contact is never sent to")
        reason = self._address_check_reason(draft)
        if not dry and reason:
            if address_ok is None:
                problems.append("the mail-server check runs when you send")
            elif not address_ok[0]:
                problems.append(address_ok[1])
        detail = "; ".join(problems) or ("dry run: " + reason if dry and reason else "verified or operator-supplied and checked")
        out.append(Check("recipient_allowed", not problems, detail))

        # 5 suppression (email and domain)
        sup = is_suppressed(db, email=draft["recipient"]) if draft["recipient"] else None
        out.append(Check("not_suppressed", sup is None, f"suppressed: {sup['reason']}" if sup else "not suppressed"))

        # 6 the email is exactly the one previewed
        _, now_hash = self.compose(draft, mailbox) if draft["recipient"] else (None, "")
        out.append(Check("content_matches_preview", bool(send_hash) and now_hash == send_hash,
                         "the email shown is the email sent" if now_hash == send_hash else "the email changed since you opened it; reload"))

        # 7 sending limits
        day = sending_day(rt.settings.sending_timezone)
        with db.tx() as c:
            mb_used, gl_used, cp_used = self._usage(c, mailbox["id"], draft["campaign_id"], day, dry)
        mb_lim, gl_lim, cp_lim = self.limits(mailbox)
        ok = mb_used < mb_lim and gl_used < gl_lim and cp_used < cp_lim
        out.append(Check("sending_limits", ok, f"mailbox {mb_used}/{mb_lim}, global {gl_used}/{gl_lim}, campaign {cp_used}/{cp_lim}"))

        # 8 mailbox authorised and healthy
        problems = []
        if not mailbox["authorised"]:
            problems.append("not authorised by the operator")
        if mailbox["status"] != "ACTIVE":
            problems.append(f"mailbox is {mailbox['status'].lower()}: {mailbox['status_reason']}")
        if not dry:
            if not mailbox["provider_ref"]:
                problems.append("no Hostinger mailbox id configured")
            health = mailbox["health"] or {}
            recent = mailbox["last_health_check_at"] and mailbox["last_health_check_at"] > datetime.now(timezone.utc) - timedelta(hours=24)
            if not recent or not health.get("ok"):
                problems.append("no passing health check in the last 24 hours (Mailboxes & controls, Check health)")
        out.append(Check("mailbox_ready", not problems, "; ".join(problems) or f"{mailbox['address']} ready"))

        # 9 controls
        problems = []
        if rt.repo.emergency_stopped():
            problems.append("emergency stop is on")
        if not dry:
            ok_live, why = self.live_permitted()
            if not ok_live:
                problems.append(why)
        out.append(Check("controls_permit", not problems, "; ".join(problems) or ("dry run" if dry else "live sending permitted")))

        # 10 not a duplicate: this draft, this address, this company
        problems = self.duplicates(draft, dry)
        out.append(Check("not_duplicate", not problems, "; ".join(problems) or "no earlier email"))

        # 11 jurisdiction and the footer the law asks for
        country = draft["country"]
        rule = rule_for(country, rt.policy)
        problems = []
        if rule == JurisdictionRule.BLOCK:
            problems.append(f"cold email to {country or 'an unknown country'} is blocked by policy")
        elif rule == JurisdictionRule.REVIEW and not jurisdiction_ack:
            problems.append(f"{country or 'unknown country'}: tick the box to confirm you checked the rules for this country")
        footer = build_footer(rt.settings.sender_company_name, rt.settings.sender_postal_address, mailbox["address"])
        if "unsubscribe" not in footer.lower() or rt.settings.sender_company_name.lower() not in footer.lower():
            problems.append("the footer lacks the sender's name or an opt-out")
        if not dry and not rt.settings.sender_postal_address.strip():
            problems.append("SENDER_POSTAL_ADDRESS is required for live sending")
        out.append(Check("jurisdiction_requirements", not problems, "; ".join(problems) or f"{country or 'unknown'}: {rule.value}"))
        return out

    def duplicates(self, draft: dict, dry: bool) -> list[str]:
        """This draft already sent; this address already emailed by either pipeline; this company emailed recently."""
        db, did, problems = self.db, str(draft["id"]), []
        prior = db.one("SELECT status FROM outbox WHERE idempotency_key=%s", (self.idempotency_key(did, dry),))
        if prior and prior["status"] != "FAILED":
            problems.append(f"this draft is already {prior['status'].lower().replace('_', ' ')}")
        if draft["recipient"]:
            r = draft["recipient"].lower()
            other = db.one("SELECT o.id FROM outbox o LEFT JOIN messages m ON m.id=o.message_id WHERE lower(o.recipient)=%s "
                           "AND o.dry_run=%s AND o.status = ANY(%s) AND (o.engine_draft_id IS NULL OR o.engine_draft_id<>%s) "
                           "AND (o.engine_draft_id IS NOT NULL OR m.sequence_step=0) LIMIT 1", (r, dry, list(IN_FLIGHT), did))
            elsewhere = db.one("SELECT id FROM engine_drafts WHERE lower(recipient)=%s AND status='sent' AND id<>%s LIMIT 1", (r, did))
            if other or elsewhere:
                problems.append("this address already received a first email")
        gap = self.cfg.sending.company_gap_days
        sib = db.one("SELECT d.id FROM engine_drafts d LEFT JOIN outbox o ON o.engine_draft_id=d.id AND o.dry_run=%s AND o.status = ANY(%s) "
                     "WHERE d.company_id=%s AND d.id<>%s AND ((o.id IS NOT NULL AND o.created_at > now() - make_interval(days => %s)) "
                     "OR (d.status='sent' AND d.sent_at > now() - make_interval(days => %s))) LIMIT 1",
                     (dry, list(IN_FLIGHT), draft["company_id"], did, gap, gap))
        if sib:
            problems.append(f"someone at this company was emailed in the last {gap} days")
        return problems

    # ------------------------------------------------------------------ the send-time address check
    def _check_address(self, draft: dict, dry: bool) -> tuple[bool, str] | None:
        if dry or not self._address_check_reason(draft):
            return None
        if self.verifier is None:
            return False, "the mail-server check (Reacher, EMAIL_FINDER=reacher) is not set up, so this address cannot be sent to live"
        try:
            res = self.verifier.verify(draft["recipient"])
        except Exception as exc:                       # the check failing is not a pass
            return False, f"the mail-server check failed: {exc}"
        status = res.status.value if hasattr(res.status, "value") else str(res.status)
        stored = status if status in ("VALID", "INVALID", "ACCEPT_ALL") else "UNKNOWN"     # the table's statuses (AT-41)
        with self.db.tx() as c:
            c.execute("UPDATE engine_contact_emails SET status=%s, provider=%s, checked_at=now(), note=%s WHERE id=%s",
                      (stored, res.provider or "reacher", (res.failure_reason or "")[:300] or None, draft["contact_email_id"]))
            audit(c, "execution", "engine:address_checked", "engine_draft", str(draft["id"]), {"status": status})
        if status == "INVALID":
            return False, "the mail server says this address does not exist"
        return True, f"mail server answered {status}"

    # ------------------------------------------------------------------ send
    def send(self, draft_id: str, *, mailbox_id: str, send_hash: str, jurisdiction_ack: bool = False,
             actor: str = "operator") -> SendReport:
        with span("stage.engine.send", "CHAIN", draft_id=draft_id) as sp:
            rep = self._send(draft_id, mailbox_id, send_hash, jurisdiction_ack, actor)
            sp.set_attribute("dentrebair.send_status", rep.status)
            return rep

    def _send(self, draft_id: str, mailbox_id: str, send_hash: str, ack: bool, actor: str) -> SendReport:
        db, rt = self.db, self.rt
        draft = self._draft(draft_id)
        mailbox = db.one("SELECT * FROM mailboxes WHERE id=%s", (mailbox_id,))
        if mailbox is None:
            return SendReport("BLOCKED", draft_id, detail="mailbox not found")
        assigned = self.mailbox_for(draft) if draft["contact_id"] else None
        owned = draft["contact_id"] and db.one("SELECT mailbox_id FROM engine_contacts WHERE id=%s", (draft["contact_id"],))["mailbox_id"]
        if owned and str(owned) != str(mailbox["id"]):
            return SendReport("BLOCKED", draft_id, detail=f"this person is written to from {assigned['address']}; reload")
        dry = self.is_dry_run()
        address_ok = self._check_address(draft, dry)
        if not ack:                       # D-140: a tick given at Send, kept with the approval, covers a later send
            ap = db.one("SELECT jurisdiction_ack FROM engine_draft_approvals WHERE draft_id=%s AND part='email' "
                        "AND status='active'", (draft_id,))
            ack = bool(ap and ap["jurisdiction_ack"])
        checks = self.checks(draft, mailbox, dry, send_hash=send_hash, jurisdiction_ack=ack, address_ok=address_ok)
        if not all(c.passed for c in checks):
            with db.tx() as c:
                audit(c, actor, "engine:send_blocked", "engine_draft", draft_id, {"failed": [x.__dict__ for x in checks if not x.passed]})
            return SendReport("BLOCKED", draft_id, checks, detail="; ".join(f"{c.name}: {c.detail}" for c in checks if not c.passed))

        payload, h = self.compose(draft, mailbox)
        key = self.idempotency_key(draft_id, dry)
        day = sending_day(rt.settings.sending_timezone)
        mb_lim, gl_lim, cp_lim = self.limits(mailbox)
        max_attempts = int(rt.policy.get("sending.max_send_attempts", 3))

        # ---- reserve (atomic, shared lock with the legacy service)
        with db.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('send-counters'))")
            c.execute("SELECT id FROM mailboxes WHERE id=%s FOR UPDATE", (mailbox["id"],))
            mb_used, gl_used, cp_used = self._usage(c, mailbox["id"], draft["campaign_id"], day, dry)
            if not (mb_used < mb_lim and gl_used < gl_lim and cp_used < cp_lim):
                return SendReport("LIMIT_REACHED", draft_id, checks,
                                  detail=f"mailbox {mb_used}/{mb_lim}, global {gl_used}/{gl_lim}, campaign {cp_used}/{cp_lim}")
            existing = c.execute("SELECT * FROM outbox WHERE idempotency_key=%s FOR UPDATE", (key,)).fetchone()
            if existing:
                if existing["status"] != "FAILED" or existing["attempts"] >= max_attempts or "retryable" not in (existing["last_error"] or ""):
                    return SendReport("DUPLICATE", draft_id, checks, str(existing["id"]), f"already {existing['status'].lower()}")
                outbox_id = existing["id"]
                c.execute("UPDATE outbox SET status='SENDING', attempts=attempts+1, last_attempt_at=now(), counter_day=%s, mailbox_id=%s, "
                          "content_hash=%s, payload=%s, updated_at=now() WHERE id=%s", (day, mailbox["id"], h, J(payload), outbox_id))
            else:
                outbox_id = c.execute(
                    "INSERT INTO outbox(engine_draft_id, idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, "
                    "attempts, last_attempt_at, payload) VALUES (%s,%s,%s,%s,%s,%s,%s,'SENDING',1,now(),%s) RETURNING id",
                    (draft_id, key, h, mailbox["id"], draft["recipient"], dry, day, J(payload))).fetchone()["id"]
            c.execute("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,%s,1) "
                      "ON CONFLICT (mailbox_id, day, dry_run) DO UPDATE SET sent_count=mailbox_daily_counters.sent_count+1",
                      (mailbox["id"], day, dry))
            if draft["contact_id"] and not owned:
                c.execute("UPDATE engine_contacts SET mailbox_id=%s, updated_at=now() WHERE id=%s", (mailbox["id"], draft["contact_id"]))
                c.execute("UPDATE mailboxes SET last_assigned_at=clock_timestamp() WHERE id=%s", (mailbox["id"],))
        outbox_id = str(outbox_id)

        # ---- dispatch (exactly one provider call)
        if dry:
            status, detail, retryable = "DRY_RUN", "dry run: recorded, not sent", False
        else:
            try:
                res = self.tools.invoke("mail.send", {"mailbox_ref": mailbox["provider_ref"], "payload": self._with_logo(payload, draft_id)})
                status, detail, retryable = res.status, res.detail, res.retryable
            except ToolTimeout as exc:
                status, detail, retryable = "UNCERTAIN", f"timeout: {exc}", False
            except Exception as exc:          # failure after dispatch began: it may have gone out
                status, detail, retryable = "UNCERTAIN", f"error during send: {exc}", False
        return self._finalise(outbox_id, draft_id, status, detail, retryable, actor, checks)

    def _image(self, draft: dict) -> dict | None:
        """The draft's image when its box is ticked (part of the approved content), or None."""
        if not draft.get("image_sha256") or not draft.get("include_image"):
            return None
        row = self.db.one("SELECT sha256, media_type, alt_text FROM engine_draft_images WHERE id=%s AND draft_id=%s",
                          (draft["image_id"], draft["id"]))
        if row is None or row["sha256"] != draft["image_sha256"]:
            raise SendError("the draft's image record does not match its hash")
        from dentrebair.engine.images import cid_for
        return {**row, "cid": cid_for(row["sha256"])}

    def _with_logo(self, payload: dict, draft_id: str) -> dict:
        """Attach the inline image and the signature logo. Each is checked against the hash in the approved payload."""
        atts = []
        img = payload.get("image")
        if img:
            row = self.db.one("SELECT bytes FROM engine_draft_images WHERE draft_id=%s AND sha256=%s LIMIT 1", (draft_id, img["sha256"]))
            data = bytes(row["bytes"]) if row else b""
            if hashlib.sha256(data).hexdigest() != img["sha256"]:
                raise RuntimeError("the approved image bytes do not match their hash")
            atts.append({"filename": img["filename"], "content": base64.b64encode(data).decode(), "contentType": img["media_type"],
                         "cid": img["cid"], "encoding": "base64"})
        lg = payload.get("signature_logo")
        if lg:
            current = signature_logo(self.rt.policy)
            if current is None or current["sha256"] != lg["sha256"]:
                raise RuntimeError("the signature logo file changed since the email was shown")
            atts.append({"filename": lg["filename"], "content": base64.b64encode(current["path"].read_bytes()).decode(),
                         "contentType": lg["media_type"], "cid": lg["cid"], "encoding": "base64"})
        return {**payload, "attachments": atts} if atts else payload

    def _finalise(self, outbox_id: str, draft_id: str, status: str, detail: str, retryable: bool, actor: str,
                  checks: list[Check]) -> SendReport:
        with self.db.tx() as c:
            ob = c.execute("SELECT * FROM outbox WHERE id=%s FOR UPDATE", (outbox_id,)).fetchone()
            if status == "ACCEPTED":
                c.execute("UPDATE outbox SET status='ACCEPTED', accepted_at=now(), last_error=NULL, updated_at=now() WHERE id=%s", (outbox_id,))
                mark_sent(c, draft_id, via="hostinger", actor=actor)
                result = "SENT"
            elif status == "DRY_RUN":
                c.execute("UPDATE outbox SET status='DRY_RUN_RECORDED', updated_at=now() WHERE id=%s", (outbox_id,))
                result = "DRY_RUN_RECORDED"
            elif status == "FAILED":
                c.execute("UPDATE outbox SET status='FAILED', last_error=%s, updated_at=now() WHERE id=%s",
                          (("retryable: " if retryable else "permanent: ") + detail[:900], outbox_id))
                release(c, ob)
                result = "FAILED"
            else:
                c.execute("UPDATE outbox SET status='UNCERTAIN', last_error=%s, updated_at=now() WHERE id=%s", (detail[:900], outbox_id))
                c.execute("UPDATE engine_draft_approvals SET status='consumed' WHERE draft_id=%s AND part='email' AND status='active'", (draft_id,))
                result = "UNCERTAIN"
            audit(c, actor, f"engine:send_{result.lower()}", "engine_draft", draft_id, {"outbox_id": outbox_id, "detail": detail[:300]})
        self._update_failure_health(outbox_id)
        return SendReport(result, draft_id, checks, outbox_id, detail)

    def live_permitted(self) -> tuple[bool, str]:
        """Live sending needs the env switch and a live transport (D-083: no safety-test run is required)."""
        if not self.rt.settings.live_sending_enabled:
            return False, "LIVE_SENDING_ENABLED=false"
        if not self.rt.transport.is_live:
            return False, "mail transport is not live"
        return True, "live sending permitted"

    def _update_failure_health(self, outbox_id: str) -> None:
        """A mailbox whose last few live sends all failed is paused."""
        ob = self.db.one("SELECT mailbox_id, dry_run FROM outbox WHERE id=%s", (outbox_id,))
        if ob is None or ob["dry_run"]:
            return
        n = int(self.rt.policy.get("sending.consecutive_failures_pause", 3))
        recent = self.db.all("SELECT status FROM outbox WHERE mailbox_id=%s AND dry_run=false "
                             "ORDER BY last_attempt_at DESC NULLS LAST LIMIT %s", (ob["mailbox_id"], n))
        if len(recent) == n and all(r["status"] == "FAILED" for r in recent):
            from dentrebair.execution.mailboxes import set_mailbox_status
            set_mailbox_status(self.db, str(ob["mailbox_id"]), "PAUSED", f"{n} consecutive send failures", "system")

    def reconcile_pending(self) -> dict[str, str]:
        """Every live send whose outcome is unknown, or accepted in the last 3 days without its Sent-folder copy, is
        looked up. Sends recorded by hand (D-114) are not: the app never sent them."""
        rows = self.db.all("SELECT id FROM outbox WHERE dry_run=false AND engine_draft_id IS NOT NULL AND NOT manual "
                           "AND (status IN ('UNCERTAIN','SENDING') OR "
                           "(status='ACCEPTED' AND provider_sent_uid IS NULL AND accepted_at > now() - interval '3 days'))")
        out = {}
        for r in rows:
            try:
                out[str(r["id"])] = self.reconcile(str(r["id"]))
            except Exception as exc:  # noqa: BLE001  one unreadable mailbox must not stop the others
                out[str(r["id"])] = f"error: {exc}"
        return out

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self, outbox_id: str, actor: str = "reconciler") -> str:
        """Search the Sent folder for an engine send whose outcome is unknown (or accepted, to learn its Message-ID)."""
        db = self.db
        ob = db.one("SELECT o.*, mb.provider_ref FROM outbox o JOIN mailboxes mb ON mb.id=o.mailbox_id "
                    "WHERE o.id=%s AND o.engine_draft_id IS NOT NULL", (outbox_id,))
        if ob is None or ob["dry_run"]:
            return ob["status"] if ob else "MISSING"
        if ob["status"] not in ("UNCERTAIN", "ACCEPTED", "SENDING") or (ob["status"] == "ACCEPTED" and ob["provider_sent_uid"]):
            return ob["status"]
        since = (ob["last_attempt_at"] or ob["created_at"]).date() - timedelta(days=1)
        with span("engine.reconcile", "CHAIN", outbox_id=outbox_id, prior_status=ob["status"]):
            found = self.tools.invoke("mail.find_sent", {"mailbox_ref": ob["provider_ref"], "recipient": ob["recipient"],
                                                         "subject": ob["payload"]["subject"], "body": ob["payload"]["text"],
                                                         "since": since})
        did = str(ob["engine_draft_id"])
        if found.found:
            with db.tx() as c:
                c.execute("UPDATE outbox SET status='ACCEPTED', accepted_at=COALESCE(accepted_at, now()), provider_sent_uid=%s, "
                          "provider_message_id=%s, last_error=NULL, updated_at=now() WHERE id=%s", (found.uid, found.message_id, outbox_id))
                if ob["status"] != "ACCEPTED":
                    mark_sent(c, did, via="hostinger", actor=actor)
                audit(c, actor, "engine:reconcile_found", "outbox", outbox_id, {"uid": found.uid})
            return "ACCEPTED"
        if ob["status"] in ("UNCERTAIN", "SENDING"):
            grace = int(self.rt.policy.get("sending.reconcile_grace_minutes", 10))
            if (ob["last_attempt_at"] or ob["created_at"]) < datetime.now(timezone.utc) - timedelta(minutes=grace):
                with db.tx() as c:
                    c.execute("UPDATE outbox SET status='FAILED', last_error=%s, updated_at=now() WHERE id=%s",
                              (f"retryable: not found in the Sent folder {grace} min after the attempt", outbox_id))
                    release(c, ob)
                    if ob.get("engine_followup_step") is None:    # D-112: a follow-up has no approval of its own to reopen
                        cur = c.execute("SELECT * FROM engine_drafts WHERE id=%s", (did,)).fetchone()
                        c.execute("UPDATE engine_draft_approvals SET status='active' WHERE draft_id=%s AND part='email' "
                                  "AND status='consumed' AND content_hash=%s", (did, dr.email_hash(cur)))
                    audit(c, actor, "engine:reconcile_not_found", "outbox", outbox_id, {})
                return "FAILED"
        return ob["status"]


def release(c, ob: dict) -> None:
    c.execute("UPDATE mailbox_daily_counters SET sent_count=GREATEST(sent_count-1,0) WHERE mailbox_id=%s AND day=%s AND dry_run=%s",
              (ob["mailbox_id"], ob["counter_day"], ob["dry_run"]))


def mark_sent(c, draft_id: str, *, via: str, actor: str) -> None:
    """The draft is sent: it never changes again, its approval is consumed and the opportunity moves to `sent`."""
    row = c.execute("SELECT opportunity_id, status FROM engine_drafts WHERE id=%s FOR UPDATE", (draft_id,)).fetchone()
    if row["status"] == DraftStatus.SENT:
        return
    c.execute("UPDATE engine_drafts SET status='sent', sent_at=now(), sent_via=%s, updated_at=now() WHERE id=%s", (via, draft_id))
    c.execute("UPDATE engine_draft_approvals SET status='consumed' WHERE draft_id=%s AND part='email' AND status='active'", (draft_id,))
    opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (row["opportunity_id"],)).fetchone()
    if opp["state"] == OpportunityState.APPROVED:
        transition_opportunity(c, str(row["opportunity_id"]), OpportunityState.SENT, actor=actor)


def mark_sent_elsewhere(db, cfg: EngineConfig, draft_id: str, *, actor: str) -> None:
    """The operator sent the approved email themself (from the CSV export). Recorded, never sent from here."""
    with db.tx() as c:
        row = c.execute("SELECT * FROM engine_drafts WHERE id=%s FOR UPDATE", (draft_id,)).fetchone()
        if row is None:
            raise SendError("draft not found")
        ap = c.execute("SELECT * FROM engine_draft_approvals WHERE draft_id=%s AND part='email' AND status='active'",
                       (draft_id,)).fetchone()
        if row["status"] != DraftStatus.APPROVED or ap is None or ap["content_hash"] != dr.email_hash(row) or \
                dr.draft_hash(row) != row["content_hash"]:
            raise SendError("only the approved version can be recorded as sent")
        live = c.execute("SELECT status FROM outbox WHERE engine_draft_id=%s AND NOT dry_run AND status = ANY(%s) LIMIT 1",
                         (draft_id, list(IN_FLIGHT))).fetchone()
        if live:
            raise SendError(f"a send from here is already {live['status'].lower()}")
        mark_sent(c, draft_id, via="elsewhere", actor=actor)
        audit(c, actor, "engine:sent_elsewhere", "engine_draft", draft_id, {"hash": row["content_hash"]})


# ---------------------------------------------------------------- FR-13 outcomes
def record_outcome(db, opportunity_id: str, outcome: Outcome | str, *, actor: str, note: str | None = None,
                   event_id: str | None = None) -> str:
    outcome = Outcome(outcome)
    with db.tx() as c:
        opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s FOR UPDATE", (opportunity_id,)).fetchone()
        if opp is None:
            raise SendError("opportunity not found")
        if opp["state"] not in (OpportunityState.SENT, OpportunityState.CLOSED):
            raise SendError(f"an outcome is recorded after the email is sent; this opportunity is {opp['state']}")
        if event_id and c.execute("SELECT 1 AS x FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id JOIN engine_drafts d "
                                  "ON d.id=o.engine_draft_id WHERE e.id=%s AND d.opportunity_id=%s",
                                  (event_id, opportunity_id)).fetchone() is None:
            raise SendError("that reply belongs to another opportunity")
        oid = str(c.execute("INSERT INTO engine_outcomes(opportunity_id, outcome, note, mailbox_event_id, recorded_by) "
                            "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                            (opportunity_id, outcome.value, (note or "").strip()[:2000] or None, event_id, actor)).fetchone()["id"])
        if opp["state"] == OpportunityState.SENT:
            transition_opportunity(c, opportunity_id, OpportunityState.CLOSED, actor=actor)
        audit(c, actor, "engine:outcome", "engine_opportunity", opportunity_id, {"outcome": outcome.value, "event": event_id})
    return oid


def suggested_outcome(event: dict) -> Outcome | None:
    """What a mailbox event suggests. The operator confirms or picks another; nothing is recorded automatically."""
    kind, label = event["kind"], event.get("classification")
    if kind == "BOUNCE" and label == "HARD":
        return Outcome.BOUNCED
    if kind == "OPT_OUT" or label == "OPT_OUT":
        return Outcome.OPTED_OUT
    if kind == "REPLY" and (event.get("details") or {}).get("meeting_requested"):
        return Outcome.MEETING
    if kind == "REPLY" and label == "POSITIVE":
        return Outcome.POSITIVE_RESPONSE
    return None


def events_for(db, draft_id: str) -> list[dict]:
    return db.all("SELECT e.* FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id WHERE o.engine_draft_id=%s "
                  "ORDER BY e.received_at NULLS LAST, e.created_at", (draft_id,))


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def mark_sent_by_hand(db, draft_id: str, *, mailbox_id: str, recipient: str | None, actor: str) -> str:
    """D-114: the operator sent this email themself, from one of the app's mailboxes. Recorded as an outbox row (manual)
    so a reply to it is matched and follow-ups count it; nothing is sent and none of the daily limit is used. Their own
    text may differ from the draft, so no check or approval applies. Returns the outbox id."""
    with db.tx() as c:
        d = c.execute("SELECT * FROM engine_drafts WHERE id=%s FOR UPDATE", (draft_id,)).fetchone()
        if d is None:
            raise SendError("draft not found")
        if d["status"] == DraftStatus.SENT:
            raise SendError("already recorded as sent")
        if d["status"] == DraftStatus.REJECTED:
            raise SendError("you rejected this prospect")
        to = (recipient or d["recipient"] or "").strip().lower()
        if not EMAIL_RE.match(to):
            raise SendError("type the address you sent it to")
        mb = c.execute("SELECT id FROM mailboxes WHERE id=%s", (mailbox_id,)).fetchone()
        if mb is None:
            raise SendError("pick the mailbox you sent it from")
        live = c.execute("SELECT status FROM outbox WHERE engine_draft_id=%s AND NOT dry_run AND status = ANY(%s) LIMIT 1",
                         (draft_id, list(IN_FLIGHT))).fetchone()
        if live:
            raise SendError(f"a send from here is already {live['status'].lower()}")
        if to != (d["recipient"] or "").lower():
            c.execute("UPDATE engine_drafts SET recipient=%s, updated_at=now() WHERE id=%s", (to, draft_id))
        outbox_id = str(c.execute(
            "INSERT INTO outbox(engine_draft_id, idempotency_key, content_hash, mailbox_id, recipient, dry_run, counter_day, status, "
            "attempts, accepted_at, manual, payload) VALUES (%s,%s,%s,%s,%s,false,%s,'ACCEPTED',0,now(),true,%s) "
            "ON CONFLICT (idempotency_key) DO UPDATE SET updated_at=now() RETURNING id",
            (draft_id, f"manual:{draft_id}", dr.email_hash(d), mailbox_id, to, datetime.now(timezone.utc).date(),
             J({"manual": True, "subject": d["subject"], "text": d["body"]}))).fetchone()["id"])
        opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (d["opportunity_id"],)).fetchone()
        if opp and opp["state"] == OpportunityState.READY_FOR_REVIEW:
            transition_opportunity(c, str(d["opportunity_id"]), OpportunityState.APPROVED, actor=actor)
        mark_sent(c, draft_id, via="elsewhere", actor=actor)
        audit(c, actor, "engine:sent_by_hand", "engine_draft", draft_id, {"outbox_id": outbox_id, "recipient": to})
    return outbox_id
