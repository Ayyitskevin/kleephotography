"""Admin tasks board + month calendar (split from activity.py)."""

import calendar as cal
import datetime as dt
import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import db, outreach, project_workflows, security
from ..redirects import redirect_local
from ..render import templates
from . import home_schedule
from . import studio as studio_mod
from .lookups import get_project

log = logging.getLogger("mise.admin.tasks")
router = APIRouter(prefix="/admin", dependencies=[Depends(security.require_admin)])

# ---- Tasks (HoneyBook "Tasks" parity, Phase 3) -----------------------------


def _task_due_label(due: str | None, today: dt.date) -> tuple[str, bool]:
    """Return (label, urgent) for a task's due date relative to today.
    Urgent (overdue or due today) drives the clay due-text color in the board."""
    if not due:
        return "", False
    try:
        dd = dt.date.fromisoformat(due[:10])
    except (ValueError, TypeError):
        return "", False
    delta = (dd - today).days
    if delta < 0:
        n = -delta
        return (f"Overdue {n}d" if n <= 9 else "Overdue"), True
    if delta == 0:
        return "Today", True
    if delta == 1:
        return "Tomorrow", False
    if delta <= 6:
        return dd.strftime("%a"), False
    return dd.strftime("%b %-d"), False


@router.get("/tasks", response_class=HTMLResponse)
def tasks_view(request: Request, project_id: int | None = Query(None, gt=0, lt=2**63)):
    """Today, later/undated and completed work. Prospect tasks link to their
    explicit outcome controls so generic toggles cannot erase their history."""
    today = studio_mod._today()
    project = get_project(project_id) if project_id is not None else None
    scope = (project_id, project_id)

    def card(r) -> dict:
        label, urgent = _task_due_label(r["due_date"], today)
        return {
            "id": r["id"],
            "title": r["title"],
            "project": r["project_title"] or "General",
            "project_id": r["project_id"],
            "prospect_id": r["prospect_id"],
            "business": r["business"],
            "automated": r["automated"],
            "due": label,
            "urgent": urgent,
        }

    open_rows = db.all_(
        """SELECT t.id, t.title, t.due_date, t.project_id, p.title AS project_title,
                  t.prospect_id, pr.business, ws.task_id AS automated
           FROM tasks t LEFT JOIN project_workflow_steps ws ON ws.task_id=t.id
           LEFT JOIN projects p ON p.id=t.project_id
           LEFT JOIN prospects pr ON pr.id=t.prospect_id
           WHERE t.done=0 AND t.canceled_at IS NULL AND (? IS NULL OR t.project_id=?)
           ORDER BY (t.due_date IS NULL), t.due_date ASC, t.id DESC""",
        scope,
    )
    today_iso = today.isoformat()
    # Prospect actions cannot have a project ID. Keep the studio-wide hold index off a job view.
    held = set() if project else outreach.held_ids(outreach.read_index(today_iso))
    held_count = 0
    today_col, week_col = [], []
    for r in open_rows:
        if r["prospect_id"] in held:
            held_count += 1
            continue
        due = r["due_date"]
        if due and due[:10] <= today_iso:  # overdue or due today
            today_col.append(card(r))
        else:
            week_col.append(card(r))

    done_rows = db.all_(
        """SELECT t.id, t.title, t.due_date, t.done_at, t.project_id,
                  p.title AS project_title, t.prospect_id, pr.business, ws.task_id AS automated
           FROM tasks t LEFT JOIN project_workflow_steps ws ON ws.task_id=t.id
           LEFT JOIN projects p ON p.id=t.project_id
           LEFT JOIN prospects pr ON pr.id=t.prospect_id
           WHERE t.done=1 AND t.canceled_at IS NULL AND (? IS NULL OR t.project_id=?)
           ORDER BY t.done_at DESC, t.id DESC LIMIT 12""",
        scope,
    )
    done_col = []
    for r in done_rows:
        c = card(r)
        c["due"] = ("done " + r["done_at"][:10]) if r["done_at"] else "done"
        c["urgent"] = False
        done_col.append(c)

    week_ago = (today - dt.timedelta(days=7)).isoformat()
    done_week = db.one(
        """SELECT COUNT(*) n FROM tasks WHERE done=1 AND canceled_at IS NULL AND done_at >= ?
             AND (? IS NULL OR project_id=?)""",
        (week_ago, *scope),
    )["n"]

    columns = [
        {"key": "today", "label": "Today", "dot": "#7C2F38", "tasks": today_col},
        {"key": "week", "label": "Later / undated", "dot": "#EDB23C", "tasks": week_col},
        {"key": "done", "label": "Done", "dot": "#2f7d57", "tasks": done_col},
    ]
    projects = (
        []
        if project
        else db.all_(
            """SELECT id, title FROM projects WHERE status != 'archived'
           ORDER BY title"""
        )
    )
    return templates.TemplateResponse(
        request,
        "admin/tasks.html",
        {
            "columns": columns,
            "open_count": len(today_col) + len(week_col),
            "held_count": held_count,
            "done_week": done_week,
            "projects": projects,
            "project": project,
        },
    )


