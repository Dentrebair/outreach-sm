"""D-062: ReachHunt, the third way to find a buyer's email, used only after the first two failed.

The order for the chosen buyer (buyers.py):
  1. an address written on the company's own pages, checked by Reacher;
  2. Reacher's check of the common address patterns with the company's mail server;
  3. ReachHunt, only when 1 and 2 got a real answer and none was a confirmed address. "Could not connect to the mail
     server" is not an answer: it means this machine cannot reach port 25, so ReachHunt is not paid for that. Run
     `dentrebair engine emails --retry` once Reacher can reach mail servers (for example after deploying).

ReachHunt is asynchronous, so a lookup is a row (`engine_email_lookups`) moved on by `run_lookups`:
  queued   -> free people search (by name and company words, then by name alone): one LinkedIn member whose company
              website is the company's domain and whose first name matches; none or several is `not_found`. The match is added to the enrichment
              lead list (1,000 credits for a new lead) -> adding
  adding   -> the lead appears with its full name; a name that is not the buyer's is `not_found`. An email LinkedIn
              already shows is used (free); otherwise ReachHunt's email search starts (20,000 credits if found) -> finding
  finding  -> the lead's email, once the search ends -> found or not_found
D-063: for a buyer on the LinkedIn route the lookup waits ("held") until LinkedIn got no answer in time, and never runs
after they replied there.
Only an address ReachHunt (or Reacher) rates valid and that is on the company's domain becomes the recipient (AT-41,
AT-42); anything else is stored with its status and not used. The draft then gets a new version with that recipient,
unless it was sent, rejected, or already has a recipient (the operator's choice stays).

D-120: FullEnrich, the fourth way, for a person ReachHunt could not find (not on LinkedIn, or its email search came
back empty). It needs only the name and the company. Its lookup is a second row (provider `fullenrich`) moved on by
`run_fullenrich`: queued -> finding (the enrichment started) -> found / not_found / failed. FullEnrich is checked no
more often than `poll_minutes`, as its docs ask. Only a rating in `use_statuses` (Deliverable, High probability) makes
the address the recipient; the rest is stored and shown, not used.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from dentrebair.engine.config import EngineConfig
from dentrebair.engine.identity import canonical_domain, search_name
from dentrebair.engine.states import audit
from dentrebair.execution.suppression import is_suppressed
from dentrebair.integrations.email_finder.reacher import NO_CONNECT, name_parts
from dentrebair.integrations.reachhunt.client import linkedin_handle, map_email_status
from dentrebair.persistence.db import Database
from dentrebair.engine.countries import country_code

ACTOR = "engine:email_lookup"
OPEN = ("queued", "adding", "finding")
ASKED = "Find email pressed"            # the start of the reason of a lookup the operator asked for (never held)


# ---------------------------------------------------------------- when ReachHunt may be used
def escalation(published: str | None, verifier: Any, domain: str | None, result: Any) -> tuple[bool, str]:
    """Whether steps 1 and 2 failed (ReachHunt may run), and why. `result` is Reacher's answer for the published address
    or the pattern search, or None when Reacher did not run. D-080: a checker that is missing or cannot reach mail
    servers (port 25 blocked) no longer stops the lookup; ReachHunt runs at once."""
    if not domain:                                         # D-094: no website, so ReachHunt is the only way to look
        return True, "the company has no website, so address patterns cannot be checked; ReachHunt looks instead"
    if verifier is None:                                   # D-080: no checker here, so ReachHunt looks at once
        return True, "Reacher is not configured, so the address patterns could not be checked"
    if result is not None and result.failure_reason == NO_CONNECT:
        return True, "Reacher could not reach the mail server from this machine (outbound port 25 is probably blocked)"
    if result is None:
        return False, "no answer from Reacher to act on (suppressed, or not checked); ReachHunt not used"
    if result.email and result.status.value == "VALID":
        return False, "confirmed by the mail server"
    what = f"published address {published}" if published else "the common address patterns"
    return True, f"{what}: {result.status.value} ({result.failure_reason or 'no detail'})"


def queue(c, contact_id: str, opportunity_id: str, reason: str, provider: str = "reachhunt") -> bool:
    row = c.execute("INSERT INTO engine_email_lookups(contact_id, opportunity_id, reason, provider) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (contact_id, provider) DO NOTHING RETURNING id",
                    (contact_id, opportunity_id, reason, provider)).fetchone()
    return row is not None


def hand_over(db: Database) -> int:
    """D-120: with ReachHunt not set up on this server, queued ReachHunt lookups go to FullEnrich instead of waiting
    for ever. Returns how many were handed over."""
    rows = db.all("SELECT contact_id, opportunity_id, reason FROM engine_email_lookups WHERE provider='reachhunt' "
                  "AND status='queued'")
    for r in rows:
        queue_fullenrich(db, str(r["contact_id"]), str(r["opportunity_id"]), r["reason"] or "ReachHunt is not set up")
        db.run("UPDATE engine_email_lookups SET status='failed', detail='ReachHunt is not set up on this server; "
               "FullEnrich looks instead', finished_at=now(), updated_at=now() WHERE contact_id=%s AND provider='reachhunt' "
               "AND status='queued'", (r["contact_id"],))
    return len(rows)


def queue_fullenrich(db: Database, contact_id: str, opportunity_id: str, reason: str) -> None:
    """D-120: FullEnrich's turn for this person; a FullEnrich search that ended before starts again (free within
    3 months, per FullEnrich's docs)."""
    with db.tx() as c:
        if not queue(c, contact_id, opportunity_id, reason[:500], provider="fullenrich"):
            c.execute("UPDATE engine_email_lookups SET status='queued', reason=%s, detail=NULL, job_id=NULL, email=NULL, "
                      "email_status=NULL, started_at=NULL, find_started_at=NULL, finished_at=NULL, opportunity_id=%s, "
                      "updated_at=now() WHERE contact_id=%s AND provider='fullenrich' AND status IN ('found','not_found','failed')",
                      (reason[:500], opportunity_id, contact_id))


