"""Ranked opportunities: the company list, uploads and pastes, batches, Run, Delete and Move (D-088 to D-116)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from dentrebair.engine import board, uploads
from dentrebair.engine.uploads import batches, is_upload_campaign
from dentrebair.api.web import Web, _404

PER_PAGE = 20                                   # D-096: companies per page on the list page



def _when(t) -> str:
    from dentrebair.api.presentable import when
    return when(t) if t else "earlier"


def _linkedin_done(li: dict | None) -> str | None:
    """D-140: what already happened to this LinkedIn request, or None if it has not gone and is not on its way."""
    from dentrebair.engine.board import SENT_LI
    from dentrebair.engine.linkedin_send import QUEUED
    if li is None or li.get("route") != "linkedin":
        return None
    st = li["state"]
    if st in SENT_LI:
        went = f"request sent {_when(li.get('invited_at') or li.get('inviting_at'))}"
        after = {"accepted": f", accepted {_when(li.get('accepted_at'))}", "messaged": f", first message sent {_when(li.get('messaged_at'))}",
                 "replied": f", they replied {_when(li.get('replied_at'))}", "emailing": ", no answer, so the email is next",
                 "emailed": ", no answer, the email went", "no_address": ", no answer and no email address"}.get(st, "")
        return went + after
    if st == "planned" and (li.get("waiting_for") or "").startswith(QUEUED):
        return "already queued from an earlier Send: " + li["waiting_for"].removeprefix(QUEUED).strip()
    return None


def _email_done(db, d: dict, batch: str) -> str | None:
    """D-140: what already happened to this email, or None if it has not gone and is not on its way."""
    sent = db.one("SELECT recipient, COALESCE(accepted_at, created_at) AS at FROM outbox WHERE engine_draft_id=%s "
                  "AND engine_followup_step IS NULL AND status IN ('ACCEPTED','SENT','DRY_RUN_RECORDED','BOUNCED','UNCERTAIN','SENDING') "
                  "ORDER BY created_at LIMIT 1", (d["id"],))
    if sent or d["status"] == "sent":
        return f"email sent {_when(sent and sent['at'])}" + (f" to {sent['recipient']}" if sent and sent["recipient"] else "")
    open_ = db.one("SELECT i.outcome, b.created_at FROM engine_send_batch_items i JOIN engine_send_batches b ON b.id=i.batch_id "
                   "WHERE i.draft_id=%s AND i.channel='email' AND i.batch_id<>%s AND (i.outcome IS NULL OR i.outcome='queued') "
                   "ORDER BY b.created_at DESC LIMIT 1", (d["id"], batch))
    if open_:
        doing = "waiting for LinkedIn, as your wait setting says" if open_["outcome"] == "queued" else "finding the address or sending"
        return f"already on its way from your Send {_when(open_['created_at'])}: {doing}"
    return None


def _not_ready(s) -> str:
    """D-140: why a ticked company has nothing to send yet."""
    if s.no_contact:
        return "nobody to contact"
    if s.queued_no:
        return f"queued, no. {s.queued_no}"
    return f"{s.current.name.lower()}: {s.current.status}"

def register(app: FastAPI, w: Web) -> None:
    # the shared helpers (api/web.py) under their usual names, so route bodies read as before the split
    (runtime, read_upload, operator, csrf, render, back, engine_cfg, engine_rt, limits_today, uid, fullenrich) = (
        w.runtime, w.read_upload, w.operator, w.csrf, w.render, w.back, w.engine_cfg, w.engine_rt,
        w.limits_today, w.uid, w.fullenrich)
    outreach_deps, send_email, email_waits_for_linkedin = w.outreach_deps, w.send_email, w.email_waits_for_linkedin

    @app.get("/engine", response_class=HTMLResponse)
    def engine_home(request: Request, campaign: str | None = None, uploaded: str | None = None, ran: int = 0,
                    page: int = 1, stage: str = "", moved: int = 0, emails: int = -1,
                    email_note: str = "", sent: str = "", refused: int = 0, user: str = Depends(operator)):
        from dentrebair.engine.email_lookup import not_on_linkedin
        from dentrebair.engine.sales import metrics, rank
        from dentrebair.engine.send_batches import progress as send_progress
        campaign = uid(campaign)
        db = runtime().db
        campaigns = db.all("SELECT k.id, k.name, k.status, k.config, k.created_at FROM engine_research_campaigns k "
                           "WHERE NOT (k.config ? 'pending') AND NOT (k.config ? 'merged_into') "   # D-069 not started, D-115 joined another
                           "AND NOT (EXISTS (SELECT 1 FROM engine_campaign_companies cc WHERE cc.campaign_id=k.id) AND NOT EXISTS "
                           "(SELECT 1 FROM engine_campaign_companies cc WHERE cc.campaign_id=k.id AND cc.moved_at IS NULL)) "
                           "ORDER BY k.created_at DESC LIMIT 50")      # D-114: a list moved to Contacts in full is done
        cid = campaign or (str(campaigns[0]["id"]) if campaigns else None)
        if cid and not any(str(c["id"]) == cid for c in campaigns):
            _404()
        rows = rank(db, cid, engine_cfg(), datetime.now(timezone.utc).date()) if cid else []
        drafts = {str(d["opportunity_id"]): d for d in db.all(
            "SELECT d.opportunity_id, d.id, d.status, d.recipient FROM engine_drafts d WHERE d.campaign_id=%s", (cid,))} if cid else {}
        buyers = {str(b["opportunity_id"]): b for b in db.all(
            "SELECT oc.opportunity_id, ct.full_name, ct.role FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
            "JOIN engine_opportunities o ON o.id=oc.opportunity_id WHERE oc.is_buyer AND o.campaign_id=%s", (cid,))} if cid else {}
        camp = next((c for c in campaigns if str(c["id"]) == cid), None)
        upload = None
        if is_upload_campaign(camp):
            upload = db.one("SELECT * FROM engine_uploads WHERE campaign_id=%s ORDER BY created_at DESC LIMIT 1", (cid,))
        from dentrebair.engine.countries import send_rules
        bd = board.statuses(db, cid) if is_upload_campaign(camp) else None
        rules = send_rules(runtime().policy, [s.company["country"] for s in bd or []
                                              if s.draft and s.draft["status"] not in ("sent", "rejected")])
        return render(request, "engine.html", campaigns=campaigns, cid=cid, rows=rows, drafts=drafts, buyers=buyers,
                      m=metrics(db, cid) if cid else None, camp=camp, country_rules=rules,
                      board=bd, upload=upload,
                      just_uploaded=bool(uploaded), worker=board.worker_status(db), ran=ran,
                      page=page, per_page=PER_PAGE, limits=limits_today(), moved=moved,
                      emails=emails, email_note=email_note, sent=sent[:1000], refused=refused,
                      no_linkedin=len(not_on_linkedin(db, cid)) if cid and is_upload_campaign(camp) else 0,
                      fe_ready=fullenrich() is not None and engine_cfg().buyers.fullenrich.enabled,
                      sf=stage if stage in ("waiting", "working", "queued", "stopped") else "",
                      batches=batches(db, engine_cfg(), cid) if is_upload_campaign(camp) else None,
                      send_batch=send_progress(db, cid) if cid else None)

    @app.get("/engine/campaigns/{campaign_id}/progress")
    def engine_progress(campaign_id: str, ids: str = "", user: str = Depends(operator)):
        """D-096: how far each company is, for the rings on the list page (polled every 5 seconds while any shows)."""
        wanted = [uid(i) for i in ids.split(",") if i.strip()][:PER_PAGE]
        found = board.statuses(runtime().db, uid(campaign_id), company_ids=wanted) if wanted else []
        return {str(s.company["id"]): {"active": s.active, "percent": s.percent, "done": s.done_steps,
                                       "total": len(s.steps), "step": s.current.name} for s in found}

    def upload_page(request: Request, *, mode: str = "paste", status: int = 200, **ctx):
        cfg = engine_cfg()
        base = {"default_usd": cfg.budgets.upload_company_usd, "error": None, "rejected": [], "text": "", "pending": None,
                "columns": uploads.COLUMN_NOTES, "max_contacts": uploads.MAX_CONTACTS, "max_chars": cfg.paste.max_chars}
        resp = render(request, "engine_upload.html", mode="file" if mode == "file" else "paste", **{**base, **ctx})
        resp.status_code = status
        return resp

    @app.get("/engine/upload", response_class=HTMLResponse)
    def engine_upload_form(request: Request, mode: str = "paste", user: str = Depends(operator)):
        return upload_page(request, mode=mode)

    @app.post("/engine/paste", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    def engine_paste(request: Request, text: str = Form(""), campaign: str = Form(""), user: str = Depends(operator)):
        from dentrebair.engine import paste
        ert = engine_rt()
        try:
            cid = paste.read(runtime().db, ert.cfg, ert.budget, ert.llm, text=text, actor=user,
                             campaign_id=uid(campaign) if campaign else None)
        except paste.PasteError as exc:
            return upload_page(request, status=400, error=str(exc), text=text, pending=exc.campaign_id or campaign or None)
        return back(f"/engine/paste/{cid}")

    @app.get("/engine/paste/{cid}", response_class=HTMLResponse)
    def engine_paste_preview(request: Request, cid: str, user: str = Depends(operator)):
        from dentrebair.engine import paste
        p = paste.preview(runtime().db, uid(cid))
        if p is None:
            return back(f"/engine?campaign={uid(cid)}")
        return render(request, "engine_paste.html", p=p, cid=uid(cid), default_usd=engine_cfg().budgets.upload_company_usd,
                      error=None)

    @app.post("/engine/paste/{cid}/start", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    def engine_paste_start(request: Request, cid: str, name: str = Form(""), company_usd: Decimal = Form(...),
                           user: str = Depends(operator)):
        from dentrebair.engine import paste
        cid, db = uid(cid), runtime().db
        p = paste.preview(db, cid) or _404()
        if not Decimal("0.10") <= company_usd <= Decimal("2.00"):
            raise HTTPException(400, "the budget per company must be between $0.10 and $2.00")
        try:
            uploads.import_upload(db, engine_cfg(), filename=paste.FILENAME, data=p.campaign["config"]["paste"]["csv"].encode(),
                                  campaign_name=name, company_usd=company_usd, actor=user,
                                  campaign_id=cid)
        except (uploads.UploadError, KeyError) as exc:
            resp = render(request, "engine_paste.html", p=p, cid=cid, default_usd=company_usd,
                          error=str(exc) if isinstance(exc, uploads.UploadError) else "nothing was read from the text yet")
            resp.status_code = 400
            return resp
        into = db.one("SELECT config->>'merged_into' AS m FROM engine_research_campaigns WHERE id=%s", (cid,))["m"]
        return back(f"/engine?campaign={into or cid}&uploaded=1")

    @app.post("/engine/paste/{cid}/discard", dependencies=[Depends(csrf)])
    def engine_paste_discard(cid: str, user: str = Depends(operator)):
        from dentrebair.engine import paste
        paste.discard(runtime().db, uid(cid), user)
        return back("/engine/upload")

    @app.post("/engine/upload", dependencies=[Depends(csrf)], response_class=HTMLResponse)
    async def engine_upload(request: Request, file: UploadFile = File(...), name: str = Form(""),
                            company_usd: Decimal = Form(...), user: str = Depends(operator)):
        data = await read_upload(file)
        cfg = engine_cfg()
        if not Decimal("0.10") <= company_usd <= Decimal("2.00"):
            raise HTTPException(400, "the budget per company must be between $0.10 and $2.00")
        try:
            res = uploads.import_upload(runtime().db, cfg, filename=file.filename or "upload.xlsx", data=data, campaign_name=name,
                                        company_usd=company_usd, actor=user)
        except uploads.UploadError as exc:
            return upload_page(request, mode="file", status=400, default_usd=company_usd, error=str(exc), rejected=exc.rejected)
        return back(f"/engine?campaign={res.campaign_id}&uploaded=1")

    @app.get("/engine/upload-template.xlsx")
    def engine_upload_template(user: str = Depends(operator)):
        return Response(uploads.template_xlsx(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="dentrebair-companies-template.xlsx"'})

    @app.get("/engine/companies/{company_id}", response_class=HTMLResponse)
    def engine_company(request: Request, company_id: str, campaign: str, user: str = Depends(operator)):
        db = runtime().db
        cid, company_id = uid(campaign), uid(company_id)
        camp = db.one("SELECT * FROM engine_research_campaigns WHERE id=%s", (cid,)) or _404()
        found = board.statuses(db, cid, company_id)
        if not found:
            _404()
        s = found[0]
        others = db.all("SELECT ct.full_name, ct.role, ct.anchor, ct.profile_url, oc.contact_id, oc.fit, oc.closeness, oc.relevance, oc.is_buyer "
                        "FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                        "WHERE oc.opportunity_id=%s ORDER BY oc.is_buyer DESC, oc.closeness DESC NULLS LAST",
                        (s.opportunity["id"],)) if s.opportunity else []
        from dentrebair.engine.linkedin import misses
        from dentrebair.engine.uploads import STATUS_WORDS
        names = {str(c["id"]): c["full_name"] for c in s.contacts} | {str(p["contact_id"]): p["full_name"] for p in others}
        missed = misses(db, list(names))
        return render(request, "engine_company.html", s=s, camp=camp, cid=cid, people=others, worker=board.worker_status(db),
                      pain_words=STATUS_WORDS, misses=missed, miss_list=[(names[k], v) for k, v in missed.items()])

    @app.post("/engine/campaigns/{campaign_id}/next-batch", dependencies=[Depends(csrf)])
    def engine_next_batch(campaign_id: str, user: str = Depends(operator)):
        """D-071: the operator starts the list's next batch once the current one has its drafts ready."""
        from dentrebair.engine import uploads
        cid = uid(campaign_id)
        if not uploads.release_next(runtime().db, engine_cfg(), cid, actor=user):
            raise HTTPException(409, "the next companies can start once every company started so far has its drafts "
                                     "ready or was left out, and only while the list is running")
        return back(f"/engine?campaign={cid}")

    @app.post("/engine/campaigns/{campaign_id}/delete", dependencies=[Depends(csrf)])
    def engine_delete_list(campaign_id: str, user: str = Depends(operator)):
        """D-138: Delete list moves every company to Contacts (labelled sent or not sent); the list leaves Ranked
        opportunities, so the sheet can be uploaded again."""
        from dentrebair.engine import uploads
        try:
            done = uploads.move_to_contacts(runtime().db, uid(campaign_id), None, user)
        except uploads.UploadError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/contacts?moved={done['companies']}")

    @app.post("/engine/campaigns/{campaign_id}/companies/delete", dependencies=[Depends(csrf)])
    def engine_delete_companies(campaign_id: str, companies: list[str] = Form(default=[]), only: str = Form(""),
                                user: str = Depends(operator)):
        """D-138: Delete on the ticked companies, or one row's, moves them to Contacts; moving them all ends the list."""
        from dentrebair.engine import uploads
        cid = uid(campaign_id)
        ids = [uid(only)] if only else [uid(c) for c in companies]
        if not ids:
            raise HTTPException(400, "tick at least one company, or use the delete button on its row")
        try:
            done = uploads.move_to_contacts(runtime().db, cid, ids, user)
        except uploads.UploadError as exc:
            raise HTTPException(409, str(exc))
        return back(f"/contacts?moved={done['companies']}" if done["list_done"] else
                    f"/engine?campaign={cid}&moved={done['companies']}")

    @app.post("/engine/campaigns/{campaign_id}/run", dependencies=[Depends(csrf)])
    def engine_run(campaign_id: str, companies: list[str] = Form(default=[]), only: str = Form(""),
                   user: str = Depends(operator)):
        """D-078/D-081: Run on the list page, for the ticked companies or one row's button: a failed step is tried again,
        a company waiting for its batch starts, and the worker in this process runs at once."""
        from dentrebair.engine.tasks import retry
        from dentrebair.engine.uploads import release_companies
        db, cid = runtime().db, uid(campaign_id)
        ids = [uid(only)] if only else [uid(c) for c in companies]
        if not ids:
            raise HTTPException(400, "tick at least one company, or use the Run button on its row")
        start = []
        for s in board.statuses(db, cid, company_ids=ids):
            if s.runnable == "retry":
                for st in s.steps:
                    if st.retry_task:
                        retry(db, st.retry_task, user)
            elif s.runnable == "start":
                start.append(str(s.company["id"]))
        release_companies(db, cid, start, user)
        from dentrebair.cli import wake_worker
        wake_worker()
        return back(f"/engine?campaign={cid}&ran={len(ids)}")

    @app.post("/engine/campaigns/{campaign_id}/send", dependencies=[Depends(csrf)])
    async def engine_send_selected(campaign_id: str, request: Request, user: str = Depends(operator)):
        """D-131, D-135: Send selected on the list page. The click approves, for each ticked company with drafts ready,
        the versions on the list page when it was loaded (their content hashes; one changed since is refused) and
        records a batch. The LinkedIn request goes as on the draft page (one by one, D-133). Each email is sent by the
        worker (send_batches.run): one with no address yet is looked up first (Find email), then sent. The list page
        shows the batch's progress ring. Already-sent parts are skipped."""
        from urllib.parse import quote
        from dentrebair.api import presentable
        from dentrebair.engine import drafts as dr
        from dentrebair.engine import send_batches as sb
        from dentrebair.engine.linkedin_send import QUEUED, run_outreach
        from dentrebair.engine.plain_errors import plain
        from dentrebair.engine.sending import SendError
        db, cid = runtime().db, uid(campaign_id)
        form = await request.form()
        ids = [uid(c) for c in form.getlist("companies")][:200]
        channels = set(form.getlist("channels")) & {"linkedin", "email"}
        if not ids:
            raise HTTPException(400, "tick the companies to send to first")
        if not channels:
            raise HTTPException(400, "tick LinkedIn DM, Email or both")
        ack = form.get("jurisdiction_ack") == "1"           # D-140: one tick covers the "review" countries listed
        batch = sb.create(db, cid, list(channels), actor=user)
        added, earlier, refused, not_ready = 0, 0, 0, []
        rh = sender = None
        for s in board.statuses(db, cid, company_ids=ids):
            name = s.company["name"].split("|")[0].strip()
            d = s.draft
            if d is None:
                not_ready.append(f"{name} ({_not_ready(s)})")
                continue
            did, seen = str(d["id"]), str(form.get(f"seen_{s.company['id']}") or "")
            oid = str(s.opportunity["id"])
            item = lambda channel, outcome=None, detail=None: sb.add(db, batch, opportunity_id=oid, draft_id=did, company=name,
                                                                      channel=channel, outcome=outcome, detail=detail)
            if d["status"] == "rejected":
                item("email", "refused", "you rejected this draft")
                refused += 1
                continue
            if "linkedin" in channels:
                li = s.linkedin
                done_before = _linkedin_done(li)
                if li is None or li["route"] != "linkedin":
                    item("linkedin", "refused", "not on LinkedIn")
                    refused += 1
                elif done_before:
                    item("linkedin", "earlier", done_before)        # D-140: already processed: say what happened, redo nothing
                    earlier += 1
                else:
                    try:
                        dr.approve_seen(db, engine_cfg(), did, part="linkedin", seen=seen, actor=user)
                        if rh is None:
                            rh, sender = outreach_deps()
                        stats = run_outreach(db, engine_cfg(), rh, sender, actor=user, opportunity_id=oid)
                        after = db.one("SELECT state, waiting_for FROM engine_linkedin_outreach WHERE id=%s", (li["id"],))
                        if stats.get("skipped") or (after["state"] == "planned" and not (after["waiting_for"] or "").startswith(QUEUED)):
                            item("linkedin", "refused", presentable.prose(stats.get("skipped") or after["waiting_for"] or "not sent"))
                            refused += 1
                        else:
                            item("linkedin")
                            added += 1
                    except (dr.DraftError, SendError) as exc:
                        item("linkedin", "refused", plain(str(exc)).removeprefix("not sent: "))
                        refused += 1
            if "email" in channels:
                done_before = _email_done(db, d, batch)
                if done_before:
                    item("email", "earlier", done_before)
                    earlier += 1
                    continue
                try:
                    if email_waits_for_linkedin(db, d["opportunity_id"]):
                        send_email(did, seen=seen, ack=ack, user=user)   # approved now; it goes after LinkedIn's turn
                        item("email", "queued")
                    else:
                        dr.approve_seen(db, engine_cfg(), did, part="email", seen=seen, actor=user, find_later=True,
                                        jurisdiction_ack=ack)
                        item("email", None, None if d.get("recipient") else "finding the email address")
                    added += 1
                except (dr.DraftError, SendError) as exc:
                    item("email", "refused", plain(str(exc)).removeprefix("not sent: "))
                    refused += 1
        parts = [f"{added} sending" if added else "",
                 f"{earlier} already done earlier, nothing redone (each is listed below with what happened)" if earlier else "",
                 f"{refused} not sent (see the list below)" if refused else "",
                 (f"{len(not_ready)} have no drafts yet, so nothing was sent to them: " + ", ".join(not_ready)
                  + ". Press Run selected to start them now, then Send selected once their drafts are ready") if not_ready else ""]
        note = ". ".join(p for p in parts if p) or "Nothing to send"
        from dentrebair.cli import wake_worker
        wake_worker()
        return back(f"/engine?campaign={cid}&sent={quote(note[:900] + '.')}&refused={refused + len(not_ready)}")

    @app.get("/engine/campaigns/{campaign_id}/send-progress")
    def engine_send_progress(campaign_id: str, user: str = Depends(operator)):
        """D-135: the latest Send selected batch of the list, for its progress ring (polled while it is busy)."""
        from dentrebair.engine import send_batches as sb
        p = sb.progress(runtime().db, uid(campaign_id))
        return {"batch": None} if p is None else {"batch": {**p, "created_at": p["created_at"].isoformat()}}

    @app.post("/engine/campaigns/{campaign_id}/send-progress/dismiss", dependencies=[Depends(csrf)])
    def engine_send_progress_dismiss(campaign_id: str, batch: str = Form(...), user: str = Depends(operator)):
        from dentrebair.engine import send_batches as sb
        sb.dismiss(runtime().db, uid(batch))
        return back(f"/engine?campaign={uid(campaign_id)}")

    @app.post("/engine/campaigns/{campaign_id}/find-emails", dependencies=[Depends(csrf)])
    def engine_find_emails(campaign_id: str, user: str = Depends(operator)):
        """D-121: start FullEnrich's email search for everyone in the list known not to be on LinkedIn."""
        from urllib.parse import quote
        from dentrebair.engine.email_lookup import find_not_on_linkedin
        fe, cid = fullenrich(), uid(campaign_id)
        if fe is None or not engine_cfg().buyers.fullenrich.enabled:
            raise HTTPException(409, "FullEnrich is not set up on this server (FULLENRICH_API_KEY)")
        out = find_not_on_linkedin(runtime().db, engine_cfg(), fe, cid, actor=user)
        note = out.get("stopped") or out.get("error") or ""
        return back(f"/engine?campaign={cid}&emails={out.get('started', 0)}" + (f"&email_note={quote(note[:200])}" if note else ""))

    @app.post("/engine/campaigns/{campaign_id}/retry", dependencies=[Depends(csrf)])
    def engine_retry(campaign_id: str, company: str = Form(""), user: str = Depends(operator)):
        """Try again: a new task for each failed step of the list, or of one company (`company`)."""
        from dentrebair.engine.tasks import retry
        db, cid = runtime().db, uid(campaign_id)
        found = board.statuses(db, cid, company_ids=[uid(company)] if company else None)
        for s in found:
            for st in s.steps:
                if st.retry_task:
                    retry(db, st.retry_task, user)
        return back(f"/engine/companies/{uid(company)}?campaign={cid}" if company else f"/engine?campaign={cid}")

    @app.post("/engine/companies/{company_id}/identity", dependencies=[Depends(csrf)])
    def engine_company_identity(company_id: str, campaign: str = Form(...), decision: str = Form(...),
                                user: str = Depends(operator)):
        """D-070: the operator settles a 'may be the same business' flag: a different business is screened; the same
        one is left out (rejected as a duplicate)."""
        from dentrebair.engine import uploads
        from dentrebair.engine.screening import screen_if_ready
        from dentrebair.engine.states import audit
        db, company_id, cid = runtime().db, uid(company_id), uid(campaign)
        if decision not in ("different", "same"):
            raise HTTPException(400, "unknown decision")
        with db.tx() as c:
            co = c.execute("SELECT identity_status FROM engine_companies WHERE id=%s FOR UPDATE", (company_id,)).fetchone() or _404()
            if co["identity_status"] == "confirmed":
                raise HTTPException(409, "this company has already been settled")
            if decision == "different":
                c.execute("UPDATE engine_companies SET identity_status='confirmed', identity_note=COALESCE(identity_note || '; ', '') "
                          "|| 'operator: a different business', updated_at=now() WHERE id=%s", (company_id,))
            else:
                c.execute("UPDATE engine_companies SET identity_status='confirmed', state='rejected', termination_reason='duplicate', "
                          "identity_note=COALESCE(identity_note || '; ', '') || 'operator: the same business', updated_at=now() "
                          "WHERE id=%s", (company_id,))
            audit(c, user, "engine:identity_settled", "engine_company", company_id, {"decision": decision, "campaign_id": cid})
        if decision == "different" and uploads.released(db, cid, company_id):     # D-071: else its batch screens it
            screen_if_ready(db, cid, company_id)
        return back(f"/engine/companies/{company_id}?campaign={cid}")
