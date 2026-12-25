"""Interactive Outbound Sales Kanban Board for solo photographer prospecting.

Fact-derived lanes over existing prospect, task, contact, outreach, and handoff records.
No SQL here — reads come from app.sales.queries and writes from app.sales.commands.
"""

import datetime as dt
import sqlite3
import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import security, specialties
from ..redirects import redirect_local
from ..render import templates
from ..sales import commands, queries, rules
from . import prospect_context
from . import studio as studio_mod

router = APIRouter(prefix="/admin/studio/prospects", dependencies=[Depends(security.require_admin)])


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def _board_filter_params(q: str, specialty: str, show_held: bool) -> dict:
    clean_q = (q or "").strip()[:200]
    clean_spec = specialty if specialty in specialties.SPECIALTIES else ""
    return {"q": clean_q, "specialty": clean_spec, "show_held": bool(show_held)}


def _board_query_suffix(q: str, specialty: str, show_held: bool) -> str:
    params = {"board": "1"}
    if q:
        params["q"] = q
    if specialty:
        params["specialty"] = specialty
    if show_held:
        params["show_held"] = "1"
    return "?" + urlencode(params)


def _next_step_dates() -> list[tuple[str, str]]:
    """Resolved when the form opens, so a retry after midnight posts the same day."""
    today = studio_mod._today()
    return [
        (f"{label} · {rules.short_date(day)}", day)
        for label, days in (
            ("Today", 0),
            ("Tomorrow", 1),
            ("In 3 days", 3),
            ("In 1 week", 7),
            ("In 2 weeks", 14),
        )
        for day in [(today + dt.timedelta(days=days)).isoformat()]
    ]


def _log_form(prospect_id: int, filters: dict, *, values=None, error="") -> dict:
    """The "What happened?" form. Submitted entries always win over fresh defaults."""
    today = studio_mod._today().isoformat()
    card = queries.prospect_card_detail(prospect_id, today=today)
    if card is None:
        raise HTTPException(status_code=404, detail="Prospect not found")
    # A reply can reopen a "Not interested" prospect, so only a hold or Not a fit rules it out.
    plannable = not card["outreach"]["held"] and card["qualification"] != "not_fit"
    # A due step is usually the one just done, so make that an explicit pick.
    pending = bool(card["task_id"])
    settled = pending and card["due_date"] > today
    fresh = {
        "operation_key": str(uuid.uuid4()),
        "happened": "",
        "occurred_on": today,
        "notes": "",
        "task_choice": "none" if not pending else "keep" if settled else "",
        "task_id": card["task_id"] or "",
        "version": card["task_version"] or "",
        "next_title": "Follow up",
        "next_due": _next_step_dates()[3][1] if plannable and not pending else "",
    }
    if values is None:
        values = fresh
    elif (values["task_id"], values["version"]) != (str(fresh["task_id"]), str(fresh["version"])):
        # Refused, and the next step changed since the form opened. Nothing was saved, so
        # show the current step and ask again instead of resubmitting a dead version.
        values = {
            **values,
            "task_id": fresh["task_id"],
            "version": fresh["version"],
            "task_choice": "" if pending else "none",
            "next_due": values["next_due"]
            if values["task_choice"] in {"none", "done_next"}
            else "",
            # Switched-off boxes are not posted, so the title may be missing here.
            "next_title": values["next_title"].strip() or "Follow up",
        }
    dates = _next_step_dates() if plannable else []
    if values["next_due"] and values["next_due"] not in {day for _, day in dates}:
        dates.append((values["next_due"], values["next_due"]))
    return {
        "card": card,
        "entry": values,
        "error": error,
        "groups": rules.BOARD_LOG_GROUPS,
        "dates": dates,
        "plannable": plannable,
        "pending": bool(values["task_id"]),
        "today": today,
        "filters": filters,
        "usual_due": _next_step_dates()[3][1],
        "cancel_url": prospect_context.board_url(**filters),
    }


def _board_template_ctx(
    *,
    q: str = "",
    specialty: str = "",
    show_held: bool = False,
    board_status: str = "",
    board_alert: dict | None = None,
    board_log: dict | None = None,
) -> dict:
    filters = _board_filter_params(q, specialty, show_held)
    today = studio_mod._today().isoformat()
    proj = queries.board_projection(today=today, **filters)
    return {
        **proj,
        "specialties": specialties.SPECIALTIES,
        "qualifications": rules.QUALIFICATIONS,
        "all_lanes": rules.BOARD_LANES,
        "board_query": _board_query_suffix(proj["q"], proj["specialty"], proj["show_held"]),
        "board_status": board_status,
        "board_alert": board_alert,
        "board_log": board_log,
    }


