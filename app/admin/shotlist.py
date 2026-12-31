"""Shot lists per project (Domain F, slice 1) — Mise-local, studio-only.

The shot list for each project, with optional starting points by specialty,
grouped by category and triaged by priority. LOCAL ONLY for now (Kevin: "Mise
owns, local for now") — there is no Notion sync in this slice. Odysseus'
preshoot_pack reads its own Notion shotlist DS; pushing these rows up to Notion
is a deferred LATER slice, so nothing here touches Notion or Odysseus state.

Every mutation (create / update / soft-delete) writes through db.tx() so the row
change and its audit_log entry (entity_type='shot_list') commit together, exactly
like press.py / licenses.py. Soft-delete sets deleted_at; nothing here hard-deletes.

The project editor and the phone-friendly plan use the same rows and audit path.
"""

import hashlib
import json
import logging
from contextlib import closing
from typing import NamedTuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import audit, db, security, specialties
from ..redirects import redirect_local
from ..render import templates
from ..usage_vocab import SHOT_CATEGORIES, SHOT_PRIORITIES
from .lookups import get_project

log = logging.getLogger("mise.admin.shotlist")
router = APIRouter(prefix="/admin/studio", dependencies=[Depends(security.require_admin)])

# Columns the diff/audit machinery tracks. Order = form/display order.
_FIELDS = ["title", "category", "priority", "sort_order", "note"]


