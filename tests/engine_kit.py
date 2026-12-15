"""Shared engine test kit: the scripted engine, a fake web, and the sheet-to-draft pipeline fixture.

Since D-088 the uploaded sheet is the research, so `outreach` runs the real path: upload one company with an
evidenced pain point -> the sheet check -> buyer -> draft, every model answer scripted. Companies, people and
pages are synthetic fixtures.
"""
from __future__ import annotations

import datetime as dt
import re
from types import SimpleNamespace

import pytest

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.engine import uploads
from dentrebair.engine.buyers import BuyerDeps
from dentrebair.engine.buyers import make_handlers as buyer_handlers
from dentrebair.engine.drafts import queue_draft
from dentrebair.engine.providers.mocks import FIXED_DAY
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.runtime import build_engine
from dentrebair.engine.tasks import run_one, start_campaign
from dentrebair.integrations.enrichment.adapter import EmailStatus, EnrichmentResult
from dentrebair.integrations.search.fetch import FetchedPage, FetchRefused

TODAY = FIXED_DAY


# ---------------------------------------------------------------- the web and the queue
class FakeFetcher:
    def __init__(self, pages: dict[str, str] | None = None):
        self.pages = pages or {}
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        if url not in self.pages:
            raise FetchRefused("ERROR", f"{url} unreachable (fixture)")
        return FetchedPage(url, url, "Home", self.pages[url], None, "FIXTURE")


def make_engine(db, *, search=None, fetcher=None):
    """An engine with a scripted model and a running campaign. Returns (runtime, campaign id, scripted model)."""
    llm = ScriptedGateway({})
    rt = build_engine(db, llm=llm, search=[search] if search else [], fetcher=fetcher or FakeFetcher(), today=lambda: TODAY)
    cid = create_campaign(db, "Engine test (FIXTURE)", rt.cfg, actor="test")
    start_campaign(db, cid, "test")
    return rt, cid, llm


def drain(db, rt, limit=50):
    outs = []
    for _ in range(limit):
        out = run_one(db, rt.gateway, rt.handlers, owner="test-worker", lease_seconds=rt.cfg.lease_seconds)
        if out is None:
            return outs
        outs.append(out)
    raise AssertionError("queue did not drain")


def work(db, rt, kinds=None):
    """Run one queued task (optionally only of these kinds) and return its row."""
    handlers = {k: h for k, h in rt.handlers.items() if kinds is None or k in kinds}
    out = run_one(db, rt.gateway, handlers, owner="test-worker", lease_seconds=600)
    return db.one("SELECT * FROM engine_research_tasks WHERE id=%s", (out[0],)) if out else None


def check_values(db, constraint: str) -> set[str]:
    """Values allowed by a CHECK constraint as migrated (later migrations may redefine it)."""
    d = db.one("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname=%s", (constraint,))["d"]
    return set(re.findall(r"'([a-z_]+)'", d))


def e_label(user, needle):
    """The E label of the wrapped source whose text contains `needle`."""
    for block in user.split("</untrusted_source>"):
        m = re.search(r"\n(E\d+) \| ", block)
        if m and needle in block:
            return m.group(1)
    raise AssertionError(f"no source containing {needle!r}")


# ---------------------------------------------------------------- the company
NAME = "Synthetic Freight 1 LLC"
SITE = "https://synthetic-freight-1.example"
DOMAIN = "synthetic-freight-1.example"
QUOTE = "our team prepares each quote manually"
HOMEPAGE = (f"Synthetic Freight is a freight forwarder in Dubai. Request a quote online: {QUOTE}, so replies can take "
            "a few days. (FIXTURE)")
TEAM_URL = f"{SITE}/team"
TEAM = ("Our team (FIXTURE). Omar Khalil, Founder and CEO, started Synthetic Freight. Sara Haddad, Operations Manager, "
        f"runs quoting and customer service; write to sara.haddad@{DOMAIN} for quotes. Ali Noor, Accountant, handles invoices.")
SARA_QUOTE = "Sara Haddad, Operations Manager, runs quoting and customer service"
OMAR_QUOTE = "Omar Khalil, Founder and CEO, started Synthetic Freight"
BODY_L1 = ("Hello, your site says your team prepares each quote manually. Would capturing quote requests in one form and "
           "pricing them from a rate table help you reply the same day? Glad to sketch how it could work for you.")
SUBJECT = "Quote requests at Synthetic Freight"
SHEET = ("Company,Website,Country,City,Pain point,Link,Quote\n"
         f"{NAME},{SITE},AE,Dubai,Quotes are prepared by hand,{SITE},{QUOTE}\n").encode()


# ---------------------------------------------------------------- scripted model answers
def person(name, role, needle, quote, *, email=None, fit="owner_of_outcome"):
    return dict(name=name, role=role, needle=needle, quote=quote, email=email, fit=fit)


