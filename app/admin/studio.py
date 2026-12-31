"""Studio — clients & projects (the CRM spine; proposals/contracts/invoices hang off projects)."""

import datetime as dt
import logging
import re
import shutil
from typing import Annotated
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import (
    audit,
    clients,
    config,
    db,
    gallery_mail,
    jobs,
    outreach,
    platekit,
    pricing,
    security,
    specialties,
    usage_vocab,
)
from ..redirects import redirect_local
from ..render import templates
from ..safe_path import path_within
from ..sales import inquiries, rules
from . import closeout, common, studio_context
from .lookups import PROJECT_STATUSES, get_client, get_project
from .project_context import (
    STAGE_LABELS,
    client_projects,
    gallery_activity,
    project_events,
    review_work,
    workspace,
)
from .studio_context import _studio_context

# Re-exported for tests that import the helper from this module.
_spark_series = studio_context._spark_series


def _today() -> dt.date:
    """Single source for the studio's wall-clock 'today' (localtime, the canonical
    studio clock). Financial date boundaries build their comparison from this and
    pass it as a bound param, so SQLite never derives its own UTC 'now' for a
    judgement that must follow the operator's wall clock. Monkeypatchable so the
    overdue financial boundary can be pinned deterministically in tests."""
    return dt.date.today()


log = logging.getLogger("mise.admin.studio")
router = APIRouter(prefix="/admin/studio", dependencies=[Depends(security.require_admin)])

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")


@router.get("/playbook", response_class=HTMLResponse)
def studio_playbook(request: Request):
    return templates.TemplateResponse(request, "admin/studio_playbook.html", {})


@router.get("/clients", response_class=HTMLResponse)
def studio_clients(request: Request):
    clients, client_portal_hints = common._clients_with_hints()
    return templates.TemplateResponse(
        request,
        "admin/studio_clients.html",
        {"clients": clients, "client_portal_hints": client_portal_hints},
    )


@router.get("", response_class=HTMLResponse)
def studio_home(request: Request):
    context = _studio_context(request)
    context["stranded"] = closeout.recovery()
    return templates.TemplateResponse(request, "admin/studio.html", context)


@router.get("/sales-review", response_class=HTMLResponse)
def review_sales(
    request: Request, q: str = Query("", max_length=200), stage: str = "", page: int = 1
):
    if stage and stage not in studio_context.SALES_ACTIONS:
        raise HTTPException(400, "Choose a sales stage.")
    q = q.strip()
    context = studio_context.sales_review_page(_today().isoformat(), q, stage, page)
    return templates.TemplateResponse(
        request,
        "admin/sales_review.html",
        {
            **context,
            "q": q,
            "stage": stage,
            "stages": {key: STAGE_LABELS[key] for key in studio_context.SALES_ACTIONS},
            "work": review_work([r["project"]["id"] for r in context["opportunities"]]),
        },
    )


@router.get("/activity", response_class=HTMLResponse)
def studio_activity(request: Request):
    return templates.TemplateResponse(
        request, "admin/studio_activity.html", _studio_context(request)
    )


@router.post("/clients")
def create_client(
    name: str = Form(...), company: str = Form(""), email: str = Form(""), phone: str = Form("")
):
    cid = db.run(
        "INSERT INTO clients (name, company, email, phone) VALUES (?,?,?,?)",
        (name.strip(), company.strip() or None, email.strip() or None, phone.strip() or None),
    )
    log.info("client %s created", cid)
    return RedirectResponse(f"/admin/studio/clients/{cid}", status_code=303)


def _redirect(return_to: str, default: str) -> RedirectResponse:
    """Honor a caller-supplied return_to (e.g. the Inbox passes its own URL so a
    triage action keeps Kevin in place) when it's a safe local admin path;
    otherwise fall back to the action's own destination. Same-origin only —
    rejects anything that isn't a plain /admin/… path."""
    target = return_to.replace("\\", "")
    if (
        not urlparse(target).netloc
        and not urlparse(target).scheme
        and target.startswith("/admin/")
        and not target.startswith("//")
        and "\r" not in target
        and "\n" not in target
    ):
        return RedirectResponse(target, status_code=303)
    return RedirectResponse(default, status_code=303)


@router.post("/inquiries/{inquiry_id}/unconvert")
def inquiry_unconvert(inquiry_id: int, return_to: str = Form("")):
    try:
        inquiries.unconvert_inquiry(inquiry_id)
    except rules.ActivityError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return _redirect(return_to, "/admin/studio")


@router.post("/inquiries/{inquiry_id}/dismiss")
def inquiry_dismiss(inquiry_id: int, return_to: str = Form("")):
    """Archive an unconverted inquiry — spam, test, or dead leads. Reversible:
    the row is kept and stamped dismissed_at, so it drops out of the active
    leads list and the home 'new inquiries' count but stays in the Inquiries
    table with an undo. Refuses once converted (that anchors a real
    client/project history)."""
    # Serialize the eligibility check with conversion, including when dismissal loses.
    with db.tx() as con:
        inq = con.execute("SELECT converted_at FROM inquiries WHERE id=?", (inquiry_id,)).fetchone()
        if not inq:
            raise HTTPException(status_code=404, detail="Not found")
        if inq["converted_at"] is not None:
            raise HTTPException(status_code=400, detail="converted inquiries cannot be dismissed")
        con.execute("UPDATE inquiries SET dismissed_at=datetime('now') WHERE id=?", (inquiry_id,))
        job_id = jobs.stage(con, "notion_sync_inquiry", {"inquiry_id": inquiry_id})
    jobs.dispatch([job_id])
    log.info("inquiry %s dismissed (archived)", inquiry_id)
    return _redirect(return_to, "/admin/studio")


