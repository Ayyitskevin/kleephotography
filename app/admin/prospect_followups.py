"""Dated prospect work and manual contact history. No provider or Inbox effects."""

import datetime as dt
import sqlite3
import uuid
from contextlib import closing, nullcontext
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from .. import db, outreach, security
from ..render import templates
from ..sales import commands, history, queries, rules
from . import prospect_context
from . import studio as studio_mod

router = APIRouter(prefix="/admin/studio/prospects", dependencies=[Depends(security.require_admin)])
PAGE_SIZE = 50


def _options() -> dict:
    today = studio_mod._today()
    return {
        "today": today.isoformat(),
        "tomorrow": (today + dt.timedelta(days=1)).isoformat(),
        "next_week": (today + dt.timedelta(days=7)).isoformat(),
        "channels": rules.CHANNELS,
        "directions": rules.DIRECTIONS,
        "outcomes": rules.OUTCOMES,
    }


def detail_context(prospect_id: int) -> dict:
    # Contact summaries use the date it happened, regardless of which page of
    # recorded activity the operator is viewing.
    latest = (
        "SELECT occurred_on, channel, outcome FROM prospect_contact_events "
        "WHERE prospect_id=? AND direction=? "
    )
    order = " ORDER BY occurred_on DESC, id DESC LIMIT 1"
    prospect = db.one(
        f"SELECT p.*, {queries.LATEST_RESPONSE_SQL} AS latest_response_outcome FROM prospects p WHERE p.id=?",
        (prospect_id,),
    )
    options = _options()
    policy = outreach.read_index(options["today"])["prospects"].get(prospect_id)
    last_reply = db.one(
        latest + "AND outcome IN (?,?,?)" + order,
        (prospect_id, "in", *rules.REPLY_OUTCOMES),
    )
    return {
        **options,
        "outreach": policy,
        "draft_options": rules.draft_options(
            dict(prospect), policy, prospect["latest_response_outcome"]
        )
        if prospect and policy
        else None,
        "prospect": dict(prospect) if prospect else None,
        "handoff": db.one(
            "SELECT h.*, p.title AS project_title FROM prospect_handoffs h "
            "JOIN projects p ON p.id=h.project_id WHERE h.prospect_id=?",
            (prospect_id,),
        ),
        "pending_task": db.one(
            "SELECT * FROM tasks WHERE prospect_id=? AND done=0 AND canceled_at IS NULL",
            (prospect_id,),
        ),
        "last_attempt": db.one(latest + order, (prospect_id, "out")),
        "last_reply": last_reply,
        "last_reply_age": rules.reply_age(last_reply["occurred_on"], options["today"])
        if last_reply
        else None,
        "schedule_operation_key": str(uuid.uuid4()),
        "contact_operation_key": str(uuid.uuid4()),
    }


def history_context(request, prospect_id, *, review_query=""):
    """Build only local GET links. Keep history options out of all write forms."""
    params = request.query_params
    page = history.page(
        prospect_id,
        kind=params.get("history", "all"),
        channel=params.get("history_channel", ""),
        before=params.get("history_before", ""),
    )
    root = "/admin/studio/prospects"
    if review_query:
        base = f"{root}/review-work{review_query}&prospect_id={prospect_id}&"
    else:
        context = prospect_context.review_context(request) or prospect_context.board_context(
            request
        )
        query = context.get("review_query") or context.get("board_query", "")
        base = f"{root}/{prospect_id}{query}" + ("&" if query else "?")

    def link(kind, channel="", before=""):
        options = {"history": kind}
        if channel:
            options["history_channel"] = channel
        if before:
            options["history_before"] = before
        return base + urlencode(options) + "#prospect-history"

    kind, channel = page["kind"], page["channel"]
    return {
        **page,
        "expanded": any(k in params for k in ("history", "history_channel", "history_before")),
        "filters": [(key, label, link(key)) for key, label in history.KINDS.items()],
        "channels": [
            (key, label, link("contact", key))
            for key, label in {"": "All channels", **rules.CHANNELS}.items()
        ],
        "all_url": link("all"),
        "newest_url": link(kind, channel),
        "older_url": link(kind, channel, page["older"]) if page["older"] else None,
    }