# ---------------------------------------------------------------- matching
def _key(text: str) -> list[str]:
    from dentrebair.engine.buyers import person_key
    return person_key(text).split()


def first_name_matches(shown: str | None, full_name: str) -> bool:
    """The search shows only a first name, sometimes with a title ("CA Ravi"). Some profiles put only a title in the
    first-name field ("CA"; seen live 2026-12-11): that says nothing against the buyer, so it passes here and the full
    name is checked once the person is added, before anything is used."""
    first, _ = name_parts(full_name)
    if bool(first) and (shown or "").strip() and not name_parts(shown or "")[0]:
        return True
    return bool(first) and first.lower() in _key(shown or "")


def full_name_matches(shown: str | None, full_name: str) -> bool:
    """Every word of the buyer's name (titles aside) is in the lead's name."""
    first, last = name_parts(full_name)
    words = _key(shown or "")
    return bool(first) and first.lower() in words and (not last or all(w in words for w in _key(last)))


def _domain_of(url: str | None) -> str | None:
    if not url:
        return None
    return canonical_domain(url if "://" in url else f"https://{url}")


_LEGAL = re.compile(r"\b(l\.?l\.?c|fz[ce]o?|fz llc|dmcc|ltd|limited|inc|corp|co|company|est|establishment|pvt|private|plc|"
                    r"gmbh|s\.?a|llp|group|holding|holdings)\b\.?")


def same_company_name(a: str | None, b: str | None) -> bool:
    """D-094: for a company without a website, the LinkedIn company name must be the same name: case, punctuation,
    "&"/"and" and legal suffixes (LLC, FZE, Ltd...) aside. "Alcargo gati" is not "alcargo Service & Clearance"."""
    def norm(v: str | None) -> str:
        v = (v or "").lower().replace("&", " and ")
        v = _LEGAL.sub(" ", v)
        return re.sub(r"[^a-z0-9]+", "", v)
    return bool(norm(a)) and norm(a) == norm(b)


def _same_place(member: dict, domain: str | None, company_name: str, country: str | None) -> bool:
    if domain:
        return _domain_of(member.get("website")) == domain
    if not same_company_name(member.get("company"), search_name(company_name)) and \
            not same_company_name(member.get("company"), company_name):
        return False
    return not country or country_code(member.get("country")) == country.upper()


def match_member(client: Any, full_name: str, company_name: str, domain: str | None,
                 country: str | None = None) -> tuple[list[dict], list[str]]:
    """Free people search for the buyer: by name and the company's name, then its first word alone ("KGRN" finds
    what "KGRN Chartered Accountants" does not; seen live 2026-12-11), then by name alone. Returns the LinkedIn members
    whose company website is the company's domain and whose first name matches, and the company words of the search
    that found them (D-062; reused by the LinkedIn check, D-063). Exactly one match is the only usable answer.
    D-094: a company without a website matches on the same company name and, when known, the same country."""
    matches: list[dict] = []
    words: list[str] = []
    name = search_name(company_name)
    first_word = name.split()[0] if name.split() else ""
    passes = [[name]] + ([[first_word]] if len(first_word) >= 3 and first_word != name else []) + [[]]
    for words in passes:
        people = client.search_people(full_name, words, limit=10)
        matches = [p for p in people if _same_place(p, domain, company_name, country)
                   and first_name_matches(p.get("firstName"), full_name)]
        if matches:
            break
    return matches, words


NOT_ON_LINKEDIN = "not found on LinkedIn: "      # D-095: the start of every "nobody matched" reason, shown as a warning