def _still_open(result: dict) -> str:
    if not result["open_task"]:
        return ""
    return f" “{result['open_task']}” is still in your follow-ups."


def _logged_message(result: dict) -> str:
    label = rules.BOARD_LANE_MAP[result["to_lane"]]["label"]
    text = f"Saved. {result['business']} is now under {label}."
    if result["next_due"]:
        text += f" Next: {result['next_title']}, {rules.short_date(result['next_due'])}."
    return text + _still_open(result)


def _board_response(request, filters, message):
    if _is_htmx(request):
        ctx = _board_template_ctx(**filters, board_status=message)
        return templates.TemplateResponse(request, "admin/_prospect_board.html", ctx)
    return redirect_local(prospect_context.board_url(**filters))


def _alert_response(request, filters, alert, status):
    if _is_htmx(request):
        return templates.TemplateResponse(
            request,
            "admin/_prospect_board_alert.html",
            {"board_alert": alert},
            status_code=status,
            headers={
                "X-Prospect-Board-Refusal": "1",
                "HX-Retarget": "#prospect-board-alert",
                "HX-Reswap": "innerHTML",
            },
        )
    ctx = _board_template_ctx(**filters, board_alert=alert)
    return templates.TemplateResponse(request, "admin/prospect_board.html", ctx, status_code=status)


def _log_response(request, filters, form, status=200):
    """The form alone for htmx; the whole board with the form open without it."""
    if _is_htmx(request):
        headers = {"HX-Retarget": "#prospect-board-log", "HX-Reswap": "innerHTML"}
        if status >= 400:
            headers["X-Prospect-Board-Refusal"] = "1"
        return templates.TemplateResponse(
            request,
            "admin/_prospect_board_log.html",
            {"board_log": form},
            status_code=status,
            headers=headers,
        )
    ctx = _board_template_ctx(**filters, board_log=form)
    return templates.TemplateResponse(request, "admin/prospect_board.html", ctx, status_code=status)


def _move_status_message(result: dict) -> str:
    label = rules.BOARD_LANE_MAP[result["to_lane"]]["label"]
    if not result["changed"]:
        return f"{result['business']} is already in {label}."
    if result["reopen"]:
        return f"Reopened {result['business']} — placed in {label} based on recorded history."
    return f"Moved {result['business']} to {label}." + _still_open(result)


@router.get("/board", response_class=HTMLResponse)
def prospect_board_page(
    request: Request,
    q: str = "",
    specialty: str = "",
    show_held: str = "",
):
    ctx = _board_template_ctx(q=q, specialty=specialty, show_held=show_held == "1")
    return templates.TemplateResponse(request, "admin/prospect_board.html", ctx)


@router.get("/board/fragment", response_class=HTMLResponse)
def prospect_board_fragment(
    request: Request,
    q: str = "",
    specialty: str = "",
    show_held: str = "",
):
    ctx = _board_template_ctx(q=q, specialty=specialty, show_held=show_held == "1")
    return templates.TemplateResponse(request, "admin/_prospect_board.html", ctx)


@router.get("/{prospect_id}/peek", response_class=HTMLResponse)
def prospect_peek(
    request: Request,
    prospect_id: int,
    q: str = "",
    specialty: str = "",
    show_held: str = "",
):
    today = studio_mod._today().isoformat()
    card = queries.prospect_card_detail(prospect_id, today=today)
    if card is None:
        raise HTTPException(status_code=404, detail="Prospect not found")
    filters = _board_filter_params(q, specialty, show_held == "1")
    return templates.TemplateResponse(
        request,
        "admin/_prospect_peek.html",
        {
            "card": card,
            "all_lanes": rules.BOARD_LANES,
            "qualifications": rules.QUALIFICATIONS,
            "today": today,
            "plan_key": str(uuid.uuid4()),
            "next_dates": _next_step_dates(),
            "q": filters["q"],
            "specialty": filters["specialty"],
            "show_held": filters["show_held"],
            "board_query": _board_query_suffix(
                filters["q"], filters["specialty"], filters["show_held"]
            ),
        },
    )


