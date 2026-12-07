"""Email finding: pattern guessing verified with Reacher, before ReachHunt; ReachHunt's email find started by API."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dentrebair.cli import attestation_due
from dentrebair.execution.reachhunt_sync import sync_enrichment
from dentrebair.execution.service import ExecutionService
from dentrebair.integrations.email_finder.reacher import ReacherCheck, ReacherFinder, candidate_addresses, name_parts
from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentRequest
from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.orchestrator.runtime import register_tools
from dentrebair.orchestrator.state import S
from dentrebair.orchestrator.tools import ToolRegistry
from tests.test_reachhunt import world

FIXTURES = Path(__file__).parent / "fixtures" / "reacher"


def real(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# ---------------------------------------------------------------- Reacher output (real responses)
def test_real_rejected_address_maps_to_invalid():
    chk = ReacherCheck.from_output(real("rejected_address.json"))
    assert chk.can_connect_smtp and not chk.is_deliverable and not chk.is_catch_all
    assert chk.status()[0] == EmailStatus.INVALID


def test_real_role_mailbox_is_deliverable_but_not_valid():
    chk = ReacherCheck.from_output(real("real_mailbox_role.json"))
    assert chk.is_deliverable and chk.is_role_account and chk.is_reachable == "risky"
    status, why = chk.status()
    assert status == EmailStatus.UNKNOWN and "role account" in why


def test_catch_all_and_error_objects():
    catch_all = {"input": "a@x.com", "is_reachable": "risky", "smtp": {"can_connect_smtp": True, "is_catch_all": True, "is_deliverable": True}}
    assert ReacherCheck.from_output(catch_all).status()[0] == EmailStatus.ACCEPT_ALL
    errored = {"input": "a@x.com", "is_reachable": "unknown", "smtp": {"type": "SmtpError", "message": "timeout"}, "mx": {}, "misc": {}}
    chk = ReacherCheck.from_output(errored)
    assert chk.status() == (EmailStatus.UNKNOWN, "could not connect to the mail server")


# ---------------------------------------------------------------- candidates
def test_candidate_patterns_most_likely_first():
    c = candidate_addresses("Ravi Menon", "acmefoods.in")
    assert c[:4] == ["ravi.menon@acmefoods.in", "ravi@acmefoods.in", "rmenon@acmefoods.in", "ravimenon@acmefoods.in"]
    assert len(c) == 8 and len(set(c)) == 8


def test_names_are_cleaned():
    assert name_parts("Dr. José García-López (CEO)") == ("jose", "garcialopez")
    assert name_parts("Priya K. Sharma, MBA") == ("priya", "sharma")
    assert candidate_addresses("Cher", "www.Acme.com") == ["cher@acme.com"]
    assert candidate_addresses("", "acme.com") == [] and candidate_addresses("Ravi Menon", "") == []


# ---------------------------------------------------------------- finder logic
class FakeReacher:
    """Answers like Reacher for a scripted mail server."""
    timeout_s = 1.0

    def __init__(self, mailboxes=(), catch_all=False, reachable=True):
        self.mailboxes, self.catch_all, self.reachable, self.checked = set(mailboxes), catch_all, reachable, []

    def check(self, email: str) -> ReacherCheck:
        self.checked.append(email)
        if not self.reachable:
            return ReacherCheck(email=email, is_reachable="unknown", accepts_mail=True)
        if self.catch_all:
            return ReacherCheck(email=email, is_reachable="risky", can_connect_smtp=True, accepts_mail=True, is_catch_all=True, is_deliverable=True)
        ok = email in self.mailboxes
        return ReacherCheck(email=email, is_reachable="safe" if ok else "invalid", can_connect_smtp=True, accepts_mail=True, is_deliverable=ok)


def req(name="Ravi Menon"):
    return EnrichmentRequest(full_name=name, company_domain="acmefoods.in")


def test_finder_stops_at_first_accepted_pattern():
    fake = FakeReacher(mailboxes={"rmenon@acmefoods.in"})
    res = ReacherFinder(fake).find(req())
    assert (res.email, res.status) == ("rmenon@acmefoods.in", EmailStatus.VALID)
    assert fake.checked == ["ravi.menon@acmefoods.in", "ravi@acmefoods.in", "rmenon@acmefoods.in"]
    assert res.provider == "reacher" and not res.is_mock


def test_catch_all_domain_stops_after_one_check():
    fake = FakeReacher(catch_all=True)
    res = ReacherFinder(fake).find(req())
    assert res.email is None and res.status == EmailStatus.ACCEPT_ALL and len(fake.checked) == 1


def test_unanswering_server_stops_after_one_check():
    fake = FakeReacher(reachable=False)
    res = ReacherFinder(fake).find(req())
    assert res.email is None and res.status == EmailStatus.UNKNOWN and len(fake.checked) == 1


def test_every_pattern_rejected():
    fake = FakeReacher()
    res = ReacherFinder(fake, max_candidates=5).find(req())
    assert res.email is None and res.status == EmailStatus.INVALID and len(fake.checked) == 5
    assert "rejected every common pattern" in res.failure_reason


# ---------------------------------------------------------------- in the pipeline: Reacher first, then ReachHunt
def with_finder(rt, fake):
    rt.email_finder = ReacherFinder(fake)
    rt.tools = ToolRegistry()
    register_tools(rt)
    return rt


def test_found_by_pattern_skips_reachhunt(db, policy):
    rt, rh, cid, pid = world(db, policy)
    with_finder(rt, FakeReacher(mailboxes={"ravi.menon@acmefoods.in"}))
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    e = rt.db.one("SELECT * FROM contact_emails")
    assert (e["email"], e["verification_status"], e["provider"], e["contact_source"]) == (
        "ravi.menon@acmefoods.in", "VALID", "reacher", "reacher:pattern_guess")
    assert rt.db.one("SELECT recipient FROM messages")["recipient"] == "ravi.menon@acmefoods.in"
    assert not any(c[0] == "import" for c in rh.calls)          # nothing sent to ReachHunt, no credits used


def test_not_found_by_pattern_goes_to_reachhunt(db, policy):
    rt, rh, cid, pid = world(db, policy)
    with_finder(rt, FakeReacher(catch_all=True))
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_ENRICHMENT
    assert any(c[0] == "import" for c in rh.calls)
    note = rt.db.one("SELECT email_finder_note FROM contacts WHERE full_name='Ravi Menon'")["email_finder_note"]
    assert note.startswith("ACCEPT_ALL") and "catch-all" in note


def test_imported_unverified_email_is_verified_not_guessed(db, policy):
    rt, rh, cid, pid = world(db, policy)
    fake = FakeReacher(mailboxes={"ravi@acmefoods.in"})
    with_finder(rt, fake)
    company = rt.repo.get_prospect(pid)["company_id"]
    contact_id = rt.repo.upsert_contact(company_id=str(company), full_name="Ravi Menon", role="Head of Supply Chain",
                                        seniority="FUNCTIONAL_DECISION_MAKER", relevance="owns suppliers", linkedin_url=None,
                                        country="IN", employment_status="UNVERIFIED", employment_evidence=[], source_urls=[], activity={})
    rt.db.run("UPDATE contacts SET origin='operator_import' WHERE id=%s", (contact_id,))
    rt.repo.add_contact_email(contact_id=contact_id, email="ravi@acmefoods.in", status="NOT_VERIFIED", verified_at=None, provider="operator",
                              provider_ref=None, contact_source="import", confidence=None, failure_reason=None, is_mock=False)
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    assert fake.checked == ["ravi@acmefoods.in"]                 # verified the known address; no guessing needed
    assert rt.db.one("SELECT verification_status FROM contact_emails")["verification_status"] == "VALID"


# ---------------------------------------------------------------- ReachHunt find started by the agent
def queued(db, policy):
    rt, rh, cid, pid = world(db, policy)
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_ENRICHMENT
    return rt, rh, pid


def test_sync_starts_reachhunt_find_once_and_stores_the_result(db, policy):
    rt, rh, pid = queued(db, policy)
    assert sync_enrichment(rt)["find_started"] == 1
    assert sync_enrichment(rt)["find_started"] == 0              # never started (and paid for) twice
    assert [c for c in rh.calls if c[0] == "find"] == [("find", "lead-ravi-menon-ops")]
    rh.finish_search("ravi-menon-ops", "ravi.menon@acmefoods.in")
    stats = sync_enrichment(rt)
    assert stats["found"] == 1 and stats["advanced"] == 1
    assert rt.db.one("SELECT contact_source FROM contact_emails")["contact_source"] == "reachhunt:find_email"


def test_search_that_ends_without_email_is_not_found(db, policy):
    rt, rh, pid = queued(db, policy)
    sync_enrichment(rt)
    rh.finish_search("ravi-menon-ops", None)
    assert sync_enrichment(rt)["not_found"] == 0                 # too early to tell
    rt.db.run("UPDATE contacts SET reachhunt_find_requested_at = now() - interval '10 minutes'")
    assert sync_enrichment(rt)["not_found"] == 1
    assert rt.repo.get_prospect(pid)["state"] == S.NO_ELIGIBLE_CONTACT.value


def test_out_of_credits_is_reported_and_retried(db, policy):
    rt, rh, pid = queued(db, policy)
    rh.out_of_credits = True
    stats = sync_enrichment(rt)
    assert stats["find_started"] == 0 and "credits" in stats["find_error"]
    assert rt.db.one("SELECT reachhunt_find_requested_at FROM contacts")["reachhunt_find_requested_at"] is None
    rh.out_of_credits = False
    assert sync_enrichment(rt)["find_started"] == 1


def test_daily_find_cap(db, policy):
    rt, rh, pid = queued(db, policy)
    policy._data["contacts"]["reachhunt_max_finds_per_day"] = 0
    stats = sync_enrichment(rt)
    assert stats["find_started"] == 0 and stats["find_deferred"] == 1 and not any(c[0] == "find" for c in rh.calls)


def test_auto_find_can_be_switched_off(db, policy):
    rt, rh, pid = queued(db, policy)
    policy._data["contacts"]["reachhunt_auto_find"] = False
    assert sync_enrichment(rt)["pending"] == 1 and not any(c[0] == "find" for c in rh.calls)


# ---------------------------------------------------------------- daily safety check
@pytest.mark.critical
def test_live_sending_needs_a_control_attestation_from_the_last_day(db, policy):
    rt, rh, cid, pid = world(db, policy, live=True)
    ex = ExecutionService(rt)
    rt.transport.is_live = True
    rt.repo.set_control("controls_attestation", {"passed": True, "summary": "ok"}, "test")
    assert ex.attestation_current()[0]
    rt.db.run("UPDATE system_controls SET updated_at = now() - interval '25 hours' WHERE key='controls_attestation'")
    ok, why = ex.live_permitted()
    assert not ok and "older than 1 day" in why


def test_worker_renews_attestation_before_it_lapses(db, policy):
    rt, rh, cid, pid = world(db, policy)
    assert attestation_due(rt)                                   # never run
    rt.repo.set_control("controls_attestation", {"passed": True, "summary": "ok"}, "test")
    now = datetime.now(timezone.utc)
    assert not attestation_due(rt, now + timedelta(hours=19))
    assert attestation_due(rt, now + timedelta(hours=21))
    rt.repo.set_control("controls_attestation", {"passed": False, "summary": "1 failed"}, "test")
    assert not attestation_due(rt, now + timedelta(minutes=30)) and attestation_due(rt, now + timedelta(minutes=70))
