"""Stage 5: outreach drafting with deterministic checks and an independent evaluator.

The evaluator runs on a different model tier (different model family by default), receives
only the draft and the evidence/solution facts, and never sees the drafter's prompt. Drafts
get a bounded number of revisions; a draft that still fails goes to the operator rather than
being regenerated until some evaluator run happens to pass.
"""
from __future__ import annotations

from dentrebair.agents.base import compact, evidence_records, run_worker
from dentrebair.agents.playbooks import get_version
from dentrebair.agents.contacts.stage import best_contact
from dentrebair.config import automation_threshold
from dentrebair.execution.mailboxes import assign_mailbox
from dentrebair.agents.outreach.infographic import build_infographic
from dentrebair.execution.messages import active_asset, create_message, record_evaluation, set_image
from dentrebair.execution.render import place_marker, plain_body
from dentrebair.policies.estimates import savings_estimate
from dentrebair.execution.suppression import is_suppressed
from dentrebair.orchestrator.budget import Budget
from dentrebair.policies.jurisdiction import JurisdictionRule, rule_for
from dentrebair.policies.outreach_rules import NUMBER_RE, build_footer, check_draft, word_count
from dentrebair.schemas.common import TemporalStatus
from dentrebair.schemas.outreach import EmailDraft, EvaluationVerdict, OutreachEvaluation, RuleViolation
from dentrebair.telemetry.tracing import span

CRITICAL = ("factual_accuracy", "evidence_relevance", "problem_solution_alignment", "existing_automation_awareness")
OTHER = ("personalisation", "outcome_clarity", "tone_and_clarity")


class OutreachContext:
    """Facts an email may rely on, assembled once per opportunity."""

    def __init__(self, rt, prospect: dict, opportunity: dict, parts: dict | None = None):
        """`parts` (process, solution, qualification, investigation payloads and an optional playbook) lets a preview
        build the context from designs that were never stored as an opportunity."""
        self.rt, self.prospect, self.opportunity = rt, prospect, opportunity
        pid = str(prospect["id"])
        self.records = evidence_records(rt.repo.list_evidence(pid))
        if parts is None:
            process = rt.repo.get_artifact(str(opportunity["process_artifact_id"]))["payload"]
            self.solution = rt.repo.get_artifact(str(opportunity["solution_artifact_id"]))["payload"]
            qual = rt.repo.get_artifact(str(opportunity["qualification_artifact_id"]))["payload"]
            inv = rt.repo.latest_artifact(pid, "investigation")["payload"]
            self.playbook = get_version(rt.db, opportunity.get("playbook_version_id"))
        else:
            process, self.solution, qual, inv = parts["process"], parts["solution"], parts["qualification"], parts["investigation"]
            self.playbook = parts.get("playbook")
        self.challenge = next((c for c in inv["challenges"] if c["ref"] == opportunity["challenge_ref"]), {})
        self.existing_tech = inv.get("existing_technology", [])
        redundant = set(qual.get("redundant_components", []))
        self.components = [c for c in self.solution["automation"] if c["name"] not in redundant]
        self.outcomes = self.solution["expected_outcomes"]
        self.root_cause = process["root_cause"]
        self.process = process
        self.estimate = savings_estimate(qual.get("scope") or {})
        # Only verified, current evidence may be cited to the recipient.
        self.citable = {r: e for r, e in self.records.items()
                        if e.usable and e.temporal_status not in (TemporalStatus.HISTORICAL, TemporalStatus.RESOLVED)}
        self.allowed_urls = {e.url for e in self.citable.values()}
        supported = [e.excerpt for e in self.citable.values()] + [o.get("quantified_claim") or "" for o in self.outcomes
                                                                   if o.get("evidence_refs")]
        if self.estimate:
            supported.append(self.estimate.phrase)
        self.supported_text = "\n".join(supported)
        self.estimate_numbers = set(NUMBER_RE.findall(self.estimate.phrase)) if self.estimate else set()
        self.solution_names = {c["name"] for c in self.components} | {o["description"] for o in self.outcomes}

    def evidence_lines(self) -> str:
        return "\n".join(f'{r} | {e.url} | {e.observed_date or "date unknown"} | {e.classification.value} | "{e.excerpt[:300]}"'
                         for r, e in self.citable.items()) or "(none)"

    def brief(self, contact: dict, sender: str) -> str:
        comps = [{"name": c["name"], "description": c["description"], "extends": c.get("extends_existing_system")} for c in self.components[:3]]
        outcomes = [{"description": o["description"], "measure": o["measure"], "quantified_claim": o.get("quantified_claim") if o.get("evidence_refs") else None}
                    for o in self.outcomes[:3]]
        return (f"Recipient: {contact['full_name']}, {contact['role']} at {self.prospect['company_name']}\n"
                f"Why them: {contact.get('relevance')}\nSender: {sender}\n\n"
                f"Business challenge ({self.challenge.get('ref')}): {self.challenge.get('statement')}\n"
                f"Root cause (as {self.root_cause.get('classification')}): {self.root_cause.get('statement')}\n\n"
                f"Citable evidence (ref | url | date | class | quote):\n{self.evidence_lines()}\n\n"
                f"Existing technology they already use (do not propose what these already do): {compact(self.existing_tech)}\n\n"
                f"Proposed automation (pick 1-3): {compact(comps)}\nExpected outcomes: {compact(outcomes)}\n"
                f"What people still do: {compact(self.solution.get('human_decision_points') or [])}\n"
                f"Smallest useful first step: {self.solution.get('smallest_useful_implementation')}\n"
                f"Approved savings estimate (quote verbatim or omit; it is the only number you may add): "
                f"{self.estimate.phrase if self.estimate else 'none - do not state any savings figure'}")