def _task_board(project_id):
    return redirect_local(f"/admin/tasks?project_id={project_id}" if project_id else "/admin/tasks")


@router.post("/tasks")
def task_create(
    title: str = Form(...),
    due_date: str = Form(""),
    project_id: int | None = Form(None, gt=0, lt=2**63),
    board_project_id: int | None = Form(None, gt=0, lt=2**63),
):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="title required")
    due = due_date.strip() or None
    if board_project_id is not None and project_id not in (None, board_project_id):
        raise HTTPException(409, "The project changed. Open its task board again.")
    pid = board_project_id or project_id
    with db.tx() as con:
        if pid is not None:
            project = con.execute("SELECT status FROM projects WHERE id=?", (pid,)).fetchone()
            if not project:
                raise HTTPException(status_code=400, detail="bad project")
            if board_project_id and project["status"] == "archived":
                raise HTTPException(409, "This project is archived.")
        con.execute(
            "INSERT INTO tasks (title, due_date, project_id) VALUES (?, ?, ?)", (title, due, pid)
        )
    log.info("task created: %s (due %s, project %s)", title, due, pid)
    return _task_board(board_project_id)


def _board_task(con, task_id, board_project_id):
    # Check ownership inside the same transaction as the action. A task might
    # have been removed or moved between loading the board and submitting it.
    t = con.execute(
        "SELECT done, prospect_id, project_id FROM tasks WHERE id=? AND canceled_at IS NULL",
        (task_id,),
    ).fetchone()
    if not t:
        raise HTTPException(404, "no such task")
    if t["prospect_id"] is not None:
        raise HTTPException(
            status_code=409,
            detail="Open the prospect to complete, reschedule or cancel this follow-up.",
        )
    if board_project_id is not None and t["project_id"] != board_project_id:
        raise HTTPException(409, "This task no longer belongs to this project.")
    return t


@router.post("/tasks/{task_id}/toggle")
def task_toggle(task_id: int, board_project_id: int | None = Form(None, gt=0, lt=2**63)):
    with db.tx() as con:
        t = _board_task(con, task_id, board_project_id)
        if t["done"]:
            con.execute("UPDATE tasks SET done=0, done_at=NULL WHERE id=?", (task_id,))
        else:
            con.execute("UPDATE tasks SET done=1, done_at=datetime('now') WHERE id=?", (task_id,))
    log.info("task %s toggled -> done=%s", task_id, 0 if t["done"] else 1)
    return _task_board(board_project_id)


@router.post("/tasks/{task_id}/delete")
def task_delete(task_id: int, board_project_id: int | None = Form(None, gt=0, lt=2**63)):
    with db.tx() as con:
        _board_task(con, task_id, board_project_id)
        con.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    log.info("task %s deleted", task_id)
    return _task_board(board_project_id)


# ---- Calendar (project dates, confirmed bookings and invoice deadlines) -----

# Three-bucket palette for project dates, bookings and invoice deadlines.
# Dark-panel tints (editorial-dark, Revamp PR-G) — these feed the .cal-event
# inline style directly, so they can't be reached by CSS; match the same
# clay/ok/honey status tokens the rest of the admin shell uses.
_CAL_BUCKET = {
    "shoot": ("#d98a78", "#2e1a18"),
    "call": ("#9cc178", "#20271a"),
    "money": ("#d8a857", "#2b2413"),
}