def no_single_match(matches: list[dict], domain: str | None, company_name: str = "", country: str | None = None) -> str:
    """Why nobody was taken from LinkedIn, in words the operator can act on (D-095)."""
    if matches:
        return f"{NOT_ON_LINKEDIN}{len(matches)} people on LinkedIn match, so the app did not guess which one"
    if domain:
        return f"{NOT_ON_LINKEDIN}nobody with this first name lists {domain} as their company website"
    where = f" in {country}" if country else ""
    return (f"{NOT_ON_LINKEDIN}the company has no website, so LinkedIn was searched by its name, and nobody with this "
            f"first name lists \"{search_name(company_name)}\"{where} as their company")


def find_added_lead(client: Any, list_id: str, member_id: str, full_name: str) -> dict | None:
    """The lead ReachHunt made from an added member, once it appears in the list (searched by surname)."""
    _, last = name_parts(full_name)
    return next((ld for ld in client.leads(list_id, search=last or full_name) if ld.get("platformId") == member_id), None)


# ---------------------------------------------------------------- the lookup steps
def run_lookups(db: Database, cfg: EngineConfig, rh: Any, *, verifier: Any = None, now: dt.datetime | None = None,
                actor: str = ACTOR, contact_id: str | None = None, asked: bool = False,
                fallback: bool = False) -> dict[str, Any]:
    """Move every open lookup on by one step. `rh` is ReachHuntEnrichment (client, lists, account_id). `contact_id`: that
    person's lookup only; `asked`: the operator pressed Find email, which runs even after a LinkedIn reply (D-067).
    D-080: lookups start at once, for every contact, and the worker moves them on every run (2 minutes).
    D-120: `fallback` (FullEnrich is set up): a lookup that ends without an email queues FullEnrich's search."""
    conf = cfg.buyers.reachhunt
    now = now or dt.datetime.now(dt.timezone.utc)
    stats: dict[str, Any] = {"searched": 0, "added": 0, "finding": 0, "found": 0, "not_found": 0, "failed": 0, "waiting": 0,
                             "credits": 0, "attached": 0}
    if not conf.enabled:
        return {**stats, "skipped": "engine.buyers.reachhunt.enabled is false"}
    rows = db.all("SELECT l.*, ct.full_name, ct.company_id, co.name AS company_name, co.canonical_domain, co.country "
                  "FROM engine_email_lookups l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "JOIN engine_companies co ON co.id=ct.company_id WHERE l.provider='reachhunt' AND l.status = ANY(%s) "
                  "AND (%s::uuid IS NULL OR l.contact_id=%s::uuid) ORDER BY l.created_at", (list(OPEN), contact_id, contact_id))
    from dentrebair.engine.linkedin_send import replied_on_linkedin
    for row in rows:
        try:
            if not asked and (replied_on_linkedin(db, str(row["contact_id"])) or      # D-080: they answered on LinkedIn
                              (row["status"] == "queued" and _not_yet(db, row))):     # D-104: nothing paid for yet
                stats["held"] = stats.get("held", 0) + 1
                continue
            if row["status"] == "queued":
                _search(db, cfg, rh, row, now, stats, actor)
            elif row["status"] == "adding":
                _adding(db, cfg, rh, row, now, stats, verifier, actor)
            else:
                _finding(db, cfg, rh, row, now, stats, verifier, actor)
            if fallback:
                end = db.one("SELECT status, detail, reason FROM engine_email_lookups WHERE id=%s", (row["id"],))
                if end["status"] in ("not_found", "failed"):
                    lead = ASKED + ": " if (end["reason"] or "").startswith(ASKED) else ""
                    queue_fullenrich(db, str(row["contact_id"]), str(row["opportunity_id"]),
                                     f"{lead}ReachHunt found no email ({end['detail'] or end['status']})")
                    stats["to_fullenrich"] = stats.get("to_fullenrich", 0) + 1
        except Exception as exc:                     # one person's failure never stops the others
            if "credit" in str(exc).lower():
                stats["stopped"] = f"ReachHunt refused for lack of credits: {str(exc)[:200]}"
                break
            stats["error"] = str(exc)[:300]
    return stats


def _not_yet(db: Database, row: dict) -> bool:
    """D-104: a lookup not started waits when the person is not the one contacted, or when LinkedIn still has its turn
    with them (the check is open, or the request or first message is still within its 24 hours). Finding the address is
    free once they are connected, paid before. Find email (`asked`) is never held."""
    from dentrebair.engine.linkedin import OPEN
    from dentrebair.engine.linkedin_send import BEFORE_EMAIL
    if (row.get("reason") or "").startswith(ASKED):                       # the operator asked for it
        return False
    r = db.one("SELECT oc.is_buyer, lo.state, lo.route FROM engine_opportunity_contacts oc "
               "LEFT JOIN engine_linkedin_outreach lo ON lo.contact_id=oc.contact_id AND lo.opportunity_id=oc.opportunity_id "
               "WHERE oc.opportunity_id=%s AND oc.contact_id=%s", (row["opportunity_id"], row["contact_id"]))
    if r is None or not r["is_buyer"]:
        return True
    return r["state"] is not None and (r["state"] in OPEN or (r["route"] == "linkedin" and r["state"] in BEFORE_EMAIL))


