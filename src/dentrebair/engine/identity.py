"""Company identity: canonical domains, name normalisation, duplicate and ambiguous-match detection (D-042, AT-10).

The canonical domain is the website's host without `www.`, not the registrable domain: businesses on shared hosts
(`fasttrack.netlify.app`, seen in a real Maps record) would otherwise all collapse into one company.
"""
from __future__ import annotations

import re
import socket
import unicodedata
from urllib.parse import urlparse

import psycopg

# Legal-form and filler words ignored when comparing names.
_SUFFIXES = {
    "llc", "l.l.c", "ltd", "limited", "pvt", "private", "plc", "inc", "incorporated", "corp", "corporation", "co", "company",
    "fze", "fzco", "fz", "fzc", "dmcc", "est", "establishment", "llp", "lp", "gmbh", "pte", "sdn", "bhd", "sa", "srl", "bv",
    "the", "and", "&", "group", "services", "service", "trading",
}
_SHARED_HOSTS = ("netlify.app", "wixsite.com", "wordpress.com", "blogspot.com", "business.site", "godaddysites.com",
                 "squarespace.com", "webflow.io", "vercel.app", "github.io", "weebly.com", "carrd.co", "linktr.ee")
_NOT_COMPANY_SITES = ("facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "wa.me", "whatsapp.com",
                      "google.com", "goo.gl", "maps.app.goo.gl", "youtube.com", "tiktok.com")


def canonical_domain(url: str | None) -> str | None:
    """Host of a company website, lower case, without `www.`. None for social profiles and non-URLs."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    host = (urlparse(raw).hostname or "").lower().strip(".")
    if not host or "." not in host or " " in host:
        return None
    host = host.encode("idna").decode("ascii") if any(ord(c) > 127 for c in host) else host
    if host.startswith("www."):
        host = host[4:]
    if any(host == d or host.endswith("." + d) for d in _NOT_COMPANY_SITES):
        return None
    return host


def on_shared_host(domain: str) -> bool:
    return any(domain.endswith("." + h) for h in _SHARED_HOSTS)


def name_key(name: str) -> str:
    """Comparable form of a business name: accents removed, punctuation dropped, legal forms and filler removed."""
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    text = re.split(r"\s[|:-]\s|\s[|]", text)[0]                     # "GloboHub | Freight Forwarding Company" -> "globohub"
    tokens = [t for t in re.split(r"[^a-z0-9&.]+", text) if t]
    kept = [t.strip(".") for t in tokens if t.strip(".") not in _SUFFIXES]
    return " ".join(t for t in kept if t)


def names_match(a: str, b: str) -> bool:
    """Same business name after normalisation, or one contained in the other as whole words (at least 4 letters)."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    return len(short.replace(" ", "")) >= 4 and f" {short} " in f" {long_} "


def mentions_name(text: str, name: str) -> bool:
    """The text names the business (all words of its normalised name, in order, as whole words)."""
    key = name_key(name)
    if len(key.replace(" ", "")) < 4:
        return False
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    tokens = [t.strip(".") for t in re.split(r"[^a-z0-9&.]+", norm) if t.strip(".")]
    return f" {key} " in f" {' '.join(tokens)} "


def search_name(name: str) -> str:
    """The name as a job board would know it: Maps titles like "GloboHub | Freight Forwarding" lose the tagline."""
    return re.split(r"\s[|]\s|\s[-:]\s", name)[0].strip() or name


def phone_key(phone: str | None) -> str | None:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-9:] if len(digits) >= 7 else None


def domain_resolves(domain: str) -> bool:
    """A CSV row's domain must resolve before the company is created (identity record, AT-11)."""
    try:
        socket.getaddrinfo(domain, 443)
        return True
    except (socket.gaierror, UnicodeError):
        return False


def find_existing(conn: psycopg.Connection, *, place_id: str | None, domain: str | None) -> dict | None:
    """Exact duplicate: same Maps place ID or same canonical domain."""
    return conn.execute("SELECT id, name FROM engine_companies WHERE (place_id IS NOT NULL AND place_id=%s) "
                        "OR (canonical_domain IS NOT NULL AND canonical_domain=%s) LIMIT 1", (place_id, domain)).fetchone()


def find_ambiguous(conn: psycopg.Connection, *, name: str, city: str | None, country: str | None, phone: str | None) -> dict | None:
    """A different record that may be the same business: same phone, or a matching name in the same city."""
    pk = phone_key(phone)
    rows = conn.execute("SELECT id, name, city, country, phone FROM engine_companies WHERE country IS NOT DISTINCT FROM %s",
                        (country,)).fetchall()
    for r in rows:
        if pk and phone_key(r["phone"]) == pk:
            return {**r, "why": "same phone number"}
        if names_match(name, r["name"]) and (city or "").lower() == (r["city"] or "").lower():
            return {**r, "why": "similar name in the same city"}
    return None