@router.get("/calendar", response_class=HTMLResponse)
def calendar_view(request: Request, year: int = 0, month: int = 0):
    """Read-only month view with the Home schedule and invoice deadlines."""
    today = studio_mod._today()
    if not (1 <= month <= 12) or not (1970 <= year < 9999):
        year, month = today.year, today.month
    first = dt.date(year, month, 1)
    last = dt.date(year, month, cal.monthrange(year, month)[1])
    lo, hi = first.isoformat(), last.isoformat()

    events: dict[int, list[dict]] = {}

    def add(day_iso: str, bucket: str, label: str, url: str):
        try:
            day_d = dt.date.fromisoformat(day_iso[:10])
        except (ValueError, TypeError):
            return
        color, bg = _CAL_BUCKET[bucket]
        events.setdefault(day_d.day, []).append(
            {"label": label, "url": url, "color": color, "bg": bg}
        )

    for day, item, label in home_schedule.calendar_entries(first, last + dt.timedelta(days=1)):
        add(day.isoformat(), "call" if item["start_utc"] else "shoot", label, item["url"])
    for r in db.all_(
        """SELECT i.id, i.title, i.due_date, c.name AS client_name, c.company
           FROM invoices i JOIN projects p ON p.id=i.project_id
           JOIN clients c ON c.id=p.client_id
           WHERE i.status IN ('sent','viewed','deposit_paid')
             AND i.due_date IS NOT NULL AND i.due_date BETWEEN ? AND ?""",
        (lo, hi),
    ):
        who = r["company"] or r["client_name"]
        add(
            r["due_date"],
            "money",
            f"{r['title']} · {who}" if who else r["title"],
            f"/admin/studio/invoices/{r['id']}",
        )
    # Sunday-first month grid of cells (prototype layout): leading/trailing blanks
    # so the grid is a whole number of weeks.
    weeks = cal.Calendar(firstweekday=6).monthdayscalendar(year, month)
    cells: list[dict] = []
    for week in weeks:
        for day in week:
            if day == 0:
                cells.append({"empty": True, "day": "", "today": False, "events": []})
            else:
                cells.append(
                    {
                        "empty": False,
                        "day": day,
                        "short_date": first.replace(day=day).strftime("%a, %b %-d"),
                        "today": (day == today.day and month == today.month and year == today.year),
                        "events": events.get(day, []),
                    }
                )

    prev_m = first - dt.timedelta(days=1)
    next_m = last + dt.timedelta(days=1)
    return templates.TemplateResponse(
        request,
        "admin/calendar.html",
        {
            "year": year,
            "month": month,
            "month_name": first.strftime("%B"),
            "cells": cells,
            "has_events": bool(events),
            "today": today,
            "dow": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
            "prev_year": prev_m.year,
            "prev_month": prev_m.month,
            "next_year": next_m.year,
            "next_month": next_m.month,
        },
    )


@router.get("/workflows", response_class=HTMLResponse)
def workflows(request: Request):
    projects = db.all_("""SELECT p.id,p.title,c.name,w.enabled,w.last_run_at,w.specialty,
                    (SELECT COUNT(*) FROM project_workflow_steps s JOIN tasks t ON t.id=s.task_id
                        WHERE s.project_id=p.id AND t.done=0) AS open_count
             FROM projects p JOIN clients c ON c.id=p.client_id
             LEFT JOIN project_workflows w ON w.project_id=p.id
             WHERE w.enabled=1 OR p.status NOT IN ('archived','project_closed')
             ORDER BY w.enabled DESC, p.title,p.id""")
    return templates.TemplateResponse(
        request,
        "admin/workflows.html",
        {"projects": projects, "presets": project_workflows.PRESETS},
    )


@router.get("/workflows/{project_id}", response_class=HTMLResponse)
def workflow_preview(
    request: Request,
    project_id: int,
    specialty: str = "",
    prep_days: int | None = None,
    edit_days: int | None = None,
    followup_days: int | None = None,
):
    project = get_project(project_id)
    options = None
    if specialty:
        preset = project_workflows.PRESETS.get(specialty)
        if not preset:
            raise HTTPException(422, "Choose a workflow preset.")
        days = (prep_days, edit_days, followup_days)
        if all(n is None for n in days):
            days = preset[1]
        if None in days:
            raise HTTPException(422, "Enter all three day counts.")
        try:
            options = project_workflows.settings(specialty, *days)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return templates.TemplateResponse(
        request,
        "admin/project_workflow.html",
        {
            "p": project,
            "closed": project["status"] in project_workflows.CLOSED,
            **project_workflows.preview(project_id, options),
        },
    )


@router.post("/workflows/{project_id}")
def workflow_save(
    project_id: int,
    action: str = Form(...),
    revision: int = Form(...),
    specialty: str = Form(""),
    prep_days: int = Form(-1),
    edit_days: int = Form(-1),
    followup_days: int = Form(-1),
):
    if action not in ("enable", "pause"):
        raise HTTPException(422, "Choose enable or pause.")
    try:
        options = (
            project_workflows.settings(specialty, prep_days, edit_days, followup_days)
            if action == "enable"
            else None
        )
        project_workflows.configure(project_id, revision, options)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except project_workflows.WorkflowConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/admin/workflows/{project_id}", status_code=303)
