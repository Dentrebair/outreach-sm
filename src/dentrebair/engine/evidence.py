"""Evidence records (PRD §7, D-029, D-038, D-040, D-043). One row per stored source excerpt, independent of any claim.

Only material actually retrieved is stored: a Maps record or review returned by Apify, an employer-matched job, a
homepage that was fetched, reviews returned by DataForSEO, a grounded search result. A URL that could not be
fetched is never stored (AT-11). Reviews keep date, rating and text only (AT-72).

Reuse rules:
* Web pages (homepage, search results) are keyed by a normalised URL: stored once, the richest copy kept (AT-63).
* Each type has a freshness period (D-029). Stale evidence is collected again before use; the old rows are marked
  superseded, never deleted (AT-20). Owner updates are dated history and never go stale.
* A search result counts as company evidence only if it ties to the company's domain, city, address or phone (AT-61).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse

import psycopg
from pydantic import Field

from dentrebair.engine.base import StrictModel
from dentrebair.engine.identity import canonical_domain, mentions_name, names_match, phone_key
from dentrebair.engine.providers.base import JobPosting, Place, Review

SourceType = Literal["maps_listing", "maps_review", "owner_update", "job_posting", "homepage", "google_review",
                     "trustpilot_review", "search_result", "company_page", "linked_page", "operator_quote"]


class EvidenceIn(StrictModel):
    source_type: SourceType
    url: str = Field(pattern=r"^https?://")
    publisher: str | None = None
    title: str | None = None
    published_at: dt.date | None = None
    retrieval_status: Literal["fetched", "snippet", "api", "operator"]       # operator: a quote the operator pasted (D-074)
    excerpt: str = Field(min_length=1)
    is_mock: bool


# D-029 freshness in days by source type; None = dated history (kept as is, never revalidated).
FRESH_DAYS: dict[str, int | None] = {
    "maps_listing": 90, "homepage": 90, "search_result": 60, "job_posting": 14, "maps_review": 30, "google_review": 30,
    "trustpilot_review": 30, "owner_update": None, "company_page": 90,
    "linked_page": 90,                          # D-068: the page the operator linked for a challenge
    "operator_quote": None,                     # D-074: a LinkedIn quote from the sheet, kept as dated history
}
WEB_PAGES = ("homepage", "search_result", "company_page", "linked_page")
_TRACKING = re.compile(r"^(utm_.*|gclid|fbclid|msclkid|mc_cid|mc_eid|ref|ref_src|_hsenc|_hsmi|igshid|yclid|srsltid)$", re.I)


def url_key(url: str) -> str:
    """Normalised page identity: no scheme, `www.`, fragment, tracking parameters or trailing slash (AT-63)."""
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)))
    path = re.sub(r"/+$", "", p.path or "") or ""
    return host + (f":{p.port}" if p.port and p.port not in (80, 443) else "") + path + (f"?{query}" if query else "")


def fresh_until(source_type: str, retrieved: dt.date) -> dt.date | None:
    days = FRESH_DAYS.get(source_type)
    return retrieved + dt.timedelta(days=days) if days else None


def content_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def _richer(new: EvidenceIn, old: dict) -> bool:
    """A fetched page beats a snippet; between equals, the longer excerpt wins."""
    rank = {"snippet": 0, "operator": 0, "api": 1, "fetched": 2}
    if rank[new.retrieval_status] != rank[old["retrieval_status"]]:
        return rank[new.retrieval_status] > rank[old["retrieval_status"]]
    return len(new.excerpt) > len(old["excerpt"])


def store(conn: psycopg.Connection, company_id: str, task_id: str | None, items: list[EvidenceIn]) -> int:
    """Insert evidence and return the number of new rows. An identical excerpt at the same URL is stored once (seeing
    it again refreshes it); a web page already held under another form of its URL keeps the richest copy."""
    added = 0
    today = dt.date.today()
    for e in items:
        key = url_key(e.url) if e.source_type in WEB_PAGES else None
        h = content_hash(e.excerpt)
        if key:
            old = conn.execute("SELECT id, retrieval_status, excerpt, content_hash FROM engine_evidence WHERE company_id=%s "
                               "AND url_key=%s AND superseded_at IS NULL FOR UPDATE", (company_id, key)).fetchone()
            if old:
                if old["content_hash"] != h and _richer(e, old):
                    conn.execute("UPDATE engine_evidence SET url=%s, title=COALESCE(%s, title), retrieval_status=%s, excerpt=%s, "
                                 "content_hash=%s, retrieved_at=now(), fresh_until=%s, task_id=COALESCE(%s, task_id) WHERE id=%s",
                                 (e.url, e.title, e.retrieval_status, e.excerpt, h, fresh_until(e.source_type, today), task_id,
                                  old["id"]))
                else:
                    conn.execute("UPDATE engine_evidence SET retrieved_at=now(), fresh_until=%s WHERE id=%s",
                                 (fresh_until(e.source_type, today), old["id"]))
                continue
        row = conn.execute(
            "INSERT INTO engine_evidence(company_id, task_id, source_type, url, url_key, publisher, title, published_at, "
            "retrieval_status, excerpt, content_hash, fresh_until, is_mock) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (company_id, url, content_hash) DO UPDATE SET superseded_at=NULL, retrieved_at=now(), "
            "fresh_until=EXCLUDED.fresh_until RETURNING (xmax = 0) AS inserted",
            (company_id, task_id, e.source_type, e.url, key, e.publisher, e.title, e.published_at, e.retrieval_status, e.excerpt, h,
             fresh_until(e.source_type, today), e.is_mock)).fetchone()
        added += 1 if row["inserted"] else 0
    return added


CURRENT_SQL = ("SELECT * FROM engine_evidence WHERE company_id=%s AND superseded_at IS NULL "
               "ORDER BY source_type, published_at DESC NULLS LAST, retrieved_at, id")


def current(db, company_id: str) -> list[dict]:
    """Evidence in use: not superseded by a newer collection. `db` is a Database."""
    return db.all(CURRENT_SQL, (company_id,))


def stale_types(rows: list[dict], today: dt.date) -> set[str]:
    return {r["source_type"] for r in rows if r["fresh_until"] is not None and r["fresh_until"] < today}


def grounded_hit(*, url: str, text: str, company: dict) -> bool:
    """D-038 entity grounding: on the company's own domain, or naming the company together with its city, address,
    phone or domain. A same-name business elsewhere does not count (AT-61)."""
    own = company.get("canonical_domain")
    if own and canonical_domain(url) == own:
        return True
    if not mentions_name(text, company["name"]):
        return False
    low = (text or "").lower()
    if own and own in low:
        return True
    if company.get("city") and re.search(rf"\b{re.escape(company['city'].lower())}\b", low):
        return True
    pk = phone_key(company.get("phone"))
    if pk and pk in re.sub(r"\D", "", text or ""):
        return True
    street = (company.get("address") or "").split(",")[0].strip().lower()
    return len(street) >= 8 and street in low


# ---------------------------------------------------------------- converters
def maps_url(place: Place) -> str:
    return place.maps_url or f"https://www.google.com/maps/place/?q=place_id:{place.place_id}"


def _review_text(r: Review) -> str:
    return f"{r.rating} star review: {r.text}"


def from_place(place: Place) -> list[EvidenceIn]:
    """The Maps listing itself, its owner updates and its newest reviews."""
    url = maps_url(place)
    lines = [f"Business: {place.name}", f"Categories: {', '.join(place.categories) or 'none listed'}"]
    if place.description:
        lines.append(f"Owner description: {place.description}")
    if place.address:
        lines.append(f"Address: {place.address}")
    lines.append(f"Website: {place.website or 'none listed'}")
    if place.rating is not None or place.review_count is not None:
        lines.append(f"Google rating {place.rating if place.rating is not None else 'unknown'} from "
                     f"{place.review_count if place.review_count is not None else 'an unknown number of'} reviews")
    if place.stars:
        s = place.stars
        lines.append(f"Star distribution: 5★ {s.five}, 4★ {s.four}, 3★ {s.three}, 2★ {s.two}, 1★ {s.one}")
    if place.review_tags:
        lines.append(f"Topics reviewers mention: {', '.join(place.review_tags)}")
    if place.permanently_closed or place.temporarily_closed:
        lines.append("Listed as permanently closed" if place.permanently_closed else "Listed as temporarily closed")
    out = [EvidenceIn(source_type="maps_listing", url=url, publisher="Google Maps", title=place.name, retrieval_status="api",
                      excerpt="\n".join(lines), is_mock=place.is_mock)]
    out += [EvidenceIn(source_type="owner_update", url=url, publisher="Google Maps", published_at=u.published_at,
                       retrieval_status="api", excerpt=u.text.strip()[:1500], is_mock=place.is_mock)
            for u in place.owner_updates if u.text.strip()]
    out += [EvidenceIn(source_type="maps_review", url=url, publisher="Google Maps", published_at=r.published_at,
                       retrieval_status="api", excerpt=_review_text(r)[:1500], is_mock=place.is_mock)
            for r in place.newest_reviews if r.text.strip()]
    return out


def job_matches(job: JobPosting, *, company: str, city: str | None, country: str | None) -> bool:
    """AT-67: the employer name must match AND the location must fit the company's area (D-038)."""
    if not names_match(job.employer, company):
        return False
    if country and job.country and job.country.upper() != country.upper():
        return False
    if city:
        return bool(job.location) and (job.location.lower() in city.lower() or city.lower() in job.location.lower())
    return bool(country and job.country)


def from_job(job: JobPosting) -> EvidenceIn:
    head = f"Job posting: {job.title} at {job.employer}" + (f", {job.location}" if job.location else "")
    if job.expired:
        head += " (listing expired)"
    return EvidenceIn(source_type="job_posting", url=job.url, publisher="Indeed", title=job.title, published_at=job.posted_at,
                      retrieval_status="api", excerpt=f"{head}\n{job.description_excerpt}"[:2000], is_mock=job.is_mock)


def from_reviews(source: str, reviews: list[Review], *, url: str, is_mock: bool) -> list[EvidenceIn]:
    st = "google_review" if source == "google_lowest" else "trustpilot_review"
    pub = "Google" if source == "google_lowest" else "Trustpilot"
    return [EvidenceIn(source_type=st, url=url, publisher=pub, published_at=r.published_at, retrieval_status="api",
                       excerpt=_review_text(r)[:1500], is_mock=is_mock) for r in reviews if r.text.strip()]
