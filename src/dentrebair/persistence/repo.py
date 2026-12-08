"""Repository functions for research, workflow and learning data.

Sending-related tables (messages, approvals, outbox, counters) are handled in
dentrebair.execution, next to the transactional logic that protects them.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.integrations.search.fetch import registrable_domain
from dentrebair.persistence.db import J, Database

_SUFFIXES = r"\b(private|pvt|limited|ltd|llp|llc|inc|incorporated|gmbh|co|company|corp|corporation|plc|pty|sa|srl|bv|ag)\b"


def name_key(name: str) -> str:
    n = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    n = re.sub(_SUFFIXES, " ", n)
    return re.sub(r"\s+", " ", n).strip()


def url_hash(url: str) -> str:
    return hashlib.sha256(url.strip().rstrip("/").lower().encode()).hexdigest()


class Repo:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------ audit & controls
    def audit(self, actor: str, action: str, target_type: str | None = None, target_id: str | None = None,
              details: dict | None = None) -> None:
        self.db.run("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,%s,%s,%s,%s)",
                    (actor, action, target_type, str(target_id) if target_id else None, J(details or {})))

    def get_control(self, key: str) -> dict | None:
        row = self.db.one("SELECT value, updated_by, updated_at FROM system_controls WHERE key=%s", (key,))
        return row

    def set_control(self, key: str, value: Any, actor: str) -> None:
        self.db.run("INSERT INTO system_controls(key, value, updated_by) VALUES (%s,%s,%s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
                    (key, J(value), actor))
        self.audit(actor, f"control:{key}", "system_controls", key, {"value": value})

    def emergency_stopped(self) -> bool:
        row = self.get_control("emergency_stop")
        return bool(row and row["value"].get("active"))

    # ------------------------------------------------------------ campaigns
    def create_campaign(self, name: str, params: dict, mode: str, daily_limit: int) -> str:
        row = self.db.one("INSERT INTO campaigns(name, params, mode, daily_send_limit) VALUES (%s,%s,%s,%s) RETURNING id",
                          (name, J(params), mode, daily_limit))
        return str(row["id"])

    def get_campaign(self, campaign_id: str) -> dict | None:
        return self.db.one("SELECT * FROM campaigns WHERE id=%s", (campaign_id,))

    def list_campaigns(self) -> list[dict]:
        return self.db.all("SELECT * FROM campaigns ORDER BY created_at DESC")

    def set_campaign_status(self, campaign_id: str, status: str, actor: str) -> None:
        self.db.run("UPDATE campaigns SET status=%s, updated_at=now() WHERE id=%s", (status, campaign_id))
        self.audit(actor, f"campaign:{status}", "campaign", campaign_id)

    # ------------------------------------------------------------ companies & prospects
    def find_company(self, name: str, website: str | None, country: str | None = None) -> dict | None:
        domain = registrable_domain(website) if website else None
        if domain:
            row = self.db.one("SELECT * FROM companies WHERE domain=%s", (domain,))
            if row:
                return row
        key = name_key(name)
        if not key:
            return None
        rows = self.db.all("SELECT * FROM companies WHERE name_key=%s", (key,))
        for r in rows:
            if not country or not r["country"] or r["country"] == country:
                if not domain or not r["domain"]:
                    return r
        return None

    def upsert_company(self, *, name: str, website: str | None, linkedin_url: str | None = None, country: str | None = None,
                       geography: str | None = None, industry: str | None = None, size_estimate: str | None = None) -> tuple[str, bool]:
        existing = self.find_company(name, website, country)
        if existing:
            self.db.run("UPDATE companies SET website=COALESCE(website,%s), domain=COALESCE(domain,%s), "
                        "linkedin_url=COALESCE(linkedin_url,%s), country=COALESCE(country,%s), geography=COALESCE(geography,%s), "
                        "industry=COALESCE(industry,%s), size_estimate=COALESCE(size_estimate,%s), updated_at=now() WHERE id=%s",
                        (website, registrable_domain(website) if website else None, linkedin_url, country, geography,
                         industry, size_estimate, existing["id"]))
            return str(existing["id"]), False
        row = self.db.one(
            "INSERT INTO companies(name, domain, name_key, website, linkedin_url, country, geography, industry, size_estimate) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (name, registrable_domain(website) if website else None, name_key(name), website, linkedin_url, country,
             geography, industry, size_estimate))
        return str(row["id"]), True

    def get_company(self, company_id: str) -> dict | None:
        return self.db.one("SELECT * FROM companies WHERE id=%s", (company_id,))

    def set_company_identity(self, company_id: str, verified: bool, identity: dict, country: str | None = None) -> None:
        self.db.run("UPDATE companies SET identity_verified=%s, identity=%s, country=COALESCE(country,%s), updated_at=now() WHERE id=%s",
                    (verified, J(identity), country, company_id))

    def add_prospect(self, campaign_id: str, company_id: str, state: str, signals: list | None = None,
                     source: str = "discovery") -> tuple[str, bool]:
        row = self.db.one("INSERT INTO prospects(campaign_id, company_id, state, growth_signals, source) VALUES (%s,%s,%s,%s,%s) "
                          "ON CONFLICT (campaign_id, company_id) DO NOTHING RETURNING id",
                          (campaign_id, company_id, state, J(signals or []), source))
        if row:
            return str(row["id"]), True
        row = self.db.one("SELECT id FROM prospects WHERE campaign_id=%s AND company_id=%s", (campaign_id, company_id))
        return str(row["id"]), False

    def get_prospect(self, prospect_id: str) -> dict | None:
        return self.db.one("SELECT p.*, c.name AS company_name, c.website, c.domain, c.country, c.linkedin_url AS company_linkedin, "
                           "c.identity_verified, c.identity, c.industry, c.geography, c.size_estimate "
                           "FROM prospects p JOIN companies c ON c.id=p.company_id WHERE p.id=%s", (prospect_id,))

    def list_prospects(self, campaign_id: str, states: list[str] | None = None) -> list[dict]:
        sql = ("SELECT p.*, c.name AS company_name, c.website, c.domain, c.country, c.linkedin_url AS company_linkedin, "
               "c.industry, c.geography, c.size_estimate, c.identity_verified, pb.name AS playbook_name, pv.version AS playbook_version, "
               "(SELECT a.payload->>'reason' FROM artifacts a WHERE a.prospect_id=p.id AND a.kind='playbook_choice' "
               " ORDER BY a.version DESC LIMIT 1) AS playbook_reason "
               "FROM prospects p JOIN companies c ON c.id=p.company_id "
               "LEFT JOIN playbook_versions pv ON pv.id=p.playbook_version_id LEFT JOIN playbooks pb ON pb.id=pv.playbook_id "
               "WHERE p.campaign_id=%s")
        params: list[Any] = [campaign_id]
        if states:
            sql += " AND p.state = ANY(%s)"
            params.append(states)
        return self.db.all(sql + " ORDER BY p.priority DESC NULLS LAST, p.created_at", params)

    def claim_prospects(self, campaign_id: str, states: list[str], owner: str, limit: int, lease_s: int = 1800) -> list[str]:
        with self.db.tx() as c:
            rows = c.execute(
                "SELECT id FROM prospects WHERE campaign_id=%s AND state = ANY(%s) AND (lease_expires_at IS NULL OR lease_expires_at < now()) "
                "ORDER BY priority DESC NULLS LAST, created_at LIMIT %s FOR UPDATE SKIP LOCKED", (campaign_id, states, limit)).fetchall()
            ids = [str(r["id"]) for r in rows]
            if ids:
                c.execute("UPDATE prospects SET lease_owner=%s, lease_expires_at=now() + make_interval(secs => %s) WHERE id = ANY(%s)",
                          (owner, lease_s, ids))
        return ids

    def release(self, prospect_id: str) -> None:
        self.db.run("UPDATE prospects SET lease_owner=NULL, lease_expires_at=NULL WHERE id=%s", (prospect_id,))

    def set_priority(self, prospect_id: str, priority: float | None) -> None:
        self.db.run("UPDATE prospects SET priority=%s WHERE id=%s", (priority, prospect_id))

    def company_investigated_elsewhere(self, company_id: str, campaign_id: str, recency_days: int) -> dict | None:
        """A completed investigation of the same company in another campaign within the recency window."""
        return self.db.one(
            "SELECT p.id, p.campaign_id, p.state FROM prospects p JOIN artifacts a ON a.prospect_id=p.id AND a.kind='investigation' "
            "WHERE p.company_id=%s AND p.campaign_id<>%s AND a.created_at > now() - make_interval(days => %s) "
            "ORDER BY a.created_at DESC LIMIT 1", (company_id, campaign_id, recency_days))

    # ------------------------------------------------------------ sources & evidence
    def upsert_source(self, *, url: str, title: str | None, source_type: str | None, published_at, content_text: str | None,
                      fetch_status: str, injection_flags: list | None = None) -> str:
        h = url_hash(url)
        content_hash = hashlib.sha256((content_text or "").encode()).hexdigest() if content_text else None
        row = self.db.one(
            "INSERT INTO sources(url, url_hash, title, source_type, published_at, content_text, content_hash, fetch_status, injection_flags) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (url_hash) DO UPDATE SET "
            "title=COALESCE(EXCLUDED.title, sources.title), content_text=COALESCE(EXCLUDED.content_text, sources.content_text), "
            "content_hash=COALESCE(EXCLUDED.content_hash, sources.content_hash), published_at=COALESCE(EXCLUDED.published_at, sources.published_at), "
            "fetch_status=CASE WHEN EXCLUDED.content_text IS NOT NULL THEN EXCLUDED.fetch_status ELSE sources.fetch_status END, "
            "injection_flags=EXCLUDED.injection_flags, fetched_at=now() RETURNING id",
            (url, h, title, source_type, published_at, content_text, content_hash, fetch_status, J(injection_flags or [])))
        return str(row["id"])

    def get_source_by_url(self, url: str) -> dict | None:
        return self.db.one("SELECT * FROM sources WHERE url_hash=%s", (url_hash(url),))

    def get_source(self, source_id: str) -> dict | None:
        return self.db.one("SELECT * FROM sources WHERE id=%s", (source_id,))

    def next_evidence_index(self, prospect_id: str) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM evidence WHERE prospect_id=%s", (prospect_id,))
        return int(row["n"]) + 1

    def add_evidence(self, *, prospect_id: str, source_id: str, ref: str, claim: str, excerpt: str, classification: str,
                     temporal_status: str, topic: str | None, observed_date, confidence: float, excerpt_verified: bool) -> str:
        row = self.db.one(
            "INSERT INTO evidence(prospect_id, source_id, ref, claim, excerpt, classification, temporal_status, topic, observed_date, "
            "confidence, excerpt_verified) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (prospect_id, source_id, ref, claim, excerpt, classification, temporal_status, topic, observed_date, confidence,
             excerpt_verified))
        return str(row["id"])

    def list_evidence(self, prospect_id: str) -> list[dict]:
        return self.db.all("SELECT e.*, s.url, s.title AS source_title, s.source_type, s.injection_flags, s.fetch_status "
                           "FROM evidence e JOIN sources s ON s.id=e.source_id WHERE e.prospect_id=%s ORDER BY e.created_at", (prospect_id,))

    def evidence_sources_for_prospect(self, prospect_id: str) -> set[str]:
        """URLs already examined for this prospect, whether or not they produced evidence."""
        rows = self.db.all("SELECT url FROM prospect_sources WHERE prospect_id=%s UNION "
                           "SELECT DISTINCT s.url FROM evidence e JOIN sources s ON s.id=e.source_id WHERE e.prospect_id=%s",
                           (prospect_id, prospect_id))
        return {r["url"] for r in rows}

    def mark_source_examined(self, prospect_id: str, url: str, outcome: str) -> None:
        self.db.run("INSERT INTO prospect_sources(prospect_id, url_hash, url, outcome) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (prospect_id, url_hash) DO UPDATE SET outcome=EXCLUDED.outcome, examined_at=now()",
                    (prospect_id, url_hash(url), url, outcome))

    # ------------------------------------------------------------ artifacts & lineage
    def save_artifact(self, prospect_id: str | None, kind: str, payload: Any, model: str | None = None,
                      prompt_version: str | None = None) -> str:
        with self.db.tx() as c:
            if prospect_id:
                c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{prospect_id}:{kind}",))
            row = c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM artifacts WHERE prospect_id IS NOT DISTINCT FROM %s AND kind=%s",
                            (prospect_id, kind)).fetchone()
            out = c.execute("INSERT INTO artifacts(prospect_id, kind, version, payload, model, prompt_version) VALUES (%s,%s,%s,%s,%s,%s) "
                            "RETURNING id", (prospect_id, kind, row["v"], J(payload), model, prompt_version)).fetchone()
        return str(out["id"])

    def latest_artifact(self, prospect_id: str, kind: str) -> dict | None:
        return self.db.one("SELECT * FROM artifacts WHERE prospect_id=%s AND kind=%s ORDER BY version DESC LIMIT 1", (prospect_id, kind))

    def get_artifact(self, artifact_id: str) -> dict | None:
        return self.db.one("SELECT * FROM artifacts WHERE id=%s", (artifact_id,))

    def link(self, child_type: str, child_id: str, parent_type: str, parent_id: str) -> None:
        self.db.run("INSERT INTO artifact_links VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (child_type, str(child_id), parent_type, str(parent_id)))

    def parents(self, child_type: str, child_id: str) -> list[dict]:
        return self.db.all("SELECT parent_type, parent_id FROM artifact_links WHERE child_type=%s AND child_id=%s",
                           (child_type, str(child_id)))

    # ------------------------------------------------------------ opportunities
    def create_opportunity(self, *, prospect_id: str, challenge_ref: str, challenge: str, decision: str, reasons: list[str],
                           gates: list, scope_central, scope_conservative, scope_optimistic, algorithm_qualifies: bool,
                           priority, process_artifact_id: str, solution_artifact_id: str, qualification_artifact_id: str,
                           design_variant: str = "primary", playbook_version_id: str | None = None) -> str:
        row = self.db.one(
            "INSERT INTO opportunities(prospect_id, challenge_ref, challenge, decision, decision_reasons, gates, scope_central, "
            "scope_conservative, scope_optimistic, algorithm_qualifies, priority, process_artifact_id, solution_artifact_id, "
            "qualification_artifact_id, design_variant, playbook_version_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "RETURNING id",
            (prospect_id, challenge_ref, challenge, decision, J(reasons), J(gates), scope_central, scope_conservative,
             scope_optimistic, algorithm_qualifies, priority, process_artifact_id, solution_artifact_id, qualification_artifact_id,
             design_variant, playbook_version_id))
        return str(row["id"])

    def opportunities_for(self, prospect_id: str) -> list[dict]:
        return self.db.all("SELECT * FROM opportunities WHERE prospect_id=%s ORDER BY priority DESC NULLS LAST, created_at", (prospect_id,))

    def get_opportunity(self, opportunity_id: str) -> dict | None:
        return self.db.one("SELECT * FROM opportunities WHERE id=%s", (opportunity_id,))

    def best_qualified_opportunity(self, prospect_id: str) -> dict | None:
        return self.db.one("SELECT * FROM opportunities WHERE prospect_id=%s AND decision='QUALIFIED' AND NOT invalidated "
                           "ORDER BY priority DESC NULLS LAST, created_at DESC LIMIT 1", (prospect_id,))

    def invalidate_opportunities(self, prospect_id: str, reason: str) -> None:
        self.db.run("UPDATE opportunities SET invalidated=true, invalidated_reason=%s WHERE prospect_id=%s AND NOT invalidated",
                    (reason, prospect_id))

    # ------------------------------------------------------------ contacts
    def upsert_contact(self, *, company_id: str, full_name: str, role: str | None, seniority: str | None, relevance: str | None,
                       linkedin_url: str | None, country: str | None, employment_status: str, employment_evidence: list,
                       source_urls: list, activity: dict | None = None) -> str:
        row = self.db.one(
            "INSERT INTO contacts(company_id, full_name, name_key, role, seniority, relevance, linkedin_url, linkedin_handle, country, "
            "employment_status, employment_evidence, source_urls, activity) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (company_id, name_key) DO UPDATE SET role=EXCLUDED.role, seniority=EXCLUDED.seniority, relevance=EXCLUDED.relevance, "
            "linkedin_url=COALESCE(EXCLUDED.linkedin_url, contacts.linkedin_url), linkedin_handle=COALESCE(EXCLUDED.linkedin_handle, contacts.linkedin_handle), employment_status=EXCLUDED.employment_status, "
            "employment_evidence=EXCLUDED.employment_evidence, source_urls=EXCLUDED.source_urls, activity=EXCLUDED.activity, updated_at=now() "
            "RETURNING id",
            (company_id, full_name, name_key(full_name), role, seniority, relevance, linkedin_url, linkedin_handle(linkedin_url), country, employment_status,
             J(employment_evidence), J(source_urls),
             J(activity or {"d7": "UNKNOWN", "d30": "UNKNOWN", "d90": "UNKNOWN", "posts": []})))
        return str(row["id"])

    def add_contact_email(self, *, contact_id: str, email: str, status: str, verified_at, provider: str, provider_ref: str | None,
                          contact_source: str, confidence: float | None, failure_reason: str | None, is_mock: bool) -> str:
        row = self.db.one(
            "INSERT INTO contact_emails(contact_id, email, verification_status, verified_at, provider, provider_ref, contact_source, "
            "confidence, failure_reason, is_mock) VALUES (%s,lower(%s),%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (contact_id, email) DO UPDATE SET "
            "verification_status=EXCLUDED.verification_status, verified_at=EXCLUDED.verified_at, provider=EXCLUDED.provider, "
            "provider_ref=EXCLUDED.provider_ref, confidence=EXCLUDED.confidence, failure_reason=EXCLUDED.failure_reason, "
            "is_mock=EXCLUDED.is_mock RETURNING id",
            (contact_id, email, status, verified_at, provider, provider_ref, contact_source, confidence, failure_reason, is_mock))
        return str(row["id"])

    def contacts_for_company(self, company_id: str) -> list[dict]:
        return self.db.all(
            "SELECT c.*, ce.id AS email_id, ce.email, ce.verification_status, ce.verified_at, ce.provider, ce.is_mock, ce.failure_reason "
            "FROM contacts c LEFT JOIN LATERAL (SELECT * FROM contact_emails e WHERE e.contact_id=c.id ORDER BY "
            "(e.verification_status='VALID') DESC, e.verified_at DESC NULLS LAST LIMIT 1) ce ON true "
            "WHERE c.company_id=%s ORDER BY c.created_at", (company_id,))

    def get_contact(self, contact_id: str) -> dict | None:
        return self.db.one("SELECT * FROM contacts WHERE id=%s", (contact_id,))

    def get_contact_email(self, email_id: str) -> dict | None:
        return self.db.one("SELECT * FROM contact_emails WHERE id=%s", (email_id,))

    # ------------------------------------------------------------ feedback & knowledge
    def add_feedback(self, *, target_type: str, target_id: str, category: str, label: str | None, comment: str | None, actor: str,
                     human_validated: bool = True, attributed_stage: str | None = None, attribution: dict | None = None) -> str:
        row = self.db.one(
            "INSERT INTO feedback(target_type, target_id, category, label, comment, actor, human_validated, attributed_stage, attribution) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (target_type, str(target_id), category, label, comment, actor, human_validated, attributed_stage, J(attribution) if attribution else None))
        return str(row["id"])

    def list_feedback(self, limit: int = 200) -> list[dict]:
        return self.db.all("SELECT * FROM feedback ORDER BY created_at DESC LIMIT %s", (limit,))

    def add_knowledge(self, *, kind: str, industry: str | None, title: str, body: dict, validated: bool, validated_by: str | None,
                      evidence_refs: list | None = None) -> str:
        row = self.db.one("INSERT INTO knowledge_items(kind, industry, title, body, validated, validated_by, evidence_refs) "
                          "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                          (kind, industry, title, J(body), validated, validated_by, J(evidence_refs or [])))
        return str(row["id"])

    def knowledge_for(self, industry: str | None, kinds: list[str], limit: int = 8) -> list[dict]:
        rows = self.db.all(
            "SELECT * FROM knowledge_items WHERE validated AND kind = ANY(%s) AND (industry IS NULL OR lower(industry)=lower(%s)) "
            "ORDER BY uses DESC, created_at DESC LIMIT %s", (kinds, industry or "", limit))
        if rows:
            self.db.run("UPDATE knowledge_items SET uses=uses+1 WHERE id = ANY(%s)", ([r["id"] for r in rows],))
        return rows