def _set(db: Database, lid: str, **cols: Any) -> None:
    sets = ", ".join(f"{k}=%s" for k in cols)
    db.run(f"UPDATE engine_email_lookups SET {sets}, updated_at=now() WHERE id=%s", (*cols.values(), lid))


def _end(db: Database, row: dict, status: str, detail: str, stats: dict, actor: str, **cols: Any) -> None:
    _set(db, str(row["id"]), status=status, detail=detail, finished_at=dt.datetime.now(dt.timezone.utc), **cols)
    with db.tx() as c:
        audit(c, actor, f"engine:email_lookup_{status}", "engine_contact", str(row["contact_id"]),
              {"provider": row.get("provider") or "reachhunt", "detail": detail, "credits": cols.get("credits", row["credits"])})
    stats[status] += 1


def _search(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, actor: str) -> None:
    lid = str(row["id"])
    _set(db, lid, started_at=now)
    stats["searched"] += 1
    domain = row["canonical_domain"]
    matches, _ = match_member(rh.client, row["full_name"], row["company_name"], domain, row.get("country"))
    if len(matches) != 1:
        _end(db, row, "not_found", no_single_match(matches, domain, row["company_name"], row.get("country")), stats, actor)
        return
    m = matches[0]
    rh.client.import_people([m["id"]], rh.lists.get("enrich"), rh.account_id())
    credits = 0 if m.get("alreadyExists") else cfg.buyers.reachhunt.credits_per_lead
    _set(db, lid, status="adding", member_id=m["id"], credits=row["credits"] + credits,
         detail=f"matched {m.get('firstName')} ({m.get('jobTitle') or 'no title'}) at {domain or m.get('company')}; being added")
    stats["added"] += 1
    stats["credits"] += credits


def _adding(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, verifier: Any, actor: str) -> None:
    lead = find_added_lead(rh.client, rh.lists.get("enrich"), row["member_id"], row["full_name"])
    if lead is None:
        if row["started_at"] and now - row["started_at"] > dt.timedelta(hours=cfg.buyers.reachhunt.import_wait_hours):
            _end(db, row, "failed", "ReachHunt never added the person to the lead list", stats, actor)
        else:
            stats["waiting"] += 1
        return
    lid = str(row["id"])
    profile = lead.get("profileUrl") if linkedin_handle(lead.get("profileUrl")) else None
    _set(db, lid, lead_id=str(lead["id"]), profile_url=profile)
    if not full_name_matches(lead.get("name"), row["full_name"]):
        _end(db, row, "not_found", f"the LinkedIn profile is {lead.get('name')!r}, not {row['full_name']}", stats, actor)
        return
    db.run("UPDATE engine_contacts SET profile_url=COALESCE(profile_url, %s), updated_at=now() WHERE id=%s",
           (profile, row["contact_id"]))
    if lead.get("foundEmail") or lead.get("linkedinEmail"):
        _found(db, cfg, row, lead, stats, verifier, actor)
        return
    rh.client.find_email_async(str(lead["id"]))
    _set(db, lid, status="finding", find_started_at=now, detail="ReachHunt is searching for the email")
    stats["finding"] += 1


def _finding(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, verifier: Any, actor: str) -> None:
    data = rh.client.lead(row["lead_id"])
    lead = data.get("lead", data) if isinstance(data, dict) else {}
    if lead.get("foundEmail") or lead.get("linkedinEmail"):
        _found(db, cfg, row, lead, stats, verifier, actor)
    elif not lead.get("enrichingEmail") and lead.get("emailCheckedAt"):
        _end(db, row, "not_found", "ReachHunt's email search found nothing (no charge)", stats, actor)
    elif row["find_started_at"] and now - row["find_started_at"] > dt.timedelta(hours=cfg.buyers.reachhunt.find_wait_hours):
        _end(db, row, "failed", "ReachHunt's email search never finished", stats, actor)
    else:
        stats["waiting"] += 1