def evaluate_draft(rt, ctx: OutreachContext, draft: EmailDraft, contact: dict, email_row: dict | None,
                   budget: Budget | None, recipient_checks: bool = True) -> EvaluationVerdict:
    """recipient_checks=False only for previews, which have no real recipient; nothing previewed is ever sent."""
    violations = check_draft(draft, allowed_urls=ctx.allowed_urls, valid_refs=set(ctx.citable), solution_names=ctx.solution_names,
                             supported_text=ctx.supported_text, company_name=ctx.prospect["company_name"], policy=rt.policy,
                             estimate_numbers=ctx.estimate_numbers, word_range=ctx.playbook.word_range if ctx.playbook else None)
    failed: list[str] = []
    # deterministic dimensions
    t = automation_threshold(rt.settings, rt.policy)
    opp = ctx.opportunity
    if not (opp["decision"] == "QUALIFIED" and opp["scope_conservative"] is not None and float(opp["scope_conservative"]) > t):
        violations.append(RuleViolation(rule="automation_qualification", detail="opportunity not qualified above threshold"))
    allowed = set(rt.policy.get("contacts.eligible_verification_statuses") or ["VALID"])
    if recipient_checks:
        if not email_row or email_row["verification_status"] not in allowed:
            violations.append(RuleViolation(rule="contact_verification", detail="recipient email not verified"))
        if email_row and is_suppressed(rt.db, email=email_row["email"], contact_id=str(contact["id"])):
            violations.append(RuleViolation(rule="communication_eligibility", detail="recipient suppressed"))
        if rule_for(contact.get("country") or ctx.prospect.get("country"), rt.policy) == JurisdictionRule.BLOCK:
            violations.append(RuleViolation(rule="communication_eligibility", detail="jurisdiction policy blocks contact"))
    failed += sorted({v.rule for v in violations})

    llm_eval = None
    evaluator_model = None
    if not violations:
        payload = (f"DRAFT EMAIL\nSubject: {draft.subject}\n\n{plain_body(draft.body)}\n\nCLAIMS THE DRAFT MAKES: {compact(draft.claims)}\n\n"
                   f"FACTS AVAILABLE\nRecipient: {contact['full_name']}, {contact['role']} at {ctx.prospect['company_name']}\n"
                   f"Challenge: {ctx.challenge.get('statement')}\nCitable evidence:\n{ctx.evidence_lines()}\n"
                   f"Existing technology: {compact(ctx.existing_tech)}\nProposed automation: {compact(ctx.components)}\n"
                   f"Expected outcomes: {compact(ctx.outcomes)}\n"
                   f"Approved savings estimate: {ctx.estimate.phrase if ctx.estimate else 'none'}")
        with span("stage.outreach.evaluate", "EVALUATOR"):
            res = run_worker(rt, "outreach_evaluator", payload, OutreachEvaluation, budget, playbook=ctx.playbook)
        ev, evaluator_model = res.output, res.model
        llm_eval = ev.model_dump()
        thr = rt.policy.get("outreach.evaluator_thresholds")
        for d in CRITICAL:
            if getattr(ev, d).score < int(thr["critical_min"]):
                failed.append(d)
        for d in OTHER:
            if getattr(ev, d).score < int(thr["other_min"]):
                failed.append(d)
        if ev.factual_errors:
            failed.append("factual_errors")
        if ev.unsupported_claims:
            failed.append("unsupported_claims")
    return EvaluationVerdict(passed=not failed, deterministic_violations=violations, llm_evaluation=llm_eval,
                             failed_dimensions=failed, word_count=word_count(plain_body(draft.body)), evaluator_model=evaluator_model)