def _error(request, prospect_id, values, kind, error):
    # Submitted identity/version/key stay untouched; current state is separate.
    return templates.TemplateResponse(
        request,
        "admin/prospect_activity_error.html",
        {
            **detail_context(prospect_id),
            **prospect_context.review_context(request),
            "prospect_id": prospect_id,
            "values": values,
            "form_kind": kind,
            "form_action": request.url.path,
            "error": str(error),
            "conflict": error.status == 409,
        },
        status_code=error.status,
    )


def _queue_rows(filter, q, *, connection=None, today=None):
    today = studio_mod._today().isoformat() if today is None else today
    if filter in {"replies", "quiet"}:
        with closing(db.connect()) if connection is None else nullcontext(connection) as con:
            if connection is None:
                con.execute("BEGIN")
            rows, _ = queries.contact_work(con, q, today, queue=filter)
            return rows
    predicates = {
        "due": "t.id IS NOT NULL AND t.due_date <= ?",
        "upcoming": "t.id IS NOT NULL AND t.due_date > ?",
        "unplanned": "t.id IS NULL",
        "all": "1=1",
        "held": "1=1",
    }
    # Every interpolated SQL fragment is selected here, never supplied by a form.
    source = (
        "FROM prospects p LEFT JOIN tasks t ON t.prospect_id=p.id "
        "AND t.done=0 AND t.canceled_at IS NULL "
        "LEFT JOIN prospect_handoffs h ON h.prospect_id=p.id "
    )
    where = (
        "WHERE instr(lower(p.business || ' ' || p.contact_name || ' ' || p.email || ' ' "
        "|| p.phone), lower(?)) > 0 AND " + predicates[filter]
    )
    args = (q, today) if filter in {"due", "upcoming"} else (q,)
    query = (
        "SELECT p.*, t.id AS task_id, t.title, t.due_date, t.version, h.project_id AS linked_project_id, "
        f"{queries.LATEST_RESPONSE_SQL} AS latest_response_outcome, "
        "(SELECT x.cancel_reason FROM tasks x WHERE x.prospect_id=p.id "
        "ORDER BY x.id DESC LIMIT 1) AS last_cancel_reason, "
        f"{queries.CONTACT_DATES_SQL} "
        + source
        + where
        + " ORDER BY (t.due_date IS NULL), t.due_date ASC, p.id ASC"
    )
    with closing(db.connect()) if connection is None else nullcontext(connection) as con:
        if connection is None:
            con.execute("BEGIN")
        policies = outreach.index(con, today)["prospects"]
        rows = [{**dict(r), "outreach": policies[r["id"]]} for r in con.execute(query, args)]
        if filter == "unplanned":
            return [r for r in rows if rules.needs_next_step(r, held=r["outreach"]["held"])]
        if filter != "all":
            rows = [r for r in rows if r["outreach"]["held"] == (filter == "held")]
    return rows


