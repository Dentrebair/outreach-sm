"""Creating engine campaigns and companies. Budgets are copied from config at creation (D-025, D-040, D-042)."""
from __future__ import annotations

from dentrebair.engine.config import EngineConfig
from dentrebair.engine.states import audit
from dentrebair.persistence.db import Database, J


def create_campaign(db: Database, name: str, cfg: EngineConfig, *, actor: str, config: dict | None = None) -> str:
    b = cfg.budgets
    with db.tx() as c:
        row = c.execute(
            "INSERT INTO engine_research_campaigns(name, budget_usd, sourcing_budget_usd, company_budget_usd, company_search_limit, "
            "company_reserve_usd, stage_search_ceilings, config) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (name, b.campaign_usd, b.sourcing_usd, b.company_usd, b.company_searches, b.company_reserve_usd,
             J({s.value: n for s, n in b.stage_searches.items()}), J(config or {}))).fetchone()
        audit(c, actor, "engine:campaign_created", "engine_campaign", str(row["id"]), {"name": name})
    return str(row["id"])


def add_company(db: Database, campaign_id: str, *, name: str, discovery_mode: str, place_id: str | None = None,
                canonical_domain: str | None = None, country: str | None = None, is_mock: bool = False) -> tuple[str, bool]:
    """Returns (company id, created). An existing company with the same place ID or domain is reused (D-042)."""
    if not (place_id or canonical_domain):
        raise ValueError("a company needs a place ID or a canonical domain (identity record)")
    with db.tx() as c:
        existing = c.execute("SELECT id FROM engine_companies WHERE place_id=%s OR canonical_domain=%s LIMIT 1",
                             (place_id, canonical_domain)).fetchone()
        if existing:
            cid, created = str(existing["id"]), False
        else:
            cid = str(c.execute("INSERT INTO engine_companies(name, place_id, canonical_domain, country, discovery_mode, is_mock) "
                                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                                (name, place_id, canonical_domain, country, discovery_mode, is_mock)).fetchone()["id"])
            created = True
        c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                  (campaign_id, cid))
    return cid, created
