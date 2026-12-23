"""One opportunity's drafts: review, Send, the LinkedIn and email actions, outcome and CSV export."""
from __future__ import annotations

import re

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from dentrebair.engine.followups import settings as followup_settings
from dentrebair.api import presentable
from dentrebair.api.web import Web, _404

REVIEW_NOTICES = {     # D-066: what a Send that did not send right away did, shown on the review page it returns to
    "email_queued": "Approved. The email goes on its own if LinkedIn gets no answer in time, and not at all if they reply there.",
    "linkedin_queued": "Approved and queued. LinkedIn requests go one by one, 10 to 17 minutes apart, so LinkedIn sees no burst. "
                       "The LinkedIn section shows when this one goes."}


def register(app: FastAPI, w: Web) -> None:
    # the shared helpers (api/web.py) under their usual names, so route bodies read as before the split
    (runtime, operator, csrf, render, back, engine_cfg, run_now, reachhunt, fullenrich, outreach_deps, limits_today,
     uid, email_waits_for_linkedin, send_email) = (
        w.runtime, w.operator, w.csrf, w.render, w.back, w.engine_cfg, w.run_now, w.reachhunt,
        w.fullenrich, w.outreach_deps, w.limits_today, w.uid, w.email_waits_for_linkedin, w.send_email)

    @app.get("/engine/opportunities/{oid}", response_class=HTMLResponse)
    def engine_opportunity(request: Request, oid: str, user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.email_lookup import lookups_for
        from dentrebair.engine.linkedin import check_for, misses
        from dentrebair.engine.sales import usable_claims
        oid = uid(oid)
        db = runtime().db
        opp = db.one("SELECT o.*, c.name AS company, c.website, c.city, c.country FROM engine_opportunities o "
                     "JOIN engine_companies c ON c.id=o.company_id WHERE o.id=%s", (oid,)) or _404()
        ver = db.one("SELECT * FROM engine_verifications WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        sol = db.one("SELECT * FROM engine_solutions WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        draft = db.one("SELECT * FROM engine_drafts WHERE opportunity_id=%s", (oid,))
        people = db.all("SELECT ct.*, oc.fit, oc.relevance, oc.is_buyer, oc.closeness, oc.selection_reason FROM engine_opportunity_contacts oc "
                        "JOIN engine_contacts ct ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s ORDER BY oc.is_buyer DESC, ct.full_name", (oid,))
        emails = {}
        for p in people:
            emails[str(p["id"])] = db.all("SELECT * FROM engine_contact_emails WHERE contact_id=%s ORDER BY created_at", (p["id"],))
        claims = db.all("SELECT cl.*, oc.role AS claim_role FROM engine_opportunity_claims oc JOIN engine_claims cl ON cl.id=oc.claim_id "
                        "WHERE oc.opportunity_id=%s ORDER BY cl.created_at, cl.id", (oid,))
        sources = {}
        for cl in claims:
            sources[str(cl["id"])] = db.all("SELECT ce.relation, ce.quote, ev.url, ev.source_type FROM engine_claim_evidence ce "
                                            "JOIN engine_evidence ev ON ev.id=ce.evidence_id WHERE ce.claim_id=%s", (cl["id"],))
        usable = {c.id for c in usable_claims(db, oid).values()}
        ctx = dict(opp=opp, ver=ver, sol=sol, draft=draft, people=people, emails=emails, claims=claims, sources=sources, usable=usable,
                   approval=None, versions=[], checks=[], recipient_problem=None, max_words=engine_cfg().outreach.max_words,
                   lookups={str(r["contact_id"]): r for r in lookups_for(db, oid)},  # D-062
                   linkedin=check_for(db, oid),                                      # D-063
                   misses=misses(db, [p["id"] for p in people] + ([draft["contact_id"]] if draft else [])),  # D-095
                   limits=limits_today())                                            # D-100
        if draft:
            live = draft["status"] not in ("rejected", "sent")
            ctx.update(approval=dr.active_approval(db, str(draft["id"])), words=dr.words(draft["body"]),
                       linkedin_approval=dr.active_approval(db, str(draft["id"]), "linkedin"),
                       versions=db.all("SELECT * FROM engine_draft_versions WHERE draft_id=%s ORDER BY version", (draft["id"],)),
                       checks=dr.problems(db, engine_cfg(), draft, part="email") if live else [],
                       warns=_shown_warnings(dr.warnings(db, engine_cfg(), draft)) if live else {"email": [], "linkedin": []},    # D-102
                       linkedin_checks=dr.problems(db, engine_cfg(), draft, part="linkedin") if draft["status"] != "rejected" else [],
                       recipient_problem=dr.recipient_problem(db, draft))
            ctx.update(engine_send_context(db, draft, opp))
            ctx.update(engine_email_view(draft))
            from dentrebair.engine.capabilities import load_capabilities
            from dentrebair.engine.images import images_of
            ctx.update(images=images_of(db, str(draft["id"])), image_problem=dr.image_problem(engine_cfg(), draft),
                       link_options=load_capabilities().link_options(),
                       image_pending=db.one("SELECT 1 AS x FROM engine_research_tasks WHERE kind='image' AND scope->>'draft_id'=%s "
                                            "AND status IN ('queued','running') LIMIT 1", (str(draft["id"]),)) is not None)
            from dentrebair.engine import linkedin_texts as lt        # D-063: the LinkedIn note and first message
            on_linkedin = lt.route(db, draft) is not None
            ctx.update(on_linkedin=on_linkedin, linkedin_missing=lt.missing_problem(db, draft),
                       linkedin_cfg=engine_cfg().linkedin, fe_poll=engine_cfg().buyers.fullenrich.poll_minutes,
                       my_mailboxes=db.all("SELECT id, address FROM mailboxes WHERE status='ACTIVE' ORDER BY address"),
                       linkedin_pending=on_linkedin and db.one(
                           "SELECT 1 AS x FROM engine_research_tasks WHERE kind=%s AND scope->>'draft_id'=%s "
                           "AND status IN ('queued','running') LIMIT 1", (lt.KIND, str(draft["id"]))) is not None)
            if on_linkedin and not draft["recipient"] and email_waits_for_linkedin(db, oid):      # D-063 step 6: approved now, the address is found only if needed
                ctx.update(recipient_problem=None, recipient_later=True)
            from dentrebair.engine.linkedin_send import email_wait
            from dentrebair.engine.sending import EngineSender
            from dentrebair.policies.jurisdiction import rule_for
            if draft["status"] == "sent":                    # D-112: where its follow-ups stand
                from dentrebair.engine.followups import plan
                fu_conf = followup_settings(db)
                ctx.update(followup=plan(db, {**draft, "opportunity_id": oid}, fu_conf, EngineSender(runtime(), engine_cfg()).is_dry_run()),
                           followup_conf=fu_conf)
            editing = request.query_params.get("edit")      # D-066: one part's texts open for editing in place
            ctx.update(editing=editing if editing in ("email", "linkedin") and live else None,
                       email_waits=email_waits_for_linkedin(db, oid), email_wait=email_wait(db, engine_cfg()), dry_run=EngineSender(runtime(), engine_cfg()).is_dry_run(),
                       country_check=rule_for(opp["country"], runtime().policy) == "review",
                       notice=REVIEW_NOTICES.get(request.query_params.get("done", "")))
        return render(request, "engine_opportunity.html", **ctx)

    @app.get("/brand/signature-logo")
    def brand_logo(user: str = Depends(operator)):
        """The mailbox signature's logo, for the email preview (the sent email attaches it inline instead)."""
        from dentrebair.execution.brand import signature_logo
        logo = signature_logo(runtime().policy) or _404()
        return Response(logo["path"].read_bytes(), media_type=logo["media_type"], headers={"Cache-Control": "private, max-age=300"})

    @app.get("/engine/drafts/{did}/image/{iid}")
    def engine_draft_image(did: str, iid: str, user: str = Depends(operator)):
        row = runtime().db.one("SELECT bytes, media_type FROM engine_draft_images WHERE id=%s AND draft_id=%s",
                               (uid(iid), uid(did))) or _404()
        return Response(bytes(row["bytes"]), media_type=row["media_type"], headers={"Cache-Control": "private, max-age=86400"})

    def engine_email_view(draft: dict) -> dict:
        """The draft as the recipient will see it: the same composer the send uses (paragraphs, links, the image and the
        page it opens, the signature and footer of the mailbox it would go from). Inline images point at local routes."""
        from dentrebair.engine.sending import EngineSender, SendError
        try:
            s = EngineSender(runtime(), engine_cfg())
            mailbox = s.mailbox_for(draft)
            payload, _ = s.compose(draft, mailbox)
        except SendError as exc:
            return {"email_html": None, "email_from": None, "email_error": str(exc)}
        out = re.sub(r"^.*?<body[^>]*>|</body></html>$", "", payload["html"], flags=re.S)
        if payload.get("image"):
            out = out.replace(f'src="cid:{payload["image"]["cid"]}"', f'src="/engine/drafts/{draft["id"]}/image/{draft["image_id"]}"')
        if payload.get("signature_logo"):
            out = out.replace(f'src="cid:{payload["signature_logo"]["cid"]}"', 'src="/brand/signature-logo"')
        return {"email_html": out, "email_from": mailbox["address"], "email_error": None}

    def engine_send_context(db, draft: dict, opp: dict) -> dict:
        """Phase 5b (D-053): the send record, replies and outcomes. The email as it would leave is `engine_email_view`."""
        from dentrebair.engine.enums import Outcome
        from dentrebair.engine.sending import events_for, suggested_outcome
        out = dict(sends=[], events=[], outcomes=[], outcome_choices=[o.value for o in Outcome], suggestion=None)
        did = str(draft["id"])
        out["sends"] = db.all("SELECT o.*, mb.address AS mailbox FROM outbox o JOIN mailboxes mb ON mb.id=o.mailbox_id "
                              "WHERE o.engine_draft_id=%s ORDER BY o.created_at", (did,))
        out["events"] = [dict(e, suggested=suggested_outcome(e)) for e in events_for(db, did)]
        out["outcomes"] = db.all("SELECT * FROM engine_outcomes WHERE opportunity_id=%s ORDER BY created_at", (opp["id"],))
        out["suggestion"] = next((e["suggested"] for e in reversed(out["events"]) if e["suggested"]), None)
        return out

    def _shown_warnings(w: dict) -> dict:
        """D-108: the email's word count shows beside it (amber when over), so it is not repeated in the sheet note."""
        return {**w, "email": [x for x in w["email"] if not re.match(r"body has \d+ words", x)]}

    @app.post("/engine/drafts/{did}/send", dependencies=[Depends(csrf)])
    def engine_draft_send(did: str, seen: str = Form(""), email: str = Form(""), jurisdiction_ack: str = Form(""),
                          user: str = Depends(operator)):
        """D-066: Send is the approval of the version on screen, then the send; a dry run unless live sending is on (D-002,
        D-027, D-053). Without a recipient nothing is tried: the address typed in the Send box is set first. On the
        LinkedIn route before the email is due (D-063), Send approves the email and it goes when the wait ends."""
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.sending import SendError
        did = uid(did)
        r = runtime()
        row = r.db.one("SELECT opportunity_id FROM engine_drafts WHERE id=%s", (did,)) or _404()
        page = f"/engine/opportunities/{row['opportunity_id']}"
        try:
            done = send_email(did, seen=seen, email=email, ack=jurisdiction_ack == "1", user=user)
        except (dr.DraftError, SendError) as exc:
            raise HTTPException(409, str(exc))
        return back(page + ("?done=email_queued#email-head" if done == "queued" else "#email-head"))

    @app.post("/engine/opportunities/{oid}/outcome", dependencies=[Depends(csrf)])
    def engine_outcome(oid: str, outcome: str = Form(...), note: str = Form(""), event_id: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine.sending import SendError, record_outcome
        oid = uid(oid)
        db = runtime().db
        db.one("SELECT 1 AS x FROM engine_opportunities WHERE id=%s", (oid,)) or _404()
        try:
            record_outcome(db, oid, outcome, actor=user, note=note, event_id=uid(event_id) if event_id else None)
        except ValueError:
            raise HTTPException(422, "pick an outcome from the list")
        except SendError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine/opportunities/{oid}")

    @app.post("/engine/drafts/{did}/action", dependencies=[Depends(csrf)])
    def engine_draft_action(did: str, action: str = Form(...), subject: str | None = Form(None), body: str | None = Form(None),
                            email: str = Form(""), note: str = Form(""), page: str = Form(""), include: str = Form(""),
                            li_note: str | None = Form(None), li_message: str | None = Form(None), part: str = Form("email"),
                            seen: str = Form(""), mailbox: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        from dentrebair.engine.linkedin_send import ByHandError
        from dentrebair.engine.sending import SendError, mark_sent_elsewhere
        did = uid(did)
        db = runtime().db
        row = db.one("SELECT opportunity_id, subject, body, recipient FROM engine_drafts WHERE id=%s", (did,)) or _404()
        try:
            if action == "edit":                   # one part's texts; the email's form also carries its recipient
                dr.edit(db, engine_cfg(), did, actor=user, linkedin_note=li_note, linkedin_message=li_message,
                        subject=row["subject"] if subject is None else subject, body=row["body"] if body is None else body)
                if email.strip() and email.strip().lower() != (row["recipient"] or ""):
                    dr.set_recipient(db, engine_cfg(), did, email=email, actor=user)
            elif action == "linkedin_texts":     # D-063: ask the model for (fresh) LinkedIn texts
                from dentrebair.engine.linkedin_texts import queue_texts
                queue_texts(db, did, actor=user, again=True)
            elif action == "redraft":
                dr.queue_redraft(db, did, actor=user)
            elif action == "image":
                from dentrebair.engine.images import queue_image
                queue_image(db, engine_cfg(), did, actor=user)
            elif action == "image_link":
                from dentrebair.engine.images import set_image_link
                set_image_link(db, did, page, actor=user)
            elif action == "include_image":       # the tick box: send the workflow image with this email or not
                res = dr.set_include_image(db, engine_cfg(), did, include == "1", actor=user)
                if res["needs_image"]:
                    from dentrebair.engine.images import queue_image
                    queue_image(db, engine_cfg(), did, actor=user)
            elif action == "reject":               # one part's text, with the operator's reason
                dr.reject_part(db, engine_cfg(), did, part, actor=user, reason=note)
            elif action == "regenerate":           # the model writes that part again, now (a rejection reason guides it)
                if part in ("linkedin", "linkedin_note", "linkedin_message"):
                    from dentrebair.engine.linkedin_texts import queue_texts
                    only = {"linkedin_note": "note", "linkedin_message": "message"}.get(part)
                    q = queue_texts(db, did, actor=user, again=True, only=only)
                else:
                    q = dr.queue_redraft(db, did, actor=user)
                if q.get("task_id"):
                    run_now(q["task_id"])
                elif q.get("reason"):
                    raise HTTPException(409, q["reason"])
            elif action == "send_linkedin":        # D-066: approves the texts on screen, then the connection request now
                from dentrebair.engine.linkedin_send import run_outreach
                before = db.one("SELECT state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (row["opportunity_id"],))
                if before is None:
                    raise HTTPException(409, "this prospect is not on the LinkedIn route")
                if before["state"] != "planned":
                    raise HTTPException(409, "not sent: the connection request has already gone")
                dr.approve_seen(db, engine_cfg(), did, part="linkedin", seen=seen, actor=user)
                rh, sender = outreach_deps()
                stats = run_outreach(db, engine_cfg(), rh, sender, actor=user, opportunity_id=str(row["opportunity_id"]))
                after = db.one("SELECT state, waiting_for FROM engine_linkedin_outreach WHERE opportunity_id=%s",
                               (row["opportunity_id"],))
                if stats.get("skipped"):
                    raise HTTPException(409, f"not sent: {stats['skipped']}")
                if after["state"] == before["state"]:
                    from dentrebair.engine.linkedin_send import QUEUED
                    if (after["waiting_for"] or "").startswith(QUEUED):       # D-133: it goes on its turn
                        return back(f"/engine/opportunities/{row['opportunity_id']}?done=linkedin_queued")
                    raise HTTPException(409, "not sent: " + presentable.prose(after["waiting_for"] or "waiting for the next step"))
            elif action == "find_email":           # D-067: steps 1 and 2, then ReachHunt one step on, now
                from dentrebair.engine.email_lookup import find_now
                from dentrebair.engine.runtime import email_verifier
                contact = db.one("SELECT contact_id FROM engine_drafts WHERE id=%s", (did,))["contact_id"]
                if contact is None:
                    raise HTTPException(409, "no buyer was identified for this draft, so there is no one to look up")
                r = runtime()
                res = find_now(db, engine_cfg(), reachhunt(), email_verifier(r.settings, r.policy),
                               opportunity_id=str(row["opportunity_id"]), contact_id=str(contact), actor=user,
                               fe=fullenrich())
                fe_res = res.get("fullenrich") or {}
                why = (res.get("stopped") or fe_res.get("stopped") or res.get("skipped") or res.get("error")
                       or fe_res.get("error") or res.get("deferred"))
                if why:
                    raise HTTPException(409, f"no address yet: {why}")
            elif action == "check_linkedin":       # D-078: move this buyer's LinkedIn check on by one step, now
                from dentrebair.engine.linkedin import run_checks
                from dentrebair.engine.runtime import email_verifier
                rh = reachhunt()
                if rh is None:
                    raise HTTPException(409, "ReachHunt is not set up on this server (ENRICHMENT_PROVIDER=reachhunt and "
                                             "REACHHUNT_API_KEY), so LinkedIn cannot be checked")
                contact = db.one("SELECT contact_id FROM engine_drafts WHERE id=%s", (did,))["contact_id"]
                r = runtime()
                res = run_checks(db, engine_cfg(), rh, contact_id=str(contact), actor=user,
                                 verifier=email_verifier(r.settings, r.policy))
                why = res.get("stopped") or res.get("error") or res.get("deferred") or res.get("skipped")
                if why:
                    raise HTTPException(409, f"LinkedIn check: {why}")
            elif action == "reject_prospect":      # the whole prospect: nothing on either channel; the contact stays
                dr.reject(db, did, actor=user, reason=note or "rejected by operator")
            elif action == "sent_by_hand":         # D-114: they emailed it themself, from one of the app's mailboxes
                from dentrebair.engine.sending import mark_sent_by_hand
                mark_sent_by_hand(db, did, mailbox_id=uid(mailbox) if mailbox else "", recipient=email, actor=user)
            elif action == "linkedin_sent_by_hand":   # D-114: they messaged the person on LinkedIn themself
                from dentrebair.engine.linkedin_send import mark_sent_by_hand as li_by_hand
                li_by_hand(db, engine_cfg(), str(row["opportunity_id"]), actor=user)
            elif action == "linkedin_replied_by_hand":
                from dentrebair.engine.linkedin_send import mark_replied_by_hand
                mark_replied_by_hand(db, str(row["opportunity_id"]), actor=user)
            elif action == "sent_elsewhere":       # D-066: recording it approves the version on screen
                dr.approve_seen(db, engine_cfg(), did, part="email", seen=seen, actor=user)
                mark_sent_elsewhere(db, engine_cfg(), did, actor=user)
            else:
                raise HTTPException(400, "unknown action")
        except (dr.DraftError, SendError, ByHandError) as exc:
            raise HTTPException(409, str(exc))
        return back(f"/engine/opportunities/{row['opportunity_id']}")

    @app.get("/engine/export.csv")
    def engine_export(campaign: str, user: str = Depends(operator)):
        from dentrebair.engine import drafts as dr
        campaign = uid(campaign)
        db = runtime().db
        db.one("SELECT 1 AS x FROM engine_research_campaigns WHERE id=%s", (campaign,)) or _404()
        text, excluded = dr.export(db, engine_cfg(), campaign, actor=user)
        headers = {"Content-Disposition": f'attachment; filename="dentrebair-drafts-{campaign[:8]}.csv"',
                   "X-Excluded-Drafts": str(len(excluded))}
        return Response(text, media_type="text/csv; charset=utf-8", headers=headers)
