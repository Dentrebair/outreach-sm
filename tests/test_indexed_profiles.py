"""LinkedIn profiles and posts sourced only from the web search index (no LinkedIn API, no linkedin.com fetches)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from dentrebair.agents.contacts.indexed_profiles import (activity_from_results, has_recent_relevant_post, is_post_url, is_profile_url,
                                                         names_person, parse_result_date)
from dentrebair.integrations.search.base import SearchResult
from dentrebair.orchestrator.runner import Orchestrator
from dentrebair.orchestrator.state import S
from tests.test_pipeline import SOURCES, gateway, setup

TODAY = date(2026, 11, 30)
CHALLENGE = "Supplier stock-outs and slow purchase approvals delay customer orders"
PROFILE = "https://in.linkedin.com/in/ravi-menon-ops"
POST = "https://www.linkedin.com/posts/ravi-menon-ops_supplier-delays-activity-7261"


def post(url=POST, title="Ravi Menon on LinkedIn: Supplier stock-outs again", snippet="Purchase approvals still run on email.", age=None):
    return SearchResult(title=title, url=url, snippet=snippet, page_age=age)


def test_url_classification():
    assert is_profile_url(PROFILE) and is_profile_url("https://www.linkedin.com/in/x")
    assert not is_profile_url("https://www.linkedin.com/company/acme") and not is_profile_url("https://evil.example/linkedin.com/in/x")
    assert is_post_url(POST) and is_post_url("https://www.linkedin.com/pulse/some-article")
    assert not is_post_url(PROFILE)


@pytest.mark.parametrize("age,expected", [("2026-11-20T08:00:00Z", date(2026, 11, 20)), ("3 days ago", date(2026, 11, 27)),
                                          ("2 weeks ago", date(2026, 11, 16)), ("1 month ago", date(2026, 10, 31)), (None, None),
                                          ("recently", None)])
def test_result_dates(age, expected):
    assert parse_result_date(age, TODAY) == expected


def test_activity_windows_from_dated_posts():
    act = activity_from_results([post(age="2026-11-15")], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops")
    assert (act["d7"], act["d30"], act["d90"]) == ("UNKNOWN", "ACTIVE", "ACTIVE")
    assert act["posts"][0]["relevant"] and act["source"] == "web_search_index"
    assert has_recent_relevant_post(act, today=TODAY)


def test_no_indexed_posts_is_unknown_not_inactive():
    act = activity_from_results([], "Ravi Menon", CHALLENGE, today=TODAY)
    assert (act["d7"], act["d30"], act["d90"]) == ("UNKNOWN", "UNKNOWN", "UNKNOWN")
    undated = activity_from_results([post(age=None)], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops")
    assert undated["d90"] == "UNKNOWN" and len(undated["posts"]) == 1


def test_posts_by_other_people_or_off_topic_are_not_counted():
    other = post(url="https://www.linkedin.com/posts/someone-else_x", title="Priya Shah on LinkedIn: Acme hiring", age="2026-11-25")
    act = activity_from_results([other], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops")
    assert act["posts"] == [] and act["d7"] == "UNKNOWN"
    offtopic = post(title="Ravi Menon on LinkedIn: Happy Diwali", snippet="Wishing everyone a bright festival", age="2026-11-25")
    act = activity_from_results([offtopic], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops")
    assert act["d7"] == "ACTIVE" and not act["posts"][0]["relevant"]
    assert not has_recent_relevant_post(act, today=TODAY)


def test_namesake_posts_are_not_attributed():
    namesake = post(url="https://www.linkedin.com/posts/ravi-menon-bank_supplier-stock-activity-9", age="2026-11-25")
    assert activity_from_results([namesake], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops")["posts"] == []
    mentions_company = post(url="https://www.linkedin.com/posts/ravi-menon-bank_x-activity-9", title="Ravi Menon on LinkedIn: Acme Foods supplier stock-outs",
                            age="2026-11-25")
    act = activity_from_results([mentions_company], "Ravi Menon", CHALLENGE, today=TODAY, handle="ravi-menon-ops", company="Acme Foods")
    assert len(act["posts"]) == 1


def test_name_match_requires_every_token():
    assert names_person(post(), "Ravi Menon")
    assert not names_person(post(), "Ravi Kumar")


def test_contacts_found_via_indexed_linkedin_results(db, settings, policy):
    recent = date.today() - timedelta(days=10)
    sources = SOURCES + [
        {"url": PROFILE, "title": "Ravi Menon - Head of Supply Chain - Acme Foods | LinkedIn", "published_at": None,
         "text": "Head of Supply Chain at Acme Foods. Bengaluru."},
        {"url": POST, "title": "Ravi Menon on LinkedIn: Supplier stock-outs are hurting our delivery promises", "published_at": recent,
         "text": "Purchase approvals still run on email and supplier stock checks are manual."},
    ]

    def contacts(user):
        return {"contacts": [
            {"full_name": "Asha Rao", "role": "Head of Operations", "seniority": "FUNCTIONAL_DECISION_MAKER",
             "relevance_to_challenge": "leads purchasing", "source_urls": ["https://acmefoods.in/team"], "role_excerpt": "Asha Rao, Head of Operations"},
            {"full_name": "Ravi Menon", "role": "Head of Supply Chain", "seniority": "FUNCTIONAL_DECISION_MAKER",
             "relevance_to_challenge": "owns supplier relationships", "source_urls": [PROFILE], "linkedin_url": PROFILE,
             "role_excerpt": "Ravi Menon - Head of Supply Chain - Acme Foods"}]}   # the post is found by the per-person post search

    rt, cid, pid = setup(db, settings, policy, gateway(contact_identifier=contacts), sources=sources)
    fetched = []
    orig = rt.fetcher.fetch
    rt.fetcher.fetch = lambda url: (fetched.append(url), orig(url))[1]
    assert Orchestrator(rt).process_prospect(pid) == S.AWAITING_APPROVAL
    assert not any("linkedin.com" in u for u in fetched)          # LinkedIn is only read from search results

    ravi = rt.db.one("SELECT * FROM contacts WHERE full_name='Ravi Menon'")
    asha = rt.db.one("SELECT * FROM contacts WHERE full_name='Asha Rao'")
    assert ravi["linkedin_url"] == PROFILE and ravi["employment_status"] == "UNVERIFIED"   # index snippets may be stale
    assert (ravi["activity"]["d30"], ravi["activity"]["d90"]) == ("ACTIVE", "ACTIVE") and ravi["activity"]["posts"][0]["relevant"]
    assert asha["activity"]["d30"] == "UNKNOWN" and asha["employment_status"] == "VERIFIED"
    # same seniority: the contact recently posting about the problem is preferred
    assert rt.db.one("SELECT recipient FROM messages")["recipient"] == "ravi.menon@acmefoods.in"