@router.post("/inquiries/{inquiry_id}/undismiss")
def inquiry_undismiss(inquiry_id: int, return_to: str = Form("")):
    """Undo a dismiss — clears dismissed_at so the lead returns to the active
    pipeline."""
    db.get_or_404("SELECT id FROM inquiries WHERE id=?", (inquiry_id,))
    db.run("UPDATE inquiries SET dismissed_at=NULL WHERE id=?", (inquiry_id,))
    jobs.enqueue("notion_sync_inquiry", {"inquiry_id": inquiry_id})
    log.info("inquiry %s undismissed (restored)", inquiry_id)
    return _redirect(return_to, "/admin/studio")


def _convert_inquiry(
    request, inquiry_id: int, return_to: str, choice: str, review_key: str, *, quote: bool
):
    try:
        result = inquiries.convert_inquiry(
            inquiry_id, quote=quote, choice=choice, review_key=review_key
        )
    except rules.ActivityError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    if isinstance(result, inquiries.ClientReview):
        return templates.TemplateResponse(
            request,
            "admin/inquiry_client_review.html",
            {
                **result._asdict(),
                "action": "quote" if quote else "client",
                "return_to": return_to,
            },
        )
    if result.proposal_id:
        return _redirect(return_to, f"/admin/studio/proposals/{result.proposal_id}")
    if result.project_id:
        return _redirect(return_to, f"/admin/studio/projects/{result.project_id}")
    return _redirect(return_to, f"/admin/studio/clients/{result.client_id}")


@router.post("/inquiries/{inquiry_id}/client")
def inquiry_to_client(
    inquiry_id: int,
    request: Request,
    return_to: Annotated[str, Form()] = "",
    client_choice: Annotated[str, Form()] = "",
    review_key: Annotated[str, Form()] = "",
):
    return _convert_inquiry(request, inquiry_id, return_to, client_choice, review_key, quote=False)


@router.post("/inquiries/{inquiry_id}/quote")
def inquiry_to_quote(
    inquiry_id: int,
    request: Request,
    return_to: Annotated[str, Form()] = "",
    client_choice: Annotated[str, Form()] = "",
    review_key: Annotated[str, Form()] = "",
):
    """Open a draft seeded with the brief; line items and pricing stay manual."""
    return _convert_inquiry(request, inquiry_id, return_to, client_choice, review_key, quote=True)


@router.get("/clients/{client_id}", response_class=HTMLResponse)
def client_detail(request: Request, client_id: int):
    c = get_client(client_id)
    projects = client_projects(client_id)
    portal = db.one("SELECT * FROM portals WHERE client_id=?", (client_id,))
    galleries = db.all_(
        """SELECT g.id, g.title, g.published, g.slug,
                  (SELECT COUNT(*) FROM assets a WHERE a.gallery_id=g.id
                     AND a.status='ready') AS n_assets,
                  (SELECT COUNT(DISTINCT f.asset_id) FROM favorites f
                     JOIN assets a ON a.id=f.asset_id
                     WHERE a.gallery_id=g.id) AS n_favs
           FROM galleries g WHERE g.client_id=? ORDER BY g.created_at DESC""",
        (client_id,),
    )
    brand = db.all_(
        "SELECT * FROM brand_assets WHERE client_id=? ORDER BY created_at DESC", (client_id,)
    )
    brand_kits = db.all_(
        "SELECT * FROM brand_kits WHERE client_id=? ORDER BY id DESC", (client_id,)
    )
    parent = (
        db.one("SELECT id, name FROM clients WHERE id=?", (c["parent_id"],))
        if c["parent_id"]
        else None
    )
    # Candidate parents: every other client except this one's descendants
    # (picking a descendant would be a cycle — the route rejects it anyway).
    descendants = clients.descendant_ids(client_id)
    blocked = {client_id, *descendants}
    parent_choices = [
        r for r in db.all_("SELECT id, name FROM clients ORDER BY name") if r["id"] not in blocked
    ]
    # Read-only roster of the venues/regions under this client (group->venue
    # direction; the parent selector above covers venue->group). Top-down order
    # preserved from the descendant_ids helper.
    children = []
    if descendants:
        ph = ",".join("?" * len(descendants))
        rows = {
            r["id"]: r
            for r in db.all_(
                f"SELECT id, name, company FROM clients WHERE id IN ({ph})", descendants
            )
        }
        children = [rows[i] for i in descendants if i in rows]
    licenses = db.all_(
        """SELECT id, title, usage_tier, exclusivity, status, published, fee_cents,
                  starts_on, ends_on, perpetual,
                  CAST(julianday(ends_on) - julianday(date('now', 'localtime')) AS INTEGER) AS days_left
           FROM licenses WHERE holder_client_id=? AND deleted_at IS NULL
           ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END,
                    ends_on IS NULL, ends_on""",
        (client_id,),
    )
    # Reverse lookup: licenses that reach this client WITHOUT it holding them — a
    # group (holder_and_descendants) grant on an ancestor, or an explicit
    # 'specific' grant elsewhere that lists this client. Local import: licenses
    # imports studio.get_client at module load, so a top-level import here cycles.
    from . import licenses as licenses_mod

    covering = licenses_mod.licenses_covering(client_id)
    # Portal audit aggregates — totals across published galleries the client
    # can actually see + the on-disk crop cache (the social-crop ZIP source).
    totals = {
        "assets": sum(g["n_assets"] for g in galleries),
        "favs": sum(g["n_favs"] for g in galleries),
        "galleries_published": sum(1 for g in galleries if g["published"]),
        "brand_bytes": sum(b["bytes"] for b in brand),
    }
    crop_bytes = 0
    for g in galleries:
        crops_dir = config.MEDIA_DIR / str(g["id"]) / "crops"
        if crops_dir.exists():
            crop_bytes += sum(f.stat().st_size for f in crops_dir.rglob("*") if f.is_file())
    totals["crop_bytes"] = crop_bytes
    # Lifetime money rollup — invoiced (issued only, drafts excluded), paid is
    # the ground truth from actual payment events (R21), shoots delivered counts
    # projects that reached delivery.
    inv = db.one(
        """SELECT COALESCE(SUM(CASE WHEN status != 'draft' THEN total_cents END), 0) AS invoiced_cents,
                  COUNT(CASE WHEN status != 'draft' THEN 1 END) AS n_invoices
           FROM invoices
           WHERE project_id IN (SELECT id FROM projects WHERE client_id=?)""",
        (client_id,),
    )
    paid = db.one(
        """SELECT COALESCE(SUM(amount_cents), 0) AS paid_cents
           FROM payments
           WHERE invoice_id IN (
             SELECT i.id FROM invoices i JOIN projects p ON p.id=i.project_id
             WHERE p.client_id=?)""",
        (client_id,),
    )
    n_delivered = db.one(
        """SELECT COUNT(*) AS n FROM projects
           WHERE client_id=? AND status IN ('project_closed','archived')""",
        (client_id,),
    )["n"]
    money = {
        "invoiced_cents": inv["invoiced_cents"],
        "paid_cents": paid["paid_cents"],
        "outstanding_cents": max(inv["invoiced_cents"] - paid["paid_cents"], 0),
        "n_invoices": inv["n_invoices"],
        "n_delivered": n_delivered,
    }
    platekit_packs = platekit.packs_for_client(c)
    # Cross-session activity feed — the same per-doc events the project page
    # shows, but spanning every session this client has, newest first. Pure-read
    # narration of state already stored (reuses _build_timeline); no new state,
    # so nothing writes to the Notion Activity Log.
    proj_ids = [p["id"] for p in projects]
    timeline = []
    if proj_ids:
        ph = ",".join("?" * len(proj_ids))
        c_proposals = db.all_(f"SELECT * FROM proposals WHERE project_id IN ({ph})", proj_ids)
        c_contracts = db.all_(f"SELECT * FROM contracts WHERE project_id IN ({ph})", proj_ids)
        c_invoices = db.all_(f"SELECT * FROM invoices WHERE project_id IN ({ph})", proj_ids)
        c_emails = db.all_(f"SELECT * FROM emails_log WHERE project_id IN ({ph})", proj_ids)
        c_payments = db.all_(
            "SELECT pm.*, i.project_id FROM payments pm JOIN invoices i ON i.id=pm.invoice_id "
            f"WHERE i.project_id IN ({ph})",
            proj_ids,
        )
        timeline = _build_timeline(c_proposals, c_contracts, c_invoices, c_payments, c_emails)[:40]
    return templates.TemplateResponse(
        request,
        "admin/client.html",
        {
            "c": c,
            "projects": projects,
            "portal": portal,
            "timeline": timeline,
            "activity_titles": {p["id"]: p["title"] for p in projects},
            "galleries": galleries,
            "brand": brand,
            "brand_kits": brand_kits,
            "parent": parent,
            "parent_choices": parent_choices,
            "children": children,
            "licenses": licenses,
            "covering": covering,
            "totals": totals,
            "money": money,
            "platekit": platekit_packs,
            "submission_id": _project_form_id(c),
            "blockers": _client_blockers(client_id),
            "outreach": outreach.read_index(_today().isoformat())["clients"].get(client_id),
            "prospect_sources": db.all_(
                "SELECT h.prospect_id,h.project_id,p.business,j.title AS project_title "
                "FROM prospect_handoffs h JOIN prospects p ON p.id=h.prospect_id "
                "JOIN projects j ON j.id=h.project_id WHERE h.client_id=? ORDER BY h.created_at DESC",
                (client_id,),
            ),
            "markets": pricing.MARKETS,
            "base_url": config.BASE_URL,
        },
    )


