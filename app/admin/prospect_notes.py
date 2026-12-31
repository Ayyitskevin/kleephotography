"""Private prospect observations. Append and correct without recording contact."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Request
from fastapi.responses import HTMLResponse

from .. import db, security
from ..redirects import redirect_local
from ..render import templates
from ..sales import commands, rules
from . import prospect_context

RowId = Annotated[int, Path(ge=1, le=999_999_999_999_999_999)]
ROOT = "/admin/studio/prospects"
router = APIRouter(prefix=ROOT, dependencies=[Depends(security.require_admin)])


def _links(request, prospect_id):
    review = prospect_context.review_context(request)
    if review:
        query = review["review_query"]
        selected = review.get("review_origin", prospect_id)
        url = f"{ROOT}/review-work{query}&prospect_id={selected}"
    else:
        query = prospect_context.board_context(request).get("board_query", "")
        url = f"{ROOT}/{prospect_id}{query}"
    return query, url + ("&" if query else "?") + "history=note#prospect-history-heading"


def _form(request, prospect_id, target, *, key, body="", error=None):
    prospect = db.one("SELECT business FROM prospects WHERE id=?", (prospect_id,))
    if not prospect:
        raise HTTPException(404, "Prospect unavailable.")
    original = None
    if target is not None:
        original = db.one(
            "SELECT id,body,recorded_at FROM prospect_notes WHERE prospect_id=? AND id=?",
            (prospect_id, target),
        )
        if not original:
            raise HTTPException(404, "Original note unavailable for this prospect.")
    query, back = _links(request, prospect_id)
    return templates.TemplateResponse(
        request,
        "admin/prospect_note.html",
        {
            "prospect": prospect,
            "prospect_id": prospect_id,
            "original": original,
            "operation_key": key,
            "body": body,
            "note_query": query,
            "back": back,
            "error": str(error) if error else "",
            "conflict": error and error.status == 409,
        },
        status_code=error.status if error else 200,
        headers={"Cache-Control": "no-store"},
    )


def _save(request, prospect_id, key, body, target=None):
    try:
        commands.add_note(prospect_id, body=body, operation_key=key, correction_of_id=target)
    except rules.ActivityError as exc:
        return _form(request, prospect_id, target, key=key, body=body, error=exc)
    return redirect_local(_links(request, prospect_id)[1])


@router.post("/{prospect_id}/notes")
def new_note(
    request: Request,
    prospect_id: RowId,
    operation_key: str = Form(""),
    body: str = Form(""),
):
    return _save(request, prospect_id, operation_key, body)


@router.get("/{prospect_id}/notes/{note_id}/correct", response_class=HTMLResponse)
def correction_form(request: Request, prospect_id: RowId, note_id: RowId):
    return _form(request, prospect_id, note_id, key=uuid.uuid4().hex)


@router.post("/{prospect_id}/notes/{note_id}/correct")
def correct_note(
    request: Request,
    prospect_id: RowId,
    note_id: RowId,
    operation_key: str = Form(""),
    body: str = Form(""),
):
    return _save(request, prospect_id, operation_key, body, note_id)
