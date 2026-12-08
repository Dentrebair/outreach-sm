"""Evidence records (PRD §7, D-040, D-043). One row per stored source excerpt, independent of any claim.

Only material actually retrieved is stored: a Maps record or review returned by Apify, an employer-matched job, a
homepage that was fetched, reviews returned by DataForSEO, a grounded search result. A URL that could not be
fetched is never stored (AT-11). Reviews keep date, rating and text only (AT-72).
"""
from __future__ import annotations

import datetime as dt
import hashlib
from typing import Literal

import psycopg
from pydantic import Field

from dentrebair.engine.base import StrictModel
from dentrebair.engine.identity import names_match
from dentrebair.engine.providers.base import JobPosting, Place, Review

SourceType = Literal["maps_listing", "maps_review", "owner_update", "job_posting", "homepage", "google_review",
                     "trustpilot_review", "search_result"]


class EvidenceIn(StrictModel):
    source_type: SourceType
    url: str = Field(pattern=r"^https?://")
    publisher: str | None = None
    title: str | None = None
    published_at: dt.date | None = None
    retrieval_status: Literal["fetched", "snippet", "api"]
    excerpt: str = Field(min_length=1)
    is_mock: bool


def content_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def store(conn: psycopg.Connection, company_id: str, task_id: str | None, items: list[EvidenceIn]) -> int:
    """Insert evidence; an identical excerpt at the same URL is stored once. Returns the number of new rows."""
    added = 0
    for e in items:
        row = conn.execute(
            "INSERT INTO engine_evidence(company_id, task_id, source_type, url, publisher, title, published_at, retrieval_status, "
            "excerpt, content_hash, is_mock) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (company_id, url, content_hash) DO NOTHING RETURNING id",
            (company_id, task_id, e.source_type, e.url, e.publisher, e.title, e.published_at, e.retrieval_status, e.excerpt,
             content_hash(e.excerpt), e.is_mock)).fetchone()
        added += 1 if row else 0
    return added


def load(conn: psycopg.Connection, company_id: str) -> list[dict]:
    return conn.execute("SELECT * FROM engine_evidence WHERE company_id=%s ORDER BY retrieved_at, source_type, published_at DESC NULLS LAST, id",
                        (company_id,)).fetchall()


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