def _client_blockers(client_id: int) -> list[str]:
    """Reasons NOT to silently delete a client — surface as friendly copy so
    Kevin can choose to force-delete with eyes open."""
    blockers: list[str] = []

    def n(sql, *p):
        return db.one(sql, p)["n"]

    n_kids = n("SELECT COUNT(*) AS n FROM clients WHERE parent_id=?", client_id)
    if n_kids:
        blockers.append(
            f"{n_kids} child client{'s' if n_kids != 1 else ''} (reparent or detach first)"
        )
    n_gal = n("SELECT COUNT(*) AS n FROM galleries WHERE client_id=?", client_id)
    if n_gal:
        blockers.append(f"{n_gal} linked galler{'ies' if n_gal != 1 else 'y'}")
    n_proj = n("SELECT COUNT(*) AS n FROM projects WHERE client_id=?", client_id)
    if n_proj:
        blockers.append(f"{n_proj} project{'s' if n_proj != 1 else ''}")
    n_sources = n("SELECT COUNT(*) AS n FROM prospect_handoffs WHERE client_id=?", client_id)
    if n_sources:
        blockers.append(
            f"{n_sources} prospect handoff(s) with retained history (deletion unavailable)"
        )
    n_brand = n("SELECT COUNT(*) AS n FROM brand_assets WHERE client_id=?", client_id)
    if n_brand:
        blockers.append(f"{n_brand} brand asset{'s' if n_brand != 1 else ''}")
    n_lic = n(
        """SELECT COUNT(*) AS n FROM licenses
                 WHERE holder_client_id=? AND deleted_at IS NULL""",
        client_id,
    )
    if n_lic:
        blockers.append(f"{n_lic} license{'s' if n_lic != 1 else ''}")
    portal = db.one("SELECT visits FROM portals WHERE client_id=?", (client_id,))
    if portal and portal["visits"]:
        blockers.append(
            f"portal with {portal['visits']} visit{'s' if portal['visits'] != 1 else ''}"
        )
    n_fav = n(
        """SELECT COUNT(*) AS n FROM favorites f
                 JOIN assets a ON a.id=f.asset_id
                 JOIN galleries g ON g.id=a.gallery_id
                 WHERE g.client_id=?""",
        client_id,
    )
    if n_fav:
        blockers.append(f"{n_fav} favorite{'s' if n_fav != 1 else ''} across their galleries")
    return blockers