def _found(db: Database, cfg: EngineConfig, row: dict, lead: dict, stats: dict, verifier: Any, actor: str) -> None:
    by_finder = bool(lead.get("foundEmail"))
    email = (lead.get("foundEmail") or lead.get("linkedinEmail")).strip().lower()
    status = map_email_status(lead.get("emailStatus")).value if lead.get("emailStatus") else "NOT_VERIFIED"
    note = f"ReachHunt {'email finder' if by_finder else 'LinkedIn contact info'}; emailStatus={lead.get('emailStatus')!r}"
    if status == "NOT_VERIFIED" and verifier is not None:        # LinkedIn's own address carries no rating: ask the server
        r = verifier.verify(email)
        status = "UNKNOWN" if r.status.value == "ERROR" else r.status.value
        note += f"; Reacher: {r.status.value} ({r.failure_reason or 'ok'})"
    on_domain = not row["canonical_domain"] or email.split("@")[-1] == row["canonical_domain"]
    if not row["canonical_domain"]:                          # D-094: nothing to check the address's domain against
        note += "; the company has no website, so the address's domain was not checked"
    elif not on_domain:
        note += "; not on the company's domain, so not used"
    if is_suppressed(db, email=email):
        note += "; suppressed, so not used"
    credits = row["credits"] + (cfg.buyers.reachhunt.credits_per_email if by_finder else 0)
    with db.tx() as c:
        em = c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at, note) "
                       "VALUES (%s,%s,%s,'reachhunt','reachhunt',now(),%s) ON CONFLICT (contact_id, email) DO UPDATE SET "
                       "status=EXCLUDED.status, provider=EXCLUDED.provider, checked_at=EXCLUDED.checked_at, note=EXCLUDED.note "
                       "WHERE engine_contact_emails.source <> 'operator' RETURNING id", (row["contact_id"], email, status, note)).fetchone()
    stats["credits"] += credits - row["credits"]
    _end(db, row, "found", note, stats, actor, email=email, email_status=status, credits=credits)
    if em and status == "VALID" and on_domain and not is_suppressed(db, email=email):
        from dentrebair.engine.drafts import use_found_email
        if use_found_email(db, cfg, str(row["opportunity_id"]), str(row["contact_id"]), str(em["id"]), email, actor=actor):
            stats["attached"] += 1


# ---------------------------------------------------------------- D-120: FullEnrich, after ReachHunt
def run_fullenrich(db: Database, cfg: EngineConfig, fe: Any, *, now: dt.datetime | None = None, actor: str = ACTOR,
                   contact_id: str | None = None, asked: bool = False, contact_ids: list[str] | None = None) -> dict[str, Any]:
    """Move every open FullEnrich lookup on by one step: start the search, or check it (at most every `poll_minutes`).
    `fe` is a FullEnrichClient. One person's failure never stops the others; a refused key or no credits stops all."""
    from dentrebair.integrations.fullenrich.client import FullEnrichError
    conf = cfg.buyers.fullenrich
    now = now or dt.datetime.now(dt.timezone.utc)
    stats: dict[str, Any] = {"started": 0, "found": 0, "not_found": 0, "failed": 0, "waiting": 0, "credits": 0, "attached": 0}
    if not conf.enabled:
        return {**stats, "skipped": "engine.buyers.fullenrich.enabled is false"}
    ids = [contact_id] if contact_id else contact_ids
    rows = db.all("SELECT l.*, ct.full_name, ct.profile_url AS contact_profile, ct.company_id, co.name AS company_name, "
                  "co.canonical_domain, co.country FROM engine_email_lookups l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "JOIN engine_companies co ON co.id=ct.company_id WHERE l.provider='fullenrich' AND l.status IN ('queued','finding') "
                  "AND (%s::uuid[] IS NULL OR l.contact_id = ANY(%s::uuid[])) ORDER BY l.created_at", (ids, ids))
    from dentrebair.engine.linkedin_send import replied_on_linkedin
    for row in rows:
        try:
            if not asked and (replied_on_linkedin(db, str(row["contact_id"])) or
                              (row["status"] == "queued" and _not_yet(db, row))):
                stats["held"] = stats.get("held", 0) + 1
                continue
            if row["status"] == "queued":
                _fe_start(db, fe, row, now, stats)
            else:
                _fe_check(db, cfg, fe, row, now, stats, actor)
        except FullEnrichError as exc:
            if exc.status in (401, 402, 403) or "credit" in str(exc).lower():
                stats["stopped"] = f"FullEnrich refused: {str(exc)[:200]}"
                break
            stats["error"] = str(exc)[:300]
        except Exception as exc:                     # noqa: BLE001  one person's failure never stops the others
            stats["error"] = str(exc)[:300]
    return stats