@router.post("/{prospect_id}/board-move", response_class=HTMLResponse)
def move_prospect_on_board(
    request: Request,
    prospect_id: int,
    to: str = Form(""),
    expected: str = Form(""),
    q: str = Form(""),
    specialty: str = Form(""),
    show_held: str = Form(""),
):
    filters = _board_filter_params(q, specialty, show_held == "1")
    today = studio_mod._today().isoformat()
    try:
        result = commands.move_prospect_on_board(
            prospect_id,
            target_lane=to.strip(),
            expected_qualification=expected.strip(),
            today=today,
            via="board",
        )
    except rules.BoardMoveRefused as err:
        if err.opens_log:
            # Nothing moved: this lane needs a recorded contact, so ask for it here.
            return _log_response(request, filters, _log_form(prospect_id, filters), err.status)
        board_q = _board_query_suffix(filters["q"], filters["specialty"], filters["show_held"])
        href = err.action_href
        if href.startswith("/admin/studio/prospects/") and "?" not in href:
            if "#" in href:
                path, frag = href.split("#", 1)
                href = f"{path}{board_q}#{frag}"
            else:
                href = f"{href}{board_q}"
        alert = {
            "message": str(err),
            "action_label": err.action_label,
            "action_href": href,
        }
        return _alert_response(request, filters, alert, err.status)
    except rules.ActivityError as err:
        raise HTTPException(status_code=err.status, detail=str(err)) from None

    return _board_response(request, filters, _move_status_message(result))


@router.get("/{prospect_id}/board-log", response_class=HTMLResponse)
def board_log_form(
    request: Request, prospect_id: int, q: str = "", specialty: str = "", show_held: str = ""
):
    filters = _board_filter_params(q, specialty, show_held == "1")
    return _log_response(request, filters, _log_form(prospect_id, filters))


@router.post("/{prospect_id}/board-log", response_class=HTMLResponse)
def save_board_log(
    request: Request,
    prospect_id: int,
    operation_key: str = Form(""),
    happened: str = Form(""),
    occurred_on: str = Form(""),
    notes: str = Form(""),
    task_choice: str = Form("none"),
    task_id: str = Form(""),
    version: str = Form(""),
    next_title: str = Form(""),
    next_due: str = Form(""),
    q: str = Form(""),
    specialty: str = Form(""),
    show_held: str = Form(""),
):
    filters = _board_filter_params(q, specialty, show_held == "1")
    values = {
        "operation_key": operation_key,
        "happened": happened,
        "occurred_on": occurred_on,
        "notes": notes,
        "task_choice": task_choice,
        "task_id": task_id,
        "version": version,
        "next_title": next_title,
        "next_due": next_due,
    }
    try:
        result = commands.log_board_contact(
            prospect_id, **values, today=studio_mod._today().isoformat()
        )
    except (rules.ActivityError, sqlite3.IntegrityError) as err:
        status = getattr(err, "status", 409)
        if status == 404:
            raise HTTPException(status_code=404, detail="Prospect not found") from None
        message = (
            str(err)
            if isinstance(err, rules.ActivityError)
            else "This could not be saved because the record changed. Nothing was recorded."
        )
        form = _log_form(prospect_id, filters, values=values, error=message)
        return _log_response(request, filters, form, status)
    return _board_response(request, filters, _logged_message(result))


@router.post("/{prospect_id}/board-plan", response_class=HTMLResponse)
def save_board_plan(
    request: Request,
    prospect_id: int,
    operation_key: str = Form(""),
    title: str = Form(""),
    due_date: str = Form(""),
    q: str = Form(""),
    specialty: str = Form(""),
    show_held: str = Form(""),
):
    filters = _board_filter_params(q, specialty, show_held == "1")
    try:
        commands.schedule_followup(
            prospect_id,
            title=title.strip(),
            due_date=due_date.strip(),
            operation_key=operation_key,
            today=studio_mod._today().isoformat(),
        )
    except (rules.ActivityError, sqlite3.IntegrityError) as err:
        status = getattr(err, "status", 409)
        if status == 404:
            raise HTTPException(status_code=404, detail="Prospect not found") from None
        message = (
            str(err)
            if isinstance(err, rules.ActivityError)
            else "The next step could not be saved because the record changed."
        )
        return _alert_response(
            request,
            filters,
            {
                "message": message,
                "action_label": "Open prospect",
                "action_href": f"/admin/studio/prospects/{prospect_id}",
            },
            status,
        )
    return _board_response(
        request, filters, f"Next step saved: {title.strip()}, {rules.short_date(due_date.strip())}."
    )