def write_draft(rt, ctx: OutreachContext, contact: dict, email_row: dict | None, sender: str, budget: Budget | None,
                recipient_checks: bool = True) -> tuple[EmailDraft, EvaluationVerdict, int]:
    """Draft, review and revise until the draft passes or revisions run out. Returns (draft, verdict, last attempt)."""
    brief = ctx.brief(contact, sender)
    max_rev = int(rt.policy.get("outreach.max_revisions", 2))
    feedback = ""
    draft, verdict, attempt = None, None, 0
    for attempt in range(max_rev + 1):
        with span("stage.outreach.draft", "CHAIN", attempt=attempt):
            draft = run_worker(rt, "outreach_drafter", brief + (f"\n\nREVISION FEEDBACK (fix all):\n{feedback}" if feedback else ""),
                               EmailDraft, budget, playbook=ctx.playbook).output
        verdict = evaluate_draft(rt, ctx, draft, contact, email_row, budget, recipient_checks)
        if verdict.passed:
            break
        notes = [f"{v.rule}: {v.detail}" for v in verdict.deterministic_violations]
        if verdict.llm_evaluation:
            notes += verdict.llm_evaluation.get("revision_instructions", []) + verdict.llm_evaluation.get("factual_errors", [])
        feedback = "\n".join(f"- {n}" for n in notes)
        if any(v.rule in ("automation_qualification", "contact_verification", "communication_eligibility")
               for v in verdict.deterministic_violations):
            break   # not fixable by rewording
    return draft, verdict, attempt


