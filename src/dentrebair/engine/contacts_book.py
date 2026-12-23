"""D-114: Contacts, the companies moved off Ranked opportunities, with what went to each person and how they answered.
D-138: Delete on Ranked opportunities moves them here, each labelled Sent, Replied or Not sent. Their follow-ups,
replies and LinkedIn steps go on after the move."""
from __future__ import annotations

from dentrebair.engine import dashboard as dash
from dentrebair.engine.board import SENT_LI
from dentrebair.persistence.db import Database

LI_SAID = {"planned": "Not sent", "inviting": "Request going", "invited": "Request sent", "accepted": "Accepted",
           "messaged": "Messaged", "replied": "Replied", "emailing": "No answer", "emailed": "No answer",
           "no_address": "No answer", "withdrawn": "Stopped", "email_only": "Not active"}


def moved(db: Database, *, q: str = "", dry: bool = False) -> list[dict]:
    like = f"%{q.strip().lower()}%" if q.strip() else None
    rows = db.all(
        "SELECT cc.campaign_id, cc.company_id, cc.moved_at, k.name AS list_name, co.name AS company, co.canonical_domain, "
        "  d.id AS draft_id, d.opportunity_id, d.recipient, d.status AS draft_status, ct.full_name, ct.role, "
        "  COALESCE(l.profile_url, ct.profile_url) AS profile_url, l.state AS li_state, l.sent_by_hand, "
        "  EXISTS (SELECT 1 FROM outbox o WHERE o.engine_draft_id=d.id AND o.manual) AS emailed_by_hand "
        "FROM engine_campaign_companies cc JOIN engine_research_campaigns k ON k.id=cc.campaign_id "
        "JOIN engine_companies co ON co.id=cc.company_id "
        "LEFT JOIN LATERAL (SELECT * FROM engine_drafts x WHERE x.campaign_id=cc.campaign_id AND x.company_id=cc.company_id "
        "                   ORDER BY (x.status='sent') DESC, x.created_at DESC LIMIT 1) d ON true "
        "LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
        "LEFT JOIN engine_linkedin_outreach l ON l.opportunity_id=d.opportunity_id AND l.contact_id=d.contact_id "
        "WHERE cc.moved_at IS NOT NULL AND (%(q)s::text IS NULL OR lower(co.name) LIKE %(q)s OR lower(COALESCE(ct.full_name,'')) LIKE %(q)s "
        "      OR lower(COALESCE(d.recipient,'')) LIKE %(q)s) "
        "ORDER BY cc.moved_at DESC, co.name", {"q": like})
    by_draft = {str(p["draft_id"]): p for p in dash.people(db, dry=dry)}
    out = []
    for r in rows:
        p = by_draft.get(str(r["draft_id"])) if r["draft_id"] else None
        went = bool((p and p["emailed_at"]) or r["emailed_by_hand"] or r["li_state"] in SENT_LI)
        replied = bool(p and p["reply"]) or r["li_state"] == "replied"
        out.append({**r, "outcome": "Replied" if replied else "Sent" if went else "Not sent",       # D-138
                    "outcome_tone": "done" if replied or went else "todo", "emailed_at": p["emailed_at"] if p else None, "followups": p["followups"] if p else 0,
                    "reply": p["reply"] if p else None, "reply_label": p["reply_label"] if p else "No reply",
                    "tone": p["tone"] if p else "todo", "summary": p["summary"] if p else None,
                    "li_label": LI_SAID.get(r["li_state"] or "", "")})
    return out