@router.get("/follow-ups", response_class=HTMLResponse)
def followup_queue(request: Request, filter: str = "due", q: str = "", page: int = 1):
    if filter not in prospect_context.REVIEW_QUEUES and filter not in {"held", "all"}:
        filter = "due"
    q = q.strip()[:200]
    options = _options()
    rows = _queue_rows(filter, q, today=options["today"])
    # Filter before pagination so held rows never crowd active work off a page.
    total = len(rows)
    page = min(max(1, page), max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    rows = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    for row in rows:
        row["needs_next_step"] = rules.needs_next_step(row, held=row["outreach"]["held"])
        row["last_reply_age"] = rules.reply_age(row["last_reply_on"], options["today"])
        row["draft_options"] = rules.draft_options(
            row, row["outreach"], row["latest_response_outcome"]
        )
    return templates.TemplateResponse(
        request,
        "admin/prospect_followups.html",
        {
            **options,
            "prospects": [dict(row) for row in rows],
            "review_queues": prospect_context.REVIEW_QUEUES,
            "total": total,
            "page": page,
            "has_next": page * PAGE_SIZE < total,
            "filter": filter,
            "q": q,
        },
    )


@router.get("/review-work", response_class=HTMLResponse)
def review_work(request: Request, review: str = "due", q: str = "", prospect_id: int | None = None):
    if review not in prospect_context.REVIEW_QUEUES:
        review = "due"
    q = q.strip()[:200]
    rows = _queue_rows(review, q)
    ids = [row["id"] for row in rows]
    selected = prospect_id if prospect_id is not None else (ids[0] if ids else None)
    position = ids.index(selected) if selected in ids else None
    context = detail_context(selected) if position is not None else {}
    # Eligibility and the saved link must describe one snapshot: a handoff can
    # finish during detail loading or between these final projection reads.
    recorded_handoff = None
    with closing(db.connect()) as con:
        con.execute("BEGIN")
        if position is not None:
            ids = [row["id"] for row in _queue_rows(review, q, connection=con)]
        if selected is not None and 0 < selected < 2**63:
            # Arbitrary query integers need not fit SQLite's signed row-id range.
            recorded_handoff = con.execute(
                "SELECT h.project_id, h.created_at, p.title AS project_title "
                "FROM prospect_handoffs h JOIN projects p ON p.id=h.project_id "
                "WHERE h.prospect_id=?",
                (selected,),
            ).fetchone()
    if position is not None:
        if (context.get("outreach") or {}).get("held") and selected in ids:
            ids.remove(selected)
        position = ids.index(selected) if selected in ids else None
        if position is None:
            context = {}
    previous_id = next_id = None
    if position is not None and len(ids) > 1:
        previous_id = ids[(position - 1) % len(ids)]
        next_id = ids[(position + 1) % len(ids)]
    elif position is None and ids:
        # An absent selection has no live position. Require an explicit next step.
        next_id = ids[0]
    query = "?" + urlencode({"review": review, "q": q})
    headers = {"Cache-Control": "no-store"}
    if position is not None:
        context["history"] = history_context(request, selected, review_query=query)
    elif request.headers.get("HX-Target") == "prospect-history" and selected is not None:
        # A hold or completion removed this record during filtering. Replace the
        # whole review so stale work forms do not remain active.
        headers["HX-Redirect"] = (
            f"/admin/studio/prospects/review-work{query}&prospect_id={selected}"
        )
    return templates.TemplateResponse(
        request,
        "admin/prospect_review.html",
        {
            **_options(),
            **context,
            "prospect_id": selected,
            "recorded_handoff": recorded_handoff,
            "review": review,
            "review_label": prospect_context.REVIEW_QUEUES[review],
            "q": q,
            "review_query": query,
            "queue_url": "/admin/studio/prospects/follow-ups?"
            + urlencode({"filter": review, "q": q}),
            "previous_url": "/admin/studio/prospects/review-work"
            + query
            + f"&prospect_id={previous_id}"
            if previous_id is not None
            else None,
            "next_url": "/admin/studio/prospects/review-work" + query + f"&prospect_id={next_id}"
            if next_id is not None
            else None,
            "total": len(ids),
            "position": position + 1 if position is not None else None,
        },
        headers=headers,
    )


@router.post("/{prospect_id}/follow-ups")
def schedule_followup(
    request: Request,
    prospect_id: int,
    title: str = Form(""),
    due_date: str = Form(""),
    operation_key: str = Form(""),
):
    values = {"title": title.strip(), "due_date": due_date.strip(), "operation_key": operation_key}
    try:
        commands.schedule_followup(
            prospect_id,
            title=values["title"],
            due_date=values["due_date"],
            operation_key=operation_key,
            today=studio_mod._today().isoformat(),
        )
    except rules.ActivityError as error:
        return _error(request, prospect_id, values, "schedule", error)
    except sqlite3.IntegrityError:
        return _error(
            request,
            prospect_id,
            values,
            "schedule",
            rules.ActivityError(
                "This action could not be saved because the record changed. Review the current next action.",
                409,
            ),
        )
    return prospect_context.redirect_to_prospect(prospect_id, request)


@router.post("/{prospect_id}/follow-ups/{task_id}")
def change_followup(
    request: Request,
    prospect_id: int,
    task_id: int,
    action: str = Form(""),
    version: str = Form(""),
    note: str = Form(""),
    due_date: str = Form(""),
):
    values = {
        "action": action,
        "version": version,
        "note": note.strip(),
        "due_date": due_date.strip(),
        "task_id": str(task_id),
    }
    try:
        commands.change_followup(
            prospect_id,
            task_id,
            action=action,
            version=version,
            note=values["note"],
            due_date=values["due_date"],
        )
    except rules.ActivityError as error:
        return _error(request, prospect_id, values, "command", error)
    return prospect_context.redirect_to_prospect(prospect_id, request)


@router.post("/{prospect_id}/contacts")
def record_contact(
    request: Request,
    prospect_id: int,
    operation_key: str = Form(""),
    channel: str = Form(""),
    direction: str = Form(""),
    outcome: str = Form(""),
    occurred_on: str = Form(""),
    notes: str = Form(""),
    task_action: str = Form("keep"),
    task_id: str = Form(""),
    version: str = Form(""),
    task_note: str = Form(""),
    due_date: str = Form(""),
):
    values = {
        "operation_key": operation_key,
        "channel": channel,
        "direction": direction,
        "outcome": outcome,
        "occurred_on": occurred_on.strip(),
        "notes": notes.strip(),
        "task_action": task_action,
        "task_id": task_id,
        "version": version,
        "task_note": task_note.strip(),
        "due_date": due_date.strip(),
    }
    try:
        rules.operation_key(operation_key)
        occurred_on, notes = rules.contact_values(
            channel,
            direction,
            outcome,
            values["occurred_on"],
            values["notes"],
            today=studio_mod._today().isoformat(),
        )
        if task_action not in {"keep", "complete", "reschedule"}:
            raise rules.ActivityError("Choose keep, complete, or reschedule for the next action.")
        linked_task, parsed_version, clean_note, clean_date = None, None, "", ""
        if task_action != "keep":
            linked_task = rules.positive_id(task_id, "action identity")
            parsed_version, clean_note, clean_date = rules.task_change_values(
                task_action, version, values["task_note"], values["due_date"]
            )
        digest = rules.command_digest(
            {
                "prospect_id": prospect_id,
                "channel": channel,
                "direction": direction,
                "outcome": outcome,
                "occurred_on": occurred_on,
                "notes": notes,
                "task_action": task_action,
                "task_id": linked_task,
                "version": parsed_version,
                "task_note": clean_note,
                "due_date": clean_date,
            }
        )
        with db.tx() as con:
            commands.require_prospect(con, prospect_id)
            previous = con.execute(
                "SELECT * FROM prospect_contact_events WHERE operation_key=?", (operation_key,)
            ).fetchone()
            if previous:
                if previous["prospect_id"] != prospect_id or previous["request_digest"] != digest:
                    raise rules.ActivityError(
                        "This operation key already belongs to a different saved contact. Review the current history.",
                        409,
                    )
                return prospect_context.redirect_to_prospect(prospect_id, request)
            if linked_task is not None:
                commands.apply_task_change(
                    con,
                    prospect_id,
                    linked_task,
                    parsed_version,
                    task_action,
                    clean_note,
                    clean_date,
                    allow_retry=False,
                )
            commands.insert_contact(
                con,
                prospect_id,
                operation_key=operation_key,
                digest=digest,
                channel=channel,
                direction=direction,
                outcome=outcome,
                occurred_on=occurred_on,
                notes=notes,
                task_id=linked_task,
                task_action=task_action,
            )
    except rules.ActivityError as error:
        return _error(request, prospect_id, values, "contact", error)
    except sqlite3.IntegrityError:
        return _error(
            request,
            prospect_id,
            values,
            "contact",
            rules.ActivityError(
                "This contact could not be saved because the record changed. Review the current history and next action.",
                409,
            ),
        )
    return prospect_context.redirect_to_prospect(prospect_id, request)