SARA = person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE, email=f"sara.haddad@{DOMAIN}")
OMAR = person("Omar Khalil", "Founder and CEO", "Omar Khalil", OMAR_QUOTE)


def buyers(*people, echo=None, nothing=None):
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        return {"opportunity_id": echo or oid, "nothing_found": nothing,
                "people": [{"name": p["name"], "role": p["role"], "source": e_label(user, p["needle"]), "quote": p["quote"],
                            "email": p["email"], "fit": p["fit"], "relevance": "synthetic"} for p in people]}
    return fn


def drafter(*, body=BODY_L1, subject=SUBJECT, claims=("K1",), proof=False, echo=None):
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        return {"opportunity_id": echo or oid, "subject": subject, "body": body, "claims": list(claims), "proof": proof,
                "arguments": {"desire": "same-day quotes", "urgency": "none evidenced", "trust": "none"}}
    return fn


class FakeVerifier:
    """Stands in for Reacher. `verify` answers for a published address; `find` for a pattern lookup."""
    name = "fake_reacher"

    def __init__(self, verify="VALID", found=None, find_status="ACCEPT_ALL"):
        self.verify_status, self.found, self.find_status = verify, found, find_status
        self.calls: list[tuple] = []

    def _r(self, email, status):
        return EnrichmentResult(email=email, status=EmailStatus(status), provider=self.name, is_mock=True,
                                failure_reason=None if status == "VALID" else f"{status.lower()} (FIXTURE)",
                                checked_at=dt.datetime.now(dt.timezone.utc))

    def verify(self, email):
        self.calls.append(("verify", email))
        return self._r(email, self.verify_status)

    def find(self, req):
        self.calls.append(("find", req.full_name, req.company_domain))
        return self._r(self.found, "VALID") if self.found else self._r(None, self.find_status)


# ---------------------------------------------------------------- the pipeline fixture
@pytest.fixture
def outreach(db):
    """Upload -> sheet check -> buyer -> draft, every model scripted. `until`: stop after that task kind."""
    def _go(*, people=None, draft=None, pages=None, email=None, until=None, reachhunt=False, linkedin=False):
        fetcher = FakeFetcher({SITE: HOMEPAGE, **({TEAM_URL: TEAM} if pages is None else pages)})
        llm = ScriptedGateway({"engine_buyers": people or buyers(OMAR, SARA), "engine_draft": draft or drafter()})
        rt = build_engine(db, llm=llm, search=[], fetcher=fetcher, today=lambda: TODAY)
        rt.handlers.update(buyer_handlers(BuyerDeps(
            llm=llm, budget=rt.budget, cfg=rt.cfg, search=[], fetcher=fetcher, email=email, today=lambda: TODAY,
            reachhunt=reachhunt, linkedin=linkedin, on_found=lambda c, k, o: queue_draft(db, c, k, o))))
        res = uploads.import_upload(db, rt.cfg, filename="list.csv", data=SHEET, campaign_name="Outreach test (FIXTURE)",
                                    company_usd=None, actor="test", is_mock=True)
        cid, co = str(res.campaign_id), str(res.report["created"][0]["company_id"])
        tasks = {}
        while (t := work(db, rt)) is not None:
            tasks[t["kind"]] = t
            if t["kind"] == until:
                break
        oid = str(db.one("SELECT id FROM engine_opportunities WHERE company_id=%s", (co,))["id"])
        return SimpleNamespace(rt=rt, cid=cid, co=co, llm=llm, oid=oid, tasks=tasks, fetcher=fetcher)
    return _go


def done(x, *kinds):
    for k in kinds:
        assert x.tasks[k]["status"] == "completed", (k, x.tasks[k]["status"], x.tasks[k]["last_error"])


@pytest.fixture
def drafted(db, outreach):
    x = outreach(email=FakeVerifier(found=f"s.haddad@{DOMAIN}"),
                 people=buyers(person("Sara Haddad", "Operations Manager", "Sara Haddad", SARA_QUOTE)))
    done(x, "draft")
    x.did = str(draft_of(db, x.oid)["id"])
    return x


def opp_row(db, oid):
    return db.one("SELECT * FROM engine_opportunities WHERE id=%s", (oid,))


def draft_of(db, oid):
    return db.one("SELECT * FROM engine_drafts WHERE opportunity_id=%s", (oid,))


def people_of(db, oid):
    return db.all("SELECT ct.*, oc.fit, oc.is_buyer FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                  "WHERE oc.opportunity_id=%s ORDER BY ct.full_name", (oid,))


def emails_of(db, oid):
    return db.all("SELECT em.* FROM engine_contact_emails em JOIN engine_opportunity_contacts oc ON oc.contact_id=em.contact_id "
                  "WHERE oc.opportunity_id=%s AND oc.is_buyer ORDER BY em.created_at", (oid,))

