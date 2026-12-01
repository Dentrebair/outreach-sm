"""Builders for test worlds. Everything goes through the real persistence and policy code."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.execution.mailboxes import assign_mailbox, authorise_mailbox, sync_mailboxes
from dentrebair.execution.messages import create_message
from dentrebair.integrations.hostinger.transport import InboundMessage, MailTransport, SendOutcome, SendStatus, SentCopy
from dentrebair.integrations.enrichment.adapter import MockEnrichment
from dentrebair.integrations.search.fetch import FixtureFetcher
from dentrebair.integrations.search.fixture import FixtureCorpus, FixtureSearch
from dentrebair.orchestrator.runtime import build_runtime
from dentrebair.policies.outreach_rules import build_footer
from dentrebair.schemas.common import Basis, EvidenceClass, Level, TemporalStatus
from dentrebair.schemas.research import Challenge, InvestigationReport, ProcessActivity, ProcessModel, RootCause, TechItem
from dentrebair.schemas.solution import (ActivityWorkload, AlgorithmAssessment, AutomationComponent, CriterionScore, Outcome,
                                         SolutionDesign)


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


# ------------------------------------------------------------------ artifact builders
def activity(ref, name, *, manual=True, existing=0.0, basis=Basis.ASSUMED, refs=(), tech=()):
    return ProcessActivity(ref=ref, name=name, role="Ops executive", department="Operations", is_manual=manual, basis=basis,
                           evidence_refs=list(refs), existing_automation_fraction=existing, existing_automation_tech=list(tech))


def process(activities, challenge_ref="C1", root_refs=("E1",)):
    return ProcessModel(challenge_ref=challenge_ref, process_name="Order fulfilment", objective="Ship correct orders on time",
                        trigger="Customer order received", inputs=["order"], outputs=["shipment"], roles=["Ops executive"],
                        systems=["Spreadsheet"], activities=activities,
                        root_cause=RootCause(statement="Manual re-keying between systems", classification=EvidenceClass.SUPPORTED_INFERENCE,
                                             evidence_refs=list(root_refs)))


def workload(ref, freq=100, minutes=10, auto=(0.8, 0.8, 0.8), review=(0.0, 0.0, 0.0), freq_range=None, min_range=None,
             feasibility=Level.HIGH):
    fr = freq_range or (freq, freq, freq)
    mr = min_range or (minutes, minutes, minutes)
    return ActivityWorkload(activity_ref=ref, frequency_per_month={"low": fr[0], "central": fr[1], "high": fr[2]},
                            minutes_per_occurrence={"low": mr[0], "central": mr[1], "high": mr[2]},
                            automatable_fraction={"low": auto[0], "central": auto[1], "high": auto[2]},
                            residual_review_fraction={"low": review[0], "central": review[1], "high": review[2]},
                            integration_feasibility=feasibility)


def criterion(score, refs=()):
    return CriterionScore(score=score, evidence_refs=list(refs), rationale="test")


def no_algorithm():
    return AlgorithmAssessment(decision_complexity=criterion(1), frequency_scale=criterion(1), data_availability=criterion(1),
                               measurable_objective=criterion(1), identifiable_constraints=criterion(1), benefit_over_simpler=criterion(0))


def strong_algorithm(refs=("E1",)):
    return AlgorithmAssessment(decision_complexity=criterion(3, refs), frequency_scale=criterion(3, refs), data_availability=criterion(2, refs),
                               measurable_objective=criterion(3, refs), identifiable_constraints=criterion(3, refs),
                               benefit_over_simpler=criterion(3, refs), recommended_algorithm="constraint_programming",
                               simpler_baseline="earliest due date rule", objective="minimise weighted tardiness")


def solution(workloads, components, algorithm=None, challenge_ref="C1", credibility=Level.MEDIUM):
    return SolutionDesign(challenge_ref=challenge_ref, algorithm=algorithm or no_algorithm(), workload=workloads, automation=components,
                          existing_automation_considered=["checked ERP"], required_data=["orders"], integrations=["email"],
                          human_decision_points=["exceptions"],
                          expected_outcomes=[Outcome(description="Faster order confirmation", measure="hours to confirm",
                                                     linked_challenge_ref=challenge_ref)],
                          smallest_useful_implementation="Automate order intake for one channel", estimate_credibility=credibility)


def component(name, refs, ai=False):
    return AutomationComponent(name=name, activity_refs=list(refs), description=f"{name} automation", uses_ai=ai,
                               ai_justification="unstructured emails" if ai else None)


def challenge(ref="C1", refs=("E1",), temporal=TemporalStatus.CURRENT, operational=True, resolution=()):
    return Challenge(ref=ref, statement="Supplier shortages and slow purchase approvals delay orders", classification=EvidenceClass.REPORTED_EXPERIENCE,
                     temporal_status=temporal, evidence_refs=list(refs), affected_process="Procurement and order fulfilment",
                     is_operational=operational, resolution_evidence_refs=list(resolution))


def report(challenges, tech=()):
    return InvestigationReport(products_services=[], customers=[], challenges=challenges,
                               existing_technology=[TechItem(name=t, function_covered=t, classification=EvidenceClass.VERIFIED_FACT) for t in tech],
                               summary="test")


# ------------------------------------------------------------------ execution world
def seed_sendable(rt, *, email_status="VALID", is_mock=False, scope=(72.0, 64.0), country="IN", contact_name="Asha Rao",
                  company="Acme Foods", domain="acmefoods.in", mailbox_key=None, campaign_id=None, approve=True):
    """Create a RUNNING campaign with one qualified opportunity, a verified contact and an evaluated message."""
    repo, db = rt.repo, rt.db
    sync_mailboxes(rt)
    for mb in db.all("SELECT id FROM mailboxes"):
        authorise_mailbox(db, str(mb["id"]), "test-operator")
        db.run("UPDATE mailboxes SET provider_ref=COALESCE(provider_ref, 'AC' || key), health='{\"ok\": true}', last_health_check_at=now() WHERE id=%s",
               (mb["id"],))
    if campaign_id is None:
        campaign_id = repo.create_campaign("test", {"industry": "food"}, "APPROVAL_REQUIRED", 60)
        repo.set_campaign_status(campaign_id, "RUNNING", "test")
    company_id, _ = repo.upsert_company(name=company, website=f"https://{domain}", country=country)
    pid, _ = repo.add_prospect(campaign_id, company_id, "AWAITING_APPROVAL")
    art = repo.save_artifact(pid, "process:C1", {"activities": []})
    opp = repo.create_opportunity(prospect_id=pid, challenge_ref="C1", challenge="Manual order entry", decision="QUALIFIED", reasons=["ok"],
                                  gates=[], scope_central=scope[0], scope_conservative=scope[1], scope_optimistic=90, algorithm_qualifies=False,
                                  priority=0.5, process_artifact_id=art, solution_artifact_id=art, qualification_artifact_id=art)
    cid = repo.upsert_contact(company_id=company_id, full_name=contact_name, role="Head of Operations", seniority="FUNCTIONAL_DECISION_MAKER",
                              relevance="owns fulfilment", linkedin_url=f"https://linkedin.com/in/{contact_name.lower().replace(' ', '-')}",
                              country=country, employment_status="VERIFIED", employment_evidence=[], source_urls=[])
    email = f"{contact_name.split()[0].lower()}@{domain}"
    eid = repo.add_contact_email(contact_id=cid, email=email, status=email_status, verified_at=datetime.now(timezone.utc), provider="reachhunt",
                                 provider_ref="r1", contact_source="test", confidence=0.9, failure_reason=None, is_mock=is_mock)
    if mailbox_key:
        mb = db.one("SELECT id FROM mailboxes WHERE key=%s", (mailbox_key,))
        thread = db.one("INSERT INTO threads(contact_id, mailbox_id) VALUES (%s,%s) RETURNING id", (cid, mb["id"]))
        mailbox_id, thread_id = str(mb["id"]), str(thread["id"])
    else:
        mailbox_id, thread_id = assign_mailbox(db, cid)
    footer = build_footer(rt.settings.sender_company_name, rt.settings.sender_postal_address, "x")
    mid = create_message(db, opportunity_id=opp, contact_id=cid, contact_email_id=eid, thread_id=thread_id, mailbox_id=mailbox_id,
                         recipient=email, subject=f"Order entry at {company}", body="Body text " * 20, signature="Deepak", footer=footer,
                         status="APPROVAL_REQUIRED", evaluation={"passed": True}, evaluation_passed=True, revision_count=0, claims=[],
                         created_by="test")
    if approve:
        from dentrebair.execution.messages import approve as do_approve
        do_approve(db, mid, "test-operator")
    return {"campaign_id": campaign_id, "prospect_id": pid, "opportunity_id": opp, "contact_id": cid, "email": email, "message_id": mid,
            "mailbox_id": mailbox_id, "company_id": company_id}


def attest_controls(rt):
    rt.repo.set_control("controls_attestation", {"passed": True, "tests": "critical"}, "test")


def days_ago(n: int) -> date:
    return date.today() - timedelta(days=n)