def _fe_start(db: Database, fe: Any, row: dict, now: dt.datetime, stats: dict) -> None:
    first, last = name_parts(row["full_name"] or "")
    words = [w for w in re.sub(r"\(.*?\)", " ", row["full_name"] or "").split() if w]
    if not first or not last or len(words) < 2:
        _end(db, row, "not_found", "FullEnrich needs a first and a last name", stats, ACTOR)
        return
    contact = {"first_name": words[0], "last_name": words[-1], "domain": row["canonical_domain"],
               "company_name": row["company_name"], "linkedin_url": row.get("contact_profile") or row.get("profile_url"),
               "custom": {"lookup_id": str(row["id"])}}
    job = fe.start(f"Dentrebair {row['company_name']}"[:100], [contact])
    _set(db, str(row["id"]), status="finding", job_id=job, started_at=now, find_started_at=now,
         detail="FullEnrich is searching for the email")
    stats["started"] += 1


def _fe_check(db: Database, cfg: EngineConfig, fe: Any, row: dict, now: dt.datetime, stats: dict, actor: str) -> None:
    from dentrebair.integrations.fullenrich.client import best_work_email
    conf = cfg.buyers.fullenrich
    if row["updated_at"] and now - row["updated_at"] < dt.timedelta(minutes=conf.poll_minutes):
        stats["waiting"] += 1                    # FullEnrich asks for no more than one check every 5 to 10 minutes
        return
    res = fe.result(row["job_id"])
    if res is None:
        if row["find_started_at"] and now - row["find_started_at"] > dt.timedelta(hours=conf.wait_hours):
            _end(db, row, "failed", "FullEnrich's search never finished", stats, actor)
        else:
            _set(db, str(row["id"]), detail="FullEnrich is searching for the email")    # the next check waits from now
            stats["waiting"] += 1
        return
    if res.get("status") == "CREDITS_INSUFFICIENT":
        _end(db, row, "failed", "FullEnrich is out of credits", stats, actor)
        stats["stopped"] = "FullEnrich is out of credits"
        return
    if res.get("status") != "FINISHED":
        _end(db, row, "failed", f"FullEnrich's search ended as {str(res.get('status')).lower()}", stats, actor)
        return
    items = res.get("data") or []
    item = next((i for i in items if (i.get("custom") or {}).get("lookup_id") == str(row["id"])), items[0] if items else {})
    email, rating = best_work_email(item)
    credits = int((res.get("cost") or {}).get("credits") or 0)
    if not email:
        _end(db, row, "not_found", "FullEnrich found no work email (no charge)", stats, actor, credits=credits)
        return
    _fe_found(db, cfg, row, email, rating, credits, stats, actor)


def _fe_found(db: Database, cfg: EngineConfig, row: dict, email: str, rating: str | None, credits: int, stats: dict,
              actor: str) -> None:
    from dentrebair.integrations.fullenrich.client import STATUS
    use = rating in cfg.buyers.fullenrich.use_statuses
    status = "VALID" if use else ("ACCEPT_ALL" if rating in ("HIGH_PROBABILITY", "CATCH_ALL") else STATUS.get(rating or "", "UNKNOWN"))
    note = f"FullEnrich: {(rating or 'unrated').replace('_', ' ').lower()}"
    on_domain = not row["canonical_domain"] or email.split("@")[-1] == row["canonical_domain"]
    if not row["canonical_domain"]:
        note += "; the company has no website, so the address's domain was not checked"
    elif not on_domain:
        note += "; not on the company's domain, so not used"
    if is_suppressed(db, email=email):
        note += "; suppressed, so not used"
    with db.tx() as c:
        em = c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at, note) "
                       "VALUES (%s,%s,%s,'fullenrich','fullenrich',now(),%s) ON CONFLICT (contact_id, email) DO UPDATE SET "
                       "status=EXCLUDED.status, provider=EXCLUDED.provider, checked_at=EXCLUDED.checked_at, note=EXCLUDED.note "
                       "WHERE engine_contact_emails.source <> 'operator' RETURNING id", (row["contact_id"], email, status, note)).fetchone()
    stats["credits"] += credits
    _end(db, row, "found", note, stats, actor, email=email, email_status=status, credits=credits)
    if em and status == "VALID" and on_domain and not is_suppressed(db, email=email):
        from dentrebair.engine.drafts import use_found_email
        if use_found_email(db, cfg, str(row["opportunity_id"]), str(row["contact_id"]), str(em["id"]), email, actor=actor):
            stats["attached"] += 1


