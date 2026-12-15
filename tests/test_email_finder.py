"""Email finding: pattern guessing verified with Reacher, before ReachHunt; ReachHunt's email find started by API."""
from __future__ import annotations

import json
from pathlib import Path


from dentrebair.integrations.email_finder.reacher import ReacherCheck, ReacherFinder, candidate_addresses, name_parts
from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentRequest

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






# ---------------------------------------------------------------- live switch (D-083)
