"""Secure web retrieval.

* http/https on default ports only; every redirect hop is re-validated (max 3).
* Hosts resolving to private, loopback, link-local, multicast or reserved addresses are refused (SSRF).
* Configured platform domains (e.g. linkedin.com) are never fetched.
* robots.txt is honoured for the configured user agent.
* Response size is capped; only text/html/xhtml/plain content is accepted.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import threading
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from dentrebair.integrations.search.fixture import FixtureCorpus


class FetchRefused(Exception):
    def __init__(self, status: str, detail: str):
        self.status = status
        super().__init__(detail)


@dataclass
class FetchedPage:
    url: str
    final_url: str
    title: str
    text: str
    published_at: date | None
    status: str                      # OK | FIXTURE
    meta: dict = field(default_factory=dict)


def registrable_domain(url_or_host: str) -> str:
    host = urlparse(url_or_host).hostname if "://" in url_or_host else url_or_host
    host = (host or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def domain_blocked(url: str, blocked: list[str]) -> bool:
    host = registrable_domain(url)
    return any(host == b or host.endswith("." + b) for b in blocked)


def _check_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchRefused("ERROR", f"cannot resolve {host}: {exc}")
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])      # a scoped IPv6 address carries "%en0"
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:      # ::ffff:127.0.0.1 is 127.0.0.1
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:     # private, loopback, link-local, carrier NAT, reserved, unspecified
            raise FetchRefused("BLOCKED_NETWORK", f"{host} resolves to non-public address {ip}")


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "head"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "header", "footer", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self.meta: dict[str, str] = {}
        self.jsonld: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_jsonld = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content"):
                self.meta[key] = a["content"]
        if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
            self._in_jsonld = True
        if tag in self.SKIP:
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "script":
            self._in_jsonld = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_jsonld:
            self.jsonld.append(data)
            return
        if self._in_title:
            self.title += data
            return
        if not self._skip:
            self.parts.append(data)


_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    m = _DATE_RE.search(value)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def html_to_text(html: str) -> tuple[str, str, date | None, dict]:
    p = _TextExtractor()
    p.feed(html)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.parts))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    published = None
    for key in ("article:published_time", "datepublished", "date", "og:updated_time", "article:modified_time"):
        published = _parse_date(p.meta.get(key))
        if published:
            break
    if not published:
        for blob in p.jsonld:
            try:
                data = json.loads(blob)
            except ValueError:
                continue
            items = data if isinstance(data, list) else [data]
            for it in items:
                if isinstance(it, dict):
                    published = _parse_date(it.get("datePublished") or it.get("dateModified"))
                    if published:
                        break
            if published:
                break
    return p.title.strip(), text, published, p.meta


class SecureFetcher:
    ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "text/plain")

    def __init__(self, *, user_agent: str, blocked_domains: list[str], max_bytes: int = 2_000_000,
                 timeout_s: float = 20.0, respect_robots: bool = True, transport: httpx.BaseTransport | None = None,
                 check_network: bool = True):
        self.user_agent = user_agent
        self.blocked = [b.lower() for b in blocked_domains]
        self.max_bytes = max_bytes
        self.respect_robots = respect_robots
        self.check_network = check_network
        self._http = httpx.Client(timeout=timeout_s, follow_redirects=False, transport=transport,
                                  headers={"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml,text/plain"})
        self._robots: dict[str, RobotFileParser | None] = {}
        self._lock = threading.Lock()

    def _validate(self, url: str) -> None:
        u = urlparse(url)
        if u.scheme not in ("http", "https"):
            raise FetchRefused("BLOCKED_SCHEME", f"scheme {u.scheme} not allowed")
        if not u.hostname:
            raise FetchRefused("ERROR", "no host")
        if u.port not in (None, 80, 443):
            raise FetchRefused("BLOCKED_NETWORK", f"port {u.port} not allowed")
        if u.username or u.password:
            raise FetchRefused("BLOCKED_SCHEME", "credentials in URL not allowed")
        if domain_blocked(url, self.blocked):
            raise FetchRefused("BLOCKED_DOMAIN", f"{u.hostname} is on the no-fetch list")
        if self.check_network:
            _check_host(u.hostname)

    def _robots_allows(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        u = urlparse(url)
        origin = f"{u.scheme}://{u.netloc}"
        with self._lock:
            if origin not in self._robots:
                rp: RobotFileParser | None = RobotFileParser()
                try:
                    r = self._http.get(origin + "/robots.txt")
                    if r.status_code >= 500:
                        rp = None                      # server error: treat as disallow
                    elif r.status_code >= 400:
                        rp.parse([])                   # no robots.txt: allowed
                    else:
                        rp.parse(r.text[:200_000].splitlines())
                except httpx.HTTPError:
                    rp = None
                self._robots[origin] = rp
            rp = self._robots[origin]
        return rp is not None and rp.can_fetch(self.user_agent, url)

    def fetch(self, url: str) -> FetchedPage:
        current = url
        for _ in range(4):
            self._validate(current)
            if not self._robots_allows(current):
                raise FetchRefused("BLOCKED_ROBOTS", f"robots.txt disallows {current}")
            with self._http.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise FetchRefused("ERROR", "redirect without location")
                    current = urljoin(current, loc)
                    continue
                if resp.status_code != 200:
                    raise FetchRefused("ERROR", f"HTTP {resp.status_code}")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype and ctype not in self.ALLOWED_TYPES:
                    raise FetchRefused("UNSUPPORTED_TYPE", f"content-type {ctype}")
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > self.max_bytes:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
            if ctype == "text/plain":
                return FetchedPage(url, current, "", raw, None, "OK")
            title, text, published, meta = html_to_text(raw)
            return FetchedPage(url, current, title, text, published, "OK", meta)
        raise FetchRefused("ERROR", "too many redirects")


class FixtureFetcher:
    """Serves fixture sources only. Unknown URLs are refused, never fetched live."""

    def __init__(self, corpus: FixtureCorpus, blocked_domains: list[str] | None = None):
        self.corpus = corpus
        self.blocked = blocked_domains or []

    def fetch(self, url: str) -> FetchedPage:
        if domain_blocked(url, self.blocked):
            raise FetchRefused("BLOCKED_DOMAIN", f"{url} is on the no-fetch list")
        s = self.corpus.get(url)
        if s is None:
            raise FetchRefused("ERROR", f"{url} not in fixture corpus")
        pub = s.get("published_at")
        if isinstance(pub, str):
            pub = _parse_date(pub)
        return FetchedPage(url, url, s.get("title", ""), s.get("text", ""), pub, "FIXTURE",
                           {"source_type": s.get("source_type")})