def draft_outreach(rt, prospect: dict, opportunity: dict, budget: Budget) -> tuple[str | None, bool, str]:
    """Returns (message_id, passed_evaluation, reason)."""
    contact = best_contact(rt, str(prospect["company_id"]))
    if contact is None:
        return None, False, "no eligible contact"
    existing = rt.db.one("SELECT id FROM messages WHERE contact_id=%s AND sequence_step=0 AND status NOT IN ('REJECTED','CANCELLED')",
                         (contact["id"],))
    if existing:
        return str(existing["id"]), False, "a message for this contact already exists"
    mailbox_id, thread_id = assign_mailbox(rt.db, str(contact["id"]))
    mailbox = rt.db.one("SELECT * FROM mailboxes WHERE id=%s", (mailbox_id,))
    email_row = rt.repo.get_contact_email(str(contact["email_id"]))
    ctx = OutreachContext(rt, prospect, opportunity)
    sender = mailbox["display_name"] or rt.settings.sender_company_name
    footer = build_footer(rt.settings.sender_company_name, rt.settings.sender_postal_address, mailbox["address"])
    signature = mailbox["signature"] or (rt.policy.get("outreach.signature") or "").strip() or f"{sender}\n{mailbox['address']}"

    draft, verdict, attempt = write_draft(rt, ctx, contact, email_row, sender, budget)

    body = draft.body.strip()
    infographic_on = bool((rt.policy.get("outreach.infographic") or {}).get("enabled")) and rt.tools.for_principal("outreach").has("image.generate")
    if infographic_on:
        body = place_marker(body)
    mid = create_message(rt.db, opportunity_id=str(opportunity["id"]), contact_id=str(contact["id"]), contact_email_id=str(contact["email_id"]),
                         thread_id=thread_id, mailbox_id=mailbox_id, recipient=contact["email"], subject=draft.subject.strip(),
                         body=body, signature=signature, footer=footer, status="DRAFT", evaluation=None, evaluation_passed=False,
                         revision_count=attempt, claims=[c.model_dump() for c in draft.claims], created_by="outreach_drafter")
    rt.repo.link("message", mid, "opportunity", str(opportunity["id"]))
    for c in draft.claims:
        for ref in c.evidence_refs:
            rt.repo.link("message", mid, "evidence_ref", f"{prospect['id']}:{ref}")
    image = {"required": infographic_on, "passed": not infographic_on, "summary": None}
    if infographic_on and verdict.passed:
        try:
            asset_id, ok, summary = build_infographic(rt, ctx, mid, budget)
        except Exception as exc:          # generation failure: the operator decides (regenerate or send text-only)
            asset_id, ok, summary = None, False, {"problems": [f"generation failed: {exc}"[:300]]}
        image.update(passed=ok, summary=summary)
        if asset_id and ok:
            set_image(rt.db, mid, asset_id, "outreach_drafter")
    _record(rt, mid, verdict, image)
    passed = verdict.passed and image["passed"]
    why = "" if image["passed"] else "; infographic needs operator attention"
    return mid, passed, f"draft {'passed' if verdict.passed else 'failed'} evaluation after {attempt + 1} attempt(s){why}"


def _record(rt, message_id: str, verdict: EvaluationVerdict, image: dict) -> None:
    """Store the combined verdict against the message's current content hash."""
    m = rt.db.one("SELECT content_hash FROM messages WHERE id=%s", (message_id,))
    passed = verdict.passed and image["passed"]
    record_evaluation(rt.db, message_id, verdict.model_dump() | {"passed": passed, "text_passed": verdict.passed, "image": image},
                      passed, m["content_hash"])


def reevaluate_message(rt, message_id: str) -> EvaluationVerdict:
    """Re-run all checks after an operator edit. The verdict binds to the edited content hash (text and image)."""
    m = rt.db.one("SELECT * FROM messages WHERE id=%s", (message_id,))
    opp = rt.repo.get_opportunity(str(m["opportunity_id"]))
    prospect = rt.repo.get_prospect(str(opp["prospect_id"]))
    contact = rt.repo.get_contact(str(m["contact_id"]))
    email_row = rt.repo.get_contact_email(str(m["contact_email_id"])) if m["contact_email_id"] else None
    ctx = OutreachContext(rt, prospect, opp)
    draft = EmailDraft(subject=m["subject"], body=m["body"], claims=m["claims"] or [], cited_urls=[])
    verdict = evaluate_draft(rt, ctx, draft, contact, email_row, None)
    infographic_on = bool((rt.policy.get("outreach.infographic") or {}).get("enabled"))
    asset = active_asset(rt.db, message_id)
    if asset is not None:
        image = {"required": infographic_on, "passed": bool(asset["passed"]), "summary": {"problems": (asset["evaluation"] or {}).get("problems", [])}}
    else:
        # No image: acceptable only if the operator deliberately removed it, or infographics are switched off.
        image = {"required": infographic_on, "passed": (not infographic_on) or bool(m["image_waived"]), "summary": None}
    _record(rt, message_id, verdict, image)
    return verdict
