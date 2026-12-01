"""LinkedIn profiles and posts as indexed by the web search provider.

No LinkedIn API is used and linkedin.com is never fetched (it is on the no-fetch list). We
only read what the search engine returns: result URL, title, snippet and date. Activity is
derived deterministically from dated, indexed posts that name the person:
  * a dated post inside the window -> ACTIVE for that window
  * no dated post found            -> UNKNOWN (absence from the index is not evidence of inactivity)
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from dentrebair.integrations.search.base import SearchResult
from dentrebair.policies.evidence import normalise

PROFILE_RE = re.compile(r"https?://([a-z]{2,3}\.)?(www\.)?linkedin\.com/in/[^/?#\s]+", re.IGNORECASE)
POST_RE = re.compile(r"https?://([a-z]{2,3}\.)?(www\.)?linkedin\.com/(posts|pulse|feed/update)/", re.IGNORECASE)
_REL = re.compile(r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", re.IGNORECASE)
_STOP = {"about", "their", "there", "which", "would", "could", "these", "those", "while", "where", "other", "because", "through",
         "orders", "order", "company", "customer", "customers", "process", "business", "manual"}


def is_profile_url(url: str) -> bool:
    return bool(PROFILE_RE.match(url or ""))


def is_post_url(url: str) -> bool:
    return bool(POST_RE.match(url or ""))


def profile_queries(company: str, departments: list[str]) -> list[str]:
    q = [f'site:linkedin.com/in "{company}" founder OR CEO OR "managing director"']
    q += [f'site:linkedin.com/in "{company}" {d}' for d in departments[:2] if d]
    return q


def post_query(full_name: str, company: str) -> str:
    return f'site:linkedin.com/posts "{full_name}" {company}'


def parse_result_date(page_age: str | None, today: date | None = None) -> date | None:
    """ISO dates ('2026-10-14', '2026-10-14T08:00:00Z') or relative ages ('3 days ago')."""
    if not page_age:
        return None
    today = today or date.today()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", page_age)
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            return None
    m = _REL.search(page_age)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        days = {"minute": 0, "hour": 0, "day": n, "week": 7 * n, "month": 30 * n, "year": 365 * n}[unit]
        return today - timedelta(days=days)
    return None


def names_person(result: SearchResult, full_name: str) -> bool:
    """Every name token appears in the result's title, snippet or URL slug."""
    hay = normalise(f"{result.title} {result.snippet} {result.url.replace('-', ' ')}")
    tokens = [t for t in re.findall(r"[a-z]+", normalise(full_name)) if len(t) > 1]
    return bool(tokens) and all(t in hay for t in tokens)


def challenge_terms(challenge: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{5,}", normalise(challenge)) if w not in _STOP}


def same_person(result: SearchResult, handle: str | None, company: str | None) -> bool:
    """Guard against namesakes: the post URL carries the person's LinkedIn handle, or the post names the company."""
    if handle and re.search(r"linkedin\.com/posts/" + re.escape(handle.lower()) + r"[_/-]", result.url.lower()):
        return True
    return bool(company) and normalise(company) in normalise(f"{result.title} {result.snippet}")


def activity_from_results(results: list[SearchResult], full_name: str, challenge: str, *, min_terms: int = 2,
                          today: date | None = None, handle: str | None = None, company: str | None = None) -> dict:
    today = today or date.today()
    terms = challenge_terms(challenge)
    posts = []
    for r in results:
        if not is_post_url(r.url) or not names_person(r, full_name) or not same_person(r, handle, company):
            continue
        d = parse_result_date(r.page_age, today)
        overlap = sorted(terms & set(re.findall(r"[a-z]{5,}", normalise(f"{r.title} {r.snippet}"))))
        posts.append({"url": r.url, "date": d.isoformat() if d else None, "snippet": (r.snippet or r.title)[:300],
                      "relevant": len(overlap) >= min_terms, "matched_terms": overlap})
    dated = [date.fromisoformat(p["date"]) for p in posts if p["date"]]

    def window(days: int) -> str:
        return "ACTIVE" if any(today - timedelta(days=days) <= d <= today for d in dated) else "UNKNOWN"

    return {"d7": window(7), "d30": window(30), "d90": window(90), "posts": posts, "source": "web_search_index"}


def has_recent_relevant_post(activity: dict | None, days: int = 90, today: date | None = None) -> bool:
    today = today or date.today()
    for p in (activity or {}).get("posts", []):
        if p.get("relevant") and p.get("date") and date.fromisoformat(p["date"]) >= today - timedelta(days=days):
            return True
    return False