def not_on_linkedin(db: Database, campaign_id: str) -> list[dict]:
    """D-121: the people being contacted in this list who are known not to be on LinkedIn (the LinkedIn check or
    ReachHunt found nobody), have no address to send to and have not been looked for on FullEnrich yet."""
    pat = NOT_ON_LINKEDIN + "%"
    return db.all(
        "SELECT DISTINCT ON (ct.id) ct.id AS contact_id, o.id AS opportunity_id, ct.full_name FROM engine_opportunities o "
        "JOIN engine_opportunity_contacts oc ON oc.opportunity_id=o.id AND oc.is_buyer JOIN engine_contacts ct ON ct.id=oc.contact_id "
        "JOIN engine_campaign_companies cc ON cc.campaign_id=o.campaign_id AND cc.company_id=o.company_id AND cc.moved_at IS NULL "
        "WHERE o.campaign_id=%s AND o.state NOT IN ('rejected','closed','sent') AND ct.profile_url IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM engine_drafts d WHERE d.opportunity_id=o.id AND coalesce(d.recipient,'') <> '') "
        "AND NOT EXISTS (SELECT 1 FROM engine_contact_emails e WHERE e.contact_id=ct.id AND (e.status='VALID' OR e.source='operator')) "
        "AND NOT EXISTS (SELECT 1 FROM engine_email_lookups f WHERE f.contact_id=ct.id AND f.provider='fullenrich') "
        "AND (EXISTS (SELECT 1 FROM engine_linkedin_outreach l WHERE l.contact_id=ct.id AND l.route='email' AND l.reason LIKE %s) "
        " OR EXISTS (SELECT 1 FROM engine_email_lookups r WHERE r.contact_id=ct.id AND r.provider='reachhunt' "
        "            AND r.status='not_found' AND r.detail LIKE %s)) ORDER BY ct.id, o.created_at",
        (campaign_id, pat, pat))


def find_not_on_linkedin(db: Database, cfg: EngineConfig, fe: Any, campaign_id: str, *, actor: str) -> dict[str, Any]:
    """D-121 (operator, 2026-12-15): Find emails on the list page. Everyone in `not_on_linkedin` goes straight to
    FullEnrich (ReachHunt searches LinkedIn, so it cannot find them) and their searches start now; the worker checks
    them every few minutes. A ReachHunt lookup still waiting for them is closed."""
    rows = not_on_linkedin(db, campaign_id)
    for r in rows:
        cid = str(r["contact_id"])
        queue_fullenrich(db, cid, str(r["opportunity_id"]), f"{ASKED}: not on LinkedIn, so FullEnrich looks")
        db.run("UPDATE engine_email_lookups SET status='failed', detail='not on LinkedIn; FullEnrich looks instead', "
               "finished_at=now(), updated_at=now() WHERE contact_id=%s AND provider='reachhunt' AND status='queued'", (cid,))
    if not rows:
        return {"queued": 0}
    stats = run_fullenrich(db, cfg, fe, actor=actor, asked=True, contact_ids=[str(r["contact_id"]) for r in rows])
    return {"queued": len(rows), **stats}


def lookups_for(db: Database, opportunity_id: str) -> list[dict]:
    """Every lookup of the opportunity's contacts; per contact the one that matters last (an open one, else the latest),
    so a dict built from the list keeps it."""
    return db.all("SELECT l.*, ct.full_name FROM engine_email_lookups l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "WHERE l.opportunity_id=%s ORDER BY (l.status = ANY(%s)), l.updated_at", (opportunity_id, list(OPEN)))


# ---------------------------------------------------------------- steps 1 and 2 again (after deploying)
def retry_pending(db: Database, cfg: EngineConfig, verifier: Any, *, reachhunt: bool, campaign_id: str | None = None,
                  contact_id: str | None = None, actor: str = ACTOR) -> list[dict[str, Any]]:
    """Run steps 1 and 2 again for every contact-pending buyer that has no usable address and no ReachHunt lookup yet,
    for example once Reacher can reach mail servers. A confirmed address becomes the recipient; a real failure queues
    ReachHunt (when `reachhunt`)."""
    from types import SimpleNamespace
    from dentrebair.engine.buyers import _verify_email, third_step
    from dentrebair.engine.drafts import use_found_email
    rows = db.all(
        "SELECT o.id AS opportunity_id, ct.id AS contact_id, ct.full_name, ct.anchor AS contact_anchor, co.* FROM engine_opportunities o "
        "JOIN engine_opportunity_contacts oc ON oc.opportunity_id=o.id AND oc.is_buyer JOIN engine_contacts ct ON ct.id=oc.contact_id "
        "JOIN engine_companies co ON co.id=o.company_id WHERE o.contact_pending AND o.state NOT IN ('rejected','closed','sent') "
        "AND (%s::uuid IS NULL OR o.campaign_id=%s::uuid) AND (%s::uuid IS NULL OR ct.id=%s::uuid) "
        "AND NOT EXISTS (SELECT 1 FROM engine_contact_emails e WHERE e.contact_id=ct.id AND (e.status='VALID' OR e.source='operator')) "
        "AND NOT EXISTS (SELECT 1 FROM engine_email_lookups l WHERE l.contact_id=ct.id)", (campaign_id, campaign_id, contact_id, contact_id))
    deps = SimpleNamespace(email=verifier, reachhunt=reachhunt)
    out = []
    for r in rows:
        notes: list[str] = []
        published = db.one("SELECT email FROM engine_contact_emails WHERE contact_id=%s AND source='published' LIMIT 1",
                            (r["contact_id"],))
        person = SimpleNamespace(name=r["full_name"], email=published["email"] if published else None,
                                 anchor=r["contact_anchor"])       # D-136: _verify_email reads it for a published address
        email, answer = _verify_email(deps, db, person, r, notes)
        lookup = third_step(deps, person, r, email, answer, notes)
        with db.tx() as c:
            em = None
            if email:
                em = c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at, note) "
                               "VALUES (%s,%s,%s,%s,%s,now(),%s) ON CONFLICT (contact_id, email) DO UPDATE SET status=EXCLUDED.status, "
                               "provider=EXCLUDED.provider, checked_at=EXCLUDED.checked_at, note=EXCLUDED.note RETURNING id",
                               (r["contact_id"], email["email"], email["status"], email["source"], email["provider"], email["note"])).fetchone()
            if lookup:
                queue(c, str(r["contact_id"]), str(r["opportunity_id"]), lookup)
            audit(c, actor, "engine:email_retry", "engine_opportunity", str(r["opportunity_id"]),
                  {"email_status": email["status"] if email else None, "reachhunt_queued": bool(lookup), "notes": notes})
        attached = bool(em and email["status"] == "VALID" and
                        use_found_email(db, cfg, str(r["opportunity_id"]), str(r["contact_id"]), str(em["id"]), email["email"], actor=actor))
        out.append({"buyer": r["full_name"], "company": r["name"], "email": email["status"] if email else None,
                    "recipient_set": attached, "reachhunt_queued": bool(lookup), "notes": notes})
    return out