def _parse_form(form) -> dict:
    """Normalize a submitted shot form, validating the two constrained inputs:
    title must be non-empty; category, when given, must be in SHOT_CATEGORIES;
    priority must be in SHOT_PRIORITIES (defaults to 'want' when blank). sort_order
    is an int (non-numeric → 0)."""
    title = (form.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title required")

    category = (form.get("category") or "").strip() or None
    if category and category not in SHOT_CATEGORIES:
        raise HTTPException(status_code=400, detail="bad category")

    priority = (form.get("priority") or "").strip() or "want"
    if priority not in SHOT_PRIORITIES:
        raise HTTPException(status_code=400, detail="bad priority")

    so = (form.get("sort_order") or "").strip()
    sort_order = int(so) if so.lstrip("-").isdigit() else 0

    return {
        "title": title,
        "category": category,
        "priority": priority,
        "sort_order": sort_order,
        "note": (form.get("note") or "").strip() or None,
    }


def _get_shot(shot_id: int) -> "db.sqlite3.Row":
    return db.get_or_404("SELECT * FROM shot_list WHERE id=? AND deleted_at IS NULL", (shot_id,))


@router.post("/projects/{project_id}/shots")
async def create_shot(request: Request, project_id: int):
    await run_in_threadpool(get_project, project_id)  # 404 if the project doesn't exist
    form = await request.form()
    return await run_in_threadpool(_create_shot, form, project_id)


def _create_shot(form, project_id: int):
    new = _parse_form(form)
    with db.tx() as con:
        sid = _insert_shot(con, project_id, new)
    log.info("shot %s created on project %s (priority=%s)", sid, project_id, new["priority"])
    return RedirectResponse(f"/admin/studio/projects/{project_id}", status_code=303)


def _insert_shot(con, project_id, new):
    cur = con.execute(
        """INSERT INTO shot_list (project_id, title, category, priority,
                                  sort_order, note)
           VALUES (?,?,?,?,?,?)""",
        (
            project_id,
            new["title"],
            new["category"],
            new["priority"],
            new["sort_order"],
            new["note"],
        ),
    )
    sid = cur.lastrowid
    audit.log(
        con,
        "shot_list",
        sid,
        "create",
        diff={**{k: new[k] for k in _FIELDS if new[k] is not None}, "project_id": project_id},
    )
    return sid


@router.post("/shots/{shot_id}")
async def update_shot(request: Request, shot_id: int):
    d = await run_in_threadpool(_get_shot, shot_id)
    form = await request.form()
    return await run_in_threadpool(_update_shot, d, form, shot_id)


def _update_shot(d: "db.sqlite3.Row", form, shot_id: int):
    new = _parse_form(form)
    diff = {f: [d[f], new[f]] for f in _FIELDS if (d[f] or None) != (new[f] or None)}
    if not diff:
        return RedirectResponse(f"/admin/studio/projects/{d['project_id']}", status_code=303)
    with db.tx() as con:
        con.execute(
            """UPDATE shot_list SET title=?, category=?, priority=?, sort_order=?,
               note=?, updated_at=datetime('now') WHERE id=?""",
            (
                new["title"],
                new["category"],
                new["priority"],
                new["sort_order"],
                new["note"],
                shot_id,
            ),
        )
        audit.log(con, "shot_list", shot_id, "update", diff=diff)
    log.info("shot %s updated (%d fields)", shot_id, len(diff))
    return RedirectResponse(f"/admin/studio/projects/{d['project_id']}", status_code=303)


@router.post("/shots/{shot_id}/delete")
def delete_shot(shot_id: int):
    d = _get_shot(shot_id)
    with db.tx() as con:
        con.execute("UPDATE shot_list SET deleted_at=datetime('now') WHERE id=?", (shot_id,))
        audit.log(
            con,
            "shot_list",
            shot_id,
            "soft_delete",
            diff={"title": d["title"], "priority": d["priority"]},
        )
    log.info("shot %s soft-deleted", shot_id)
    return RedirectResponse(f"/admin/studio/projects/{d['project_id']}", status_code=303)


class Suggestion(NamedTuple):
    key: str
    title: str
    category: str
    priority: str


# Studio suggestions only. A specialty, booking or prior job is never an order.
_STARTERS = {
    "re": (
        Suggestion("front", "Front elevation from the approach", "Exterior", "must"),
        Suggestion("living", "Living room and adjoining spaces", "Interior", "must"),
        Suggestion("kitchen", "Kitchen and dining layout", "Interior", "must"),
        Suggestion("primary", "Primary bedroom", "Interior", "must"),
        Suggestion("bath", "Primary bath", "Interior", "must"),
        Suggestion("rear", "Rear elevation and yard", "Exterior", "want"),
        Suggestion("outdoor", "Outdoor living area and view", "Outdoor living", "want"),
        Suggestion("feature", "Distinctive finish or architectural detail", "Detail", "if-time"),
    ),
    "pl": (
        Suggestion("headshot", "Clean headshot, eyes to camera", "Headshot", "must"),
        Suggestion("vertical", "Vertical three-quarter portrait", "Portrait", "must"),
        Suggestion("wide", "Environmental portrait with space for text", "Portrait", "want"),
        Suggestion("group", "Group portrait", "Group", "want"),
        Suggestion("candid", "Candid between setups", "Portrait", "if-time"),
    ),
    "fb": (
        Suggestion("hero", "Signature dish at a three-quarter angle", "Hero Dish", "must"),
        Suggestion("spread", "Table spread from above", "Hero Dish", "must"),
        Suggestion("finish", "Chef finishing the plate", "Process", "want"),
        Suggestion("drink", "Signature drink", "Drinks", "want"),
        Suggestion("room", "Dining room before service", "Ambiance", "if-time"),
    ),
}


def _title_key(title: str) -> str:
    return " ".join(title.casefold().split())


def _plan(con, project_id: int, specialty: str):
    # Include deleted identities in the version so replaying an old form cannot
    # bring back shots removed since that review. Never render deleted rows.
    rows = con.execute(
        "SELECT id, title, category, priority, sort_order, note, deleted_at FROM shot_list "
        "WHERE project_id=? ORDER BY sort_order, id",
        (project_id,),
    ).fetchall()
    choices = _STARTERS.get(specialty, ())
    snapshot = [project_id, specialty, choices, [tuple(r) for r in rows]]
    active = [r for r in rows if r["deleted_at"] is None]
    existing = {_title_key(r["title"]) for r in active}
    return {
        "shots": active,
        "suggestions": choices,
        "already": {s.key for s in choices if _title_key(s.title) in existing},
        "revision": hashlib.sha256(json.dumps(snapshot).encode()).hexdigest(),
    }


@router.get("/projects/{project_id}/shots/plan", response_class=HTMLResponse)
def shot_plan(request: Request, project_id: int, specialty: str = ""):
    project = get_project(project_id)
    if specialty not in _STARTERS:
        specialty = ""
    with closing(db.connect()) as con:
        plan = _plan(con, project_id, specialty)
    return _show_plan(request, project, specialty, plan)


def _show_plan(request, project, specialty, plan, *, error="", status=200):
    return templates.TemplateResponse(
        request,
        "admin/shot_plan.html",
        {
            **plan,
            "project": project,
            "groups": {key: specialties.SPECIALTIES[key]["name"] for key in _STARTERS},
            "specialty": specialty,
            "error": error,
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/projects/{project_id}/shots/plan")
def add_suggested_shots(
    request: Request,
    project_id: int,
    specialty: str = Form(""),
    revision: str = Form(""),
    pick: list[str] = Form(default=[]),
):
    project = get_project(project_id)
    if specialty not in _STARTERS:
        raise HTTPException(400, "Choose a listed specialty.")
    selected = set(pick)
    if not selected.issubset({s.key for s in _STARTERS[specialty]}):
        raise HTTPException(400, "Choose shots from one list.")
    with db.tx() as con:
        plan = _plan(con, project_id, specialty)
        additions = selected - plan["already"]
        if not selected:
            error, status = "Select at least one shot to add.", 400
        elif additions and revision != plan["revision"]:
            error, status = "The shot list changed. Review the current list and choose again.", 409
        else:
            order = max((row["sort_order"] for row in plan["shots"]), default=0)
            for s in plan["suggestions"]:
                if s.key in additions:
                    order = min(order + 1, 2**63 - 1)
                    _insert_shot(
                        con,
                        project_id,
                        {
                            "title": s.title,
                            "category": s.category,
                            "priority": s.priority,
                            "sort_order": order,
                            "note": None,
                        },
                    )
            return redirect_local(
                f"/admin/studio/projects/{project_id}/shots/plan?specialty={specialty}#planned"
            )
    return _show_plan(request, project, specialty, plan, error=error, status=status)