@router.post("/clients/{client_id}/delete")
def delete_client(client_id: int, force: bool = Form(False)):
    # Children are a HARD blocker: force cannot bypass it, and the DB's
    # ON DELETE RESTRICT would reject the delete anyway. Tree restructuring
    # happens only through the set-parent control, never as a delete side-effect.
    # Serialize against a handoff linking this client. Refuse before unlinking
    # galleries or removing files; a raced FK refusal must not partially delete.
    with db.tx() as con:
        if not con.execute("SELECT 1 FROM clients WHERE id=?", (client_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Not found")
        n_kids = con.execute(
            "SELECT COUNT(*) AS n FROM clients WHERE parent_id=?", (client_id,)
        ).fetchone()["n"]
        if n_kids:
            raise HTTPException(
                status_code=400,
                detail=f"client still has {n_kids} child client"
                f"{'s' if n_kids != 1 else ''}; reparent or detach "
                "them first (force cannot override this).",
            )
        if con.execute(
            "SELECT 1 FROM prospect_handoffs WHERE client_id=?", (client_id,)
        ).fetchone():
            raise HTTPException(
                status_code=400,
                detail="Client has retained prospect handoff history; force cannot delete it.",
            )
        blockers = _client_blockers(client_id)
        if blockers and not force:
            raise HTTPException(
                status_code=400,
                detail="client still has "
                + ", ".join(blockers)
                + ". Re-submit with force=1 to delete anyway.",
            )
        con.execute("UPDATE galleries SET client_id=NULL WHERE client_id=?", (client_id,))
        con.execute("DELETE FROM clients WHERE id=?", (client_id,))
        # Galleries survive as unowned; only brand DB rows cascade. Delete files
        # after the SQL deletion passes its constraints, but while the write lock
        # still prevents a new client reusing this integer ID and its directory.
        brand_dir = path_within(config.BRAND_DIR, str(client_id))
        if brand_dir.exists():
            shutil.rmtree(brand_dir, ignore_errors=True)
    log.info("client %s deleted (force=%s, blockers=%d)", client_id, force, len(blockers))
    return RedirectResponse("/admin/studio", status_code=303)


@router.post("/clients/{client_id}")
def update_client(
    client_id: int,
    name: str = Form(...),
    company: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    notes: str = Form(""),
    usage_rights: str = Form(""),
    market: str = Form(pricing.DEFAULT_MARKET),
    platekit_slug: str = Form(""),
):
    get_client(client_id)
    # The market drives which base rate card the license-fee suggestion reads;
    # reject anything outside the live vocabulary rather than store a value that
    # would silently fall back to Asheville at suggest time.
    if market not in pricing.MARKETS:
        raise HTTPException(status_code=400, detail=f"unknown market {market!r}")
    db.run(
        """UPDATE clients SET name=?, company=?, email=?, phone=?, notes=?,
              usage_rights=?, market=?, platekit_slug=? WHERE id=?""",
        (
            name.strip(),
            company.strip() or None,
            email.strip() or None,
            phone.strip() or None,
            notes.strip() or None,
            usage_rights.strip() or None,
            market,
            platekit.normalize_slug(platekit_slug) or None,
            client_id,
        ),
    )
    return redirect_local(f"/admin/studio/clients/{client_id}")


@router.post("/clients/{client_id}/parent")
def set_parent(client_id: int, parent_id: str = Form("")):
    """Set (or clear) a client's parent. Two cycle guards: A->A is rejected
    here (and by the DB CHECK as a backstop); A->B->A is rejected by checking
    the proposed parent against this client's descendants before the UPDATE."""
    get_client(client_id)
    pid = parent_id.strip()
    if not pid:
        db.run("UPDATE clients SET parent_id=NULL WHERE id=?", (client_id,))
        return redirect_local(f"/admin/studio/clients/{client_id}")
    new_parent = int(pid)
    if new_parent == client_id:
        raise HTTPException(status_code=422, detail="a client cannot be its own parent")
    if not db.one("SELECT id FROM clients WHERE id=?", (new_parent,)):
        raise HTTPException(status_code=404, detail="parent client not found")
    if new_parent in clients.descendant_ids(client_id):
        raise HTTPException(
            status_code=422,
            detail="that client is below this one in the tree — "
            "setting it as parent would create a cycle",
        )
    db.run("UPDATE clients SET parent_id=? WHERE id=?", (new_parent, client_id))
    return redirect_local(f"/admin/studio/clients/{client_id}")


# ── Portal (Phase 2) ───────────────────────────────────────────────────────


def _backfill_crops(client_id: int) -> int:
    """Queue social crops for every favorited, ready photo in the client's galleries
    (handler is idempotent, so re-queuing existing crops is a cheap no-op)."""
    rows = db.all_(
        """SELECT DISTINCT f.asset_id FROM favorites f
                      JOIN assets a ON a.id=f.asset_id
                      JOIN galleries g ON g.id=a.gallery_id
                      WHERE g.client_id=? AND a.kind='photo' AND a.status='ready'""",
        (client_id,),
    )
    for r in rows:
        jobs.enqueue("social_crops", {"asset_id": r["asset_id"]})
    return len(rows)


@router.post("/clients/{client_id}/portal")
def create_portal(client_id: int):
    get_client(client_id)
    if db.one("SELECT id FROM portals WHERE client_id=?", (client_id,)):
        raise HTTPException(status_code=400, detail="portal already exists")
    db.run(
        "INSERT INTO portals (client_id, slug, pin) VALUES (?,?,?)",
        (client_id, security.new_slug(), security.new_pin()),
    )
    n = _backfill_crops(client_id)
    log.info("portal created for client %s (%d crop jobs queued)", client_id, n)
    return redirect_local(f"/admin/studio/clients/{client_id}")


@router.post("/clients/{client_id}/portal/publish")
def toggle_portal(client_id: int, published: bool = Form(False)):
    p = db.get_or_404("SELECT id FROM portals WHERE client_id=?", (client_id,))
    db.run("UPDATE portals SET published=? WHERE id=?", (1 if published else 0, p["id"]))
    if published:
        _backfill_crops(client_id)
    return redirect_local(f"/admin/studio/clients/{client_id}")


def _project_form_id(c):
    # Bind this form to the selected client, including changes of identity
    # between tabs. Do not create a draft or a receipt on a GET.
    return security.sign(f"new-project:{_client_key(c)}:{security.new_slug(32)}")


def _client_key(c):
    return rules.command_digest({key: c[key] for key in ("id", "name", "email", "created_at")})


@router.get("/clients/{client_id}/projects/new", response_class=HTMLResponse)
def new_project(request: Request, client_id: int):
    c = get_client(client_id)
    active = client_projects(client_id, active_only=True)
    return templates.TemplateResponse(
        request,
        "admin/new_project.html",
        {
            "c": c,
            "active": active,
            "submission_id": _project_form_id(c),
        },
    )


def _insert_project(con, client_id, title):
    if not title:
        raise HTTPException(422, "Enter a project title.")
    return con.execute(
        "INSERT INTO projects (client_id,title) VALUES (?,?)", (client_id, title)
    ).lastrowid


@router.post("/clients/{client_id}/projects/new")
def submit_project(
    client_id: int, title: str = Form(..., max_length=240), submission_id: str = Form(...)
):
    title = title.strip()
    digest = rules.command_digest(dict(client_id=client_id, title=title))
    with db.tx() as con:
        c = con.execute("SELECT * FROM clients WHERE id=?", (client_id,)).fetchone()
        if not c:
            raise HTTPException(404, "Client no longer available.")
        value = security.unsign(submission_id)
        if not isinstance(value, str) or not value.startswith(f"new-project:{_client_key(c)}:"):
            raise HTTPException(409, "Client changed or form expired. Review the client again.")
        receipt = con.execute(
            "SELECT * FROM project_submissions WHERE submission_id=?", (submission_id,)
        ).fetchone()
        if receipt:
            pid = receipt["project_id"]
            if (
                receipt["input_digest"] != digest
                or not con.execute(
                    "SELECT 1 FROM projects WHERE id=? AND client_id=?", (pid, client_id)
                ).fetchone()
            ):
                raise HTTPException(
                    409, "This form was used. Review the client before starting another project."
                )
        else:
            pid = _insert_project(con, client_id, title)
            con.execute(
                """INSERT INTO project_submissions(submission_id,input_digest,project_id)
                           VALUES (?,?,?)""",
                (submission_id, digest, pid),
            )
            audit.log(con, "project", pid, "create_project", diff={"client_id": client_id})
    return RedirectResponse(f"/admin/studio/projects/{pid}?setup=1", status_code=303)


@router.post("/clients/{client_id}/projects")
def create_project(client_id: int, title: str = Form(...)):
    # Keep the original title-only endpoint for existing integrations.
    get_client(client_id)
    with db.tx() as con:
        pid = _insert_project(con, client_id, title.strip())
    log.info("project %s created for client %s", pid, client_id)
    return RedirectResponse(f"/admin/studio/projects/{pid}", status_code=303)


def _delivery_check(p) -> dict | None:
    """Read-only delivery-workbench state for the focused project (Screening
    Room 3h): the linked gallery's readiness at a glance — frames processed,
    encodes still running (files + social cuts), client link, PIN + expiry.
    Shared by project_detail and the self-updating fragment below."""
    if not p["gallery_id"]:
        return None
    g = db.one(
        """SELECT g.* FROM galleries g WHERE g.id=?
           AND (g.client_id IS NULL OR g.client_id=?)
           AND (g.project_id IS NULL OR g.project_id=?)
           AND NOT EXISTS(SELECT 1 FROM projects x WHERE x.gallery_id=g.id AND x.id<>?)""",
        (p["gallery_id"], p["client_id"], p["id"], p["id"]),
    )
    if not g:
        return None
    counts = db.one(
        """SELECT COUNT(*) AS total, COALESCE(SUM(status='ready'), 0) AS ready,
                  COALESCE(SUM(status='failed'), 0) AS failed,
                  COALESCE(SUM(kind='video'), 0) AS films
           FROM assets WHERE gallery_id=?""",
        (g["id"],),
    )
    pending_r = db.one(
        """SELECT COUNT(*) AS n FROM asset_renditions r
           JOIN assets a ON a.id = r.asset_id
           WHERE a.gallery_id=? AND r.status='pending'""",
        (g["id"],),
    )["n"]
    total, ready = counts["total"] or 0, counts["ready"] or 0
    failed = counts["failed"] or 0
    return {
        "gallery": g,
        "total": total,
        "ready": ready,
        "failed": failed,
        "films": counts["films"] or 0,
        "pct": round(ready * 100 / total) if total else 0,
        # Only encodes that can still finish count as running — a failed asset
        # stays failed until it's retried from the bench, so it must not keep
        # the fragment polling forever. (Failed renditions likewise: only
        # 'pending' rows are counted at all.)
        "processing": max(total - ready - failed, 0) + pending_r,
        "pending_renditions": pending_r,
        "client_linked": bool(g["client_id"]),
        "sections": db.one("SELECT COUNT(*) AS n FROM sections WHERE gallery_id=?", (g["id"],))[
            "n"
        ],
        "cover": bool(g["cover_asset_id"]),
    }


def _project_stock_chip(job: dict) -> str:
    """Use the same confirmed appointment as the workspace, or the last one."""
    booking = job["visits"][0] if job["visits"] else job["previous"]
    if not booking:
        return ""
    key = booking["slug"].partition("-")[0]
    if key not in specialties.SPECIALTIES:
        return ""
    m = specialties.SPECIALTIES[key]
    return f"{m['stock']} — {m['screen_name']}"


@router.get("/projects/{project_id}/delivery-check", response_class=HTMLResponse)
def project_delivery_check(request: Request, project_id: int):
    """Self-updating delivery workbench fragment — hx-get polled every ~8s
    while the linked gallery still has encodes running. Script-free."""
    p = get_project(project_id)
    return templates.TemplateResponse(
        request,
        "admin/_delivery_check.html",
        {"p": p, "d": _delivery_check(p), "base_url": config.BASE_URL},
    )


@router.get("/projects/{project_id}", response_class=HTMLResponse)
def project_detail(request: Request, project_id: int):
    p = get_project(project_id)
    proposals = db.all_(
        "SELECT * FROM proposals WHERE project_id=? ORDER BY created_at DESC", (project_id,)
    )
    contracts = db.all_(
        "SELECT * FROM contracts WHERE project_id=? ORDER BY created_at DESC", (project_id,)
    )
    invoices = db.all_(
        "SELECT * FROM invoices WHERE project_id=? ORDER BY created_at DESC", (project_id,)
    )
    emails = db.all_(
        "SELECT * FROM emails_log WHERE project_id=? ORDER BY created_at DESC", (project_id,)
    )
    history = gallery_mail.workspace(p)
    galleries = [
        g
        for g in db.all_("SELECT id, title FROM galleries ORDER BY created_at DESC")
        if g["id"] not in history["disputed"]
    ]
    plans = db.all_(
        "SELECT id, title, total_cents, anchor_day, active, last_run_period "
        "FROM recurring_plans WHERE project_id=? AND deleted_at IS NULL "
        "ORDER BY created_at DESC",
        (project_id,),
    )
    # Domain F shot list (inline query, not a shotlist import — keeps studio.py
    # free of the shotlist->studio dependency direction).
    shots = db.all_(
        "SELECT * FROM shot_list WHERE project_id=? AND deleted_at IS NULL ORDER BY sort_order, id",
        (project_id,),
    )
    payments = db.all_(
        """SELECT pm.*, i.project_id FROM payments pm
                          JOIN invoices i ON i.id=pm.invoice_id
                          WHERE i.project_id=? ORDER BY pm.created_at DESC""",
        (project_id,),
    )
    sources = db.all_(
        "SELECT h.*,pr.business,t.id AS pending_task_id,t.title AS pending_title,t.due_date AS pending_due "
        "FROM prospect_handoffs h JOIN prospects pr ON pr.id=h.prospect_id "
        "LEFT JOIN tasks t ON t.prospect_id=h.prospect_id AND t.done=0 AND t.canceled_at IS NULL "
        "WHERE h.project_id=? AND h.client_id=? ORDER BY h.created_at DESC,h.prospect_id",
        (project_id, p["client_id"]),
    )
    gallery_events, other_emails = gallery_activity(history, emails)
    timeline = _build_timeline(
        proposals,
        contracts,
        invoices,
        payments,
        other_emails,
        extra=project_events(p, sources) + gallery_events,
    )
    # Testimonial requests raised for this project, with the published state of
    # any quote the client has submitted (so the admin sees pending vs. live).
    testimonial_reqs = db.all_(
        """SELECT tr.*, t.published AS t_published
           FROM testimonial_requests tr
           LEFT JOIN testimonials t ON t.id=tr.testimonial_id
           WHERE tr.project_id=? ORDER BY tr.created_at DESC""",
        (project_id,),
    )
    today = _today().isoformat()
    delivery = _delivery_check(p)
    job = workspace(p, today, delivery)
    return templates.TemplateResponse(
        request,
        "admin/project.html",
        {
            "p": p,
            "proposals": proposals,
            "contracts": contracts,
            "invoices": invoices,
            "emails": emails,
            "galleries": galleries,
            "plans": plans,
            "shots": shots,
            "timeline": timeline,
            "testimonial_reqs": testimonial_reqs,
            "shot_categories": usage_vocab.SHOT_CATEGORIES,
            "shot_priorities": usage_vocab.SHOT_PRIORITIES,
            "statuses": PROJECT_STATUSES,
            "base_url": config.BASE_URL,
            "payments": payments,
            "delivery": delivery,
            "gallery_history": history,
            "workspace": job,
            "stock_chip": _project_stock_chip(job),
            "outreach": outreach.read_index(today)["clients"].get(p["client_id"]),
            "prospect_sources": sources,
            "stage_label": STAGE_LABELS,
        },
    )


def _build_timeline(proposals, contracts, invoices, payments, emails, *, extra=()):
    """Aggregate doc-status timestamps + payments + email sends into one
    reverse-chronological feed. Read-only narration of state already stored on
    the rows — no new state, no automation."""
    ev = list(extra)

    def add(row, field, kind, text):
        if ts := row[field]:
            ev.append({"ts": ts, "kind": kind, "text": text, "project_id": row["project_id"]})

    for d in proposals:
        add(d, "created_at", "proposal", f"Proposal “{d['title']}” drafted")
        add(d, "sent_at", "proposal", f"Proposal “{d['title']}” sent")
        add(d, "viewed_at", "proposal", f"Proposal “{d['title']}” viewed by client")
        add(d, "accepted_at", "proposal", f"Proposal “{d['title']}” accepted")
    for d in contracts:
        add(d, "created_at", "contract", f"Contract “{d['title']}” drafted")
        add(d, "sent_at", "contract", f"Contract “{d['title']}” sent")
        add(d, "viewed_at", "contract", f"Contract “{d['title']}” viewed by client")
        add(
            d,
            "signed_at",
            "contract",
            f"Contract “{d['title']}” signed by {d['signer_name'] or 'client'}",
        )
    for d in invoices:
        add(d, "created_at", "invoice", f"Invoice “{d['title']}” drafted")
        add(d, "sent_at", "invoice", f"Invoice “{d['title']}” sent")
        add(d, "viewed_at", "invoice", f"Invoice “{d['title']}” viewed by client")
        add(d, "paid_at", "invoice", f"Invoice “{d['title']}” paid in full")
    for d in payments:
        add(
            d,
            "created_at",
            "payment",
            f"Payment received · ${d['amount_cents'] / 100:.2f} ({d['kind']})",
        )
    for d in emails:
        add(
            d,
            "created_at",
            "email",
            f"Email sent · {d['doc_kind']} “{d['subject']}” to {d['to_email']}",
        )

    ev.sort(key=lambda e: e["ts"], reverse=True)
    return ev


@router.post("/projects/{project_id}/workspace/publish")
def publish_workspace(project_id: int):
    p = get_project(project_id)
    slug = p["workspace_slug"] or security.new_slug()
    pin = p["workspace_pin"] or security.new_pin()
    db.run(
        """UPDATE projects SET workspace_slug=?, workspace_pin=?,
              workspace_published=1 WHERE id=?""",
        (slug, pin, project_id),
    )
    log.info("workspace published for project %s", project_id)
    return redirect_local(f"/admin/studio/projects/{project_id}")


@router.post("/projects/{project_id}/workspace/unpublish")
def unpublish_workspace(project_id: int):
    get_project(project_id)
    # Keep the slug/PIN so re-publishing reuses the same link; just close it.
    db.run("UPDATE projects SET workspace_published=0 WHERE id=?", (project_id,))
    log.info("workspace unpublished for project %s", project_id)
    return redirect_local(f"/admin/studio/projects/{project_id}")


# ── Testimonials ──────────────────────────────────────────────────────────


@router.get("/testimonials", response_class=HTMLResponse)
def testimonials_list(request: Request):
    rows = db.all_("""SELECT t.*, g.title AS gallery_title, g.slug AS gallery_slug,
                             EXISTS(SELECT 1 FROM testimonial_requests tr
                                    WHERE tr.testimonial_id=t.id) AS from_client
                      FROM testimonials t
                      LEFT JOIN galleries g ON g.id=t.gallery_id
                      ORDER BY t.position, t.id DESC""")
    galleries = db.all_("SELECT id, title FROM galleries ORDER BY created_at DESC")
    return templates.TemplateResponse(
        request,
        "admin/testimonials.html",
        {"testimonials": rows, "galleries": galleries, "base_url": config.BASE_URL},
    )


@router.post("/testimonials")
def create_testimonial(
    quote: str = Form(...),
    attribution_name: str = Form(...),
    business: str = Form(""),
    gallery_id: int | None = Form(None),
    position: int = Form(0),
    published: bool = Form(False),
):
    if not (quote.strip() and attribution_name.strip()):
        raise HTTPException(status_code=400, detail="quote and name required")
    tid = db.run(
        """INSERT INTO testimonials (quote, attribution_name, business,
                                              gallery_id, position, published)
                    VALUES (?,?,?,?,?,?)""",
        (
            quote.strip(),
            attribution_name.strip(),
            business.strip() or None,
            gallery_id,
            position,
            1 if published else 0,
        ),
    )
    log.info("testimonial %s created", tid)
    return RedirectResponse("/admin/studio/testimonials", status_code=303)


@router.post("/testimonials/{tid}")
def update_testimonial(
    tid: int,
    quote: str = Form(...),
    attribution_name: str = Form(...),
    business: str = Form(""),
    gallery_id: int | None = Form(None),
    position: int = Form(0),
    published: bool = Form(False),
):
    db.get_or_404("SELECT id FROM testimonials WHERE id=?", (tid,))
    db.run(
        """UPDATE testimonials SET quote=?, attribution_name=?, business=?,
              gallery_id=?, position=?, published=? WHERE id=?""",
        (
            quote.strip(),
            attribution_name.strip(),
            business.strip() or None,
            gallery_id,
            position,
            1 if published else 0,
            tid,
        ),
    )
    return RedirectResponse("/admin/studio/testimonials", status_code=303)


@router.post("/testimonials/{tid}/delete")
def delete_testimonial(tid: int):
    db.run("DELETE FROM testimonials WHERE id=?", (tid,))
    return RedirectResponse("/admin/studio/testimonials", status_code=303)


@router.post("/projects/{project_id}/testimonial-request")
def request_testimonial(project_id: int, gallery_id: int | None = Form(None)):
    """Raise a tokened /t/{slug} link for the client to write their own
    testimonial. Manual send (matches the email doctrine) — the project page
    shows the link to copy. The submitted quote lands unpublished for review."""
    p = get_project(project_id)
    tid = db.run(
        """INSERT INTO testimonial_requests
                      (slug, client_id, project_id, gallery_id)
                    VALUES (?,?,?,?)""",
        (security.new_slug(), p["client_id"], project_id, gallery_id),
    )
    log.info("testimonial request %s raised for project %s", tid, project_id)
    return redirect_local(f"/admin/studio/projects/{project_id}")


def _review_redirect(request, pid, status):
    url = f"/admin/studio/projects/{pid}/closeout?status={status}"
    if request.headers.get("hx-request") == "true":
        return HTMLResponse(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _review(con, p, status):
    return closeout.review(con, p, status, con.execute("SELECT datetime('now')").fetchone()[0])


@router.get("/projects/{project_id}/closeout", response_class=HTMLResponse)
def review_closeout(request: Request, project_id: int, status: str = "project_closed"):
    with db.tx() as con:
        p = closeout.project(con, project_id)
        context = _review(con, p, status)
    return templates.TemplateResponse(request, "admin/closeout.html", context)


@router.post("/projects/{project_id}/closeout")
def confirm_closeout(
    request: Request,
    project_id: int,
    status: str = Form(...),
    review_key: str = Form(""),
    ack: str = Form(""),
):
    with db.tx() as con:
        p = closeout.project(con, project_id)
        context = _review(con, p, status)
        if (
            status != p["status"]
            and review_key == context["key"]
            and not context["blocked"]
            and (not context["warnings"] or ack == "yes")
        ):
            con.execute(
                "UPDATE projects SET status=?,stage_changed_at=datetime('now') WHERE id=?",
                (status, project_id),
            )
            _audit_stage_move(con, project_id, p["status"], status)
            closeout.pause(con, project_id)
            return RedirectResponse(f"/admin/studio/projects/{project_id}", status_code=303)
    context["stale"] = True
    return templates.TemplateResponse(request, "admin/closeout.html", context, status_code=409)


@router.post("/projects/{project_id}")
def update_project(
    request: Request,
    project_id: int,
    title: str = Form(...),
    status: str = Form(...),
    notes: str = Form(""),
    gallery_id: int | None = Form(None),
    notion_page_id: str = Form(""),
    shoot_date: str = Form(""),
    edit_key: str = Form(""),
):
    if status not in PROJECT_STATUSES:
        raise HTTPException(status_code=400, detail="bad status")
    with db.tx() as con:
        current = closeout.project(con, project_id)
        old_status = current["status"]
        if edit_key and edit_key != rules.command_digest(dict(current)):
            raise HTTPException(
                409, "Project changed. Return to your edits and review the project again."
            )
        if status in closeout.DESTINATIONS and old_status != status:
            edits = dict(
                title=title.strip(),
                notes=notes.strip() or None,
                gallery_id=gallery_id,
                notion_page_id=notion_page_id.strip() or None,
                shoot_date=shoot_date.strip() or None,
            )
            if any((current[k] or None) != v for k, v in edits.items()):
                context = _review(con, current, status)
                context["edits"] = edits
                context["edit_key"] = rules.command_digest(dict(current))
                context["galleries"] = con.execute(
                    "SELECT id,title FROM galleries ORDER BY created_at DESC"
                ).fetchall()
                return templates.TemplateResponse(
                    request, "admin/closeout.html", context, status_code=409
                )
            return _review_redirect(request, project_id, status)
        _gate_retainer_paid(con, project_id, old_status, status)
        con.execute(
            """UPDATE projects SET title=?, status=?, notes=?, gallery_id=?,
                  notion_page_id=?, shoot_date=?,
                  stage_changed_at=CASE WHEN status=? THEN stage_changed_at
                                        ELSE datetime('now') END
                  WHERE id=?""",
            (
                title.strip(),
                status,
                notes.strip() or None,
                gallery_id,
                notion_page_id.strip() or None,
                shoot_date.strip() or None,
                status,
                project_id,
            ),
        )
        _audit_stage_move(con, project_id, old_status, status)
    return redirect_local(f"/admin/studio/projects/{project_id}")


def _gate_retainer_paid(con, project_id: int, old: str, new: str) -> None:
    """Payment is the gate into retainer_paid (migration 031's rule, and what
    pay.py does when money lands). A hand move into it — drag or full form —
    is refused unless an invoice on the project is already deposit_paid or
    paid, so `booked_value` can't count money that never arrived. Runs on the
    caller's BEGIN IMMEDIATE transaction, so the check and the write can't race
    a webhook. Re-saving a project already in retainer_paid is not a move."""
    if new != "retainer_paid" or old == "retainer_paid":
        return
    paid = con.execute(
        "SELECT 1 FROM invoices WHERE project_id=? AND status IN ('deposit_paid','paid') LIMIT 1",
        (project_id,),
    ).fetchone()
    if not paid:
        raise HTTPException(
            status_code=409,
            detail="Retainer Paid needs a recorded deposit or payment on this project",
        )


def _audit_stage_move(con, project_id: int, old: str, new: str) -> None:
    """One audit_log row per real stage change, on the caller's transaction, so
    the pipeline keeps its history (stage_changed_at only remembers the last
    move). Shared by the full project form and the board's quick-move."""
    if old != new:
        audit.log(con, "project", project_id, "stage_move", diff={"status": [old, new]})


@router.get("/projects/{project_id}/peek", response_class=HTMLResponse)
def project_peek(request: Request, project_id: int):
    """Board quick-look, loaded when a card's peek opens: contact links, when
    the client last acted, the next step, and a one-field stage move that posts
    to move_project_status exactly like a drag. Read-only itself."""
    p = db.get_or_404(
        studio_context._LAST_CLIENT_TOUCH
        + """SELECT p.id, p.title, p.status, c.name AS client_name, c.company,
                    c.email AS client_email, c.phone AS client_phone,
                    lt.ts AS last_client_touch_at,
                    CAST(julianday('now') - julianday(lt.ts) AS INTEGER) AS days_quiet,
                    (SELECT q.id FROM inquiries q WHERE q.converted_project_id=p.id
                       ORDER BY q.created_at DESC LIMIT 1) AS inquiry_id
             FROM projects p JOIN clients c ON c.id=p.client_id
             LEFT JOIN last_touch lt ON lt.project_id=p.id
             WHERE p.id=?""",
        (project_id,),
    )
    return templates.TemplateResponse(
        request,
        "admin/_studio_peek.html",
        {
            "p": p,
            "intel": studio_context._ctx_intel().get(project_id),
            "statuses": PROJECT_STATUSES,
        },
    )


@router.post("/projects/{project_id}/status")
def move_project_status(request: Request, project_id: int, status: str = Form(...)):
    """Kanban quick-move: change only a project's pipeline stage. The full project
    form (update_project) still owns title/notes/gallery edits; this is the
    board's drag-to-column equivalent — one field, one write, back to the board."""
    if status not in PROJECT_STATUSES:
        raise HTTPException(status_code=400, detail="bad status")
    with db.tx() as con:
        current = closeout.project(con, project_id)
        old_status = current["status"]
        if status in closeout.DESTINATIONS and old_status != status:
            return _review_redirect(request, project_id, status)
        _gate_retainer_paid(con, project_id, old_status, status)
        con.execute(
            """UPDATE projects SET status=?,
                  stage_changed_at=CASE WHEN status=? THEN stage_changed_at
                                        ELSE datetime('now') END
                  WHERE id=?""",
            (status, status, project_id),
        )
        _audit_stage_move(con, project_id, old_status, status)
    log.info("project %s moved to status %s", project_id, status)
    if request.headers.get("hx-request") == "true":
        # The drag behavior swaps with the server's truth: the whole board
        # (column counts/sums) plus the list-view tbody out-of-band. Same
        # context as the full studio GET — a rendering fork, never a logic one.
        return templates.TemplateResponse(
            request, "admin/_studio_frag.html", _studio_context(request)
        )
    return RedirectResponse("/admin/studio#projects", status_code=303)