# ---------------------------------------------------------------- the review page's Find email
def find_now(db: Database, cfg: EngineConfig, rh: Any, verifier: Any, *, opportunity_id: str, contact_id: str,
             actor: str, fe: Any = None) -> dict[str, Any]:
    """D-067 (operator, 2026-12-12): Find email on the review page, for a buyer with no address. Steps 1 and 2 run first
    (the published address, then the common patterns checked with the mail server). When they give no confirmed address,
    or cannot run here (outbound port 25 blocked), the click is the operator's go-ahead for ReachHunt, even after a LinkedIn
    reply. ReachHunt's lookup takes time (it adds the person, then searches): each click moves it on by one
    step, within the daily lookup limit; the worker moves it on too. A lookup that found nothing is started again.
    D-120: when ReachHunt finds nothing (or is not set up), FullEnrich (`fe`) looks next."""
    fe_on = fe is not None and cfg.buyers.fullenrich.enabled
    found = retry_pending(db, cfg, verifier, reachhunt=rh is not None, contact_id=contact_id, actor=actor)
    if any(f["recipient_set"] for f in found):
        return {"found": True}
    why = "; ".join(found[0]["notes"]) if found else "no confirmed address"
    rows = {r["provider"]: r["status"] for r in db.all(
        "SELECT provider, status FROM engine_email_lookups WHERE contact_id=%s", (contact_id,))}
    open_fe = rows.get("fullenrich") in OPEN
    rh_ended = rows.get("reachhunt") in ("not_found", "failed")
    # FullEnrich's turn: it is searching already, ReachHunt is not set up, or ReachHunt ended without an email and
    # FullEnrich has not looked yet (so the click does not pay ReachHunt again first)
    if fe_on and (rh is None or open_fe or (rh_ended and "fullenrich" not in rows)):
        if not open_fe:
            queue_fullenrich(db, contact_id, opportunity_id, f"{ASKED}: {why}")
        return run_fullenrich(db, cfg, fe, actor=actor, contact_id=contact_id, asked=True)
    if rh is None:
        return {"found": False, "stopped": "no email finder is set up (ReachHunt or FullEnrich) and the mail server gave "
                                           "no confirmed address"}
    with db.tx() as c:
        if not queue(c, contact_id, opportunity_id, f"{ASKED}: {why}"[:500]):
            c.execute("UPDATE engine_email_lookups SET status='queued', reason=%s, detail=NULL, member_id=NULL, lead_id=NULL, "
                      "started_at=NULL, find_started_at=NULL, finished_at=NULL, updated_at=now() WHERE contact_id=%s "
                      "AND provider='reachhunt' AND status IN ('not_found','failed')", (f"{ASKED}: {why}"[:500], contact_id))
    out = run_lookups(db, cfg, rh, verifier=verifier, actor=actor, contact_id=contact_id, asked=True, fallback=fe_on)
    if fe_on and out.get("to_fullenrich"):
        out["fullenrich"] = run_fullenrich(db, cfg, fe, actor=actor, contact_id=contact_id, asked=True)
    return out
