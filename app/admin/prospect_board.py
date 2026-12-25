"""Interactive Outbound Sales Kanban Board for solo photographer prospecting.

Fact-derived lanes over existing prospect, task, contact, outreach, and handoff records.
No SQL here — reads come from app.sales.queries and writes from app.sales.commands.
"""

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


def _board_template_ctx(
    *,
    q: str = "",
    specialty: str = "",
    show_held: bool = False,
    board_status: str = "",
    board_alert: dict | None = None,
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
    }


def _move_status_message(result: dict) -> str:
    label = rules.BOARD_LANE_MAP[result["to_lane"]]["label"]
    if not result["changed"]:
        return f"{result['business']} is already in {label}."
    if result["reopen"]:
        return f"Reopened {result['business']} — placed in {label} based on recorded history."
    return f"Moved {result['business']} to {label}."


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
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "admin/_prospect_board_alert.html",
                {"board_alert": alert},
                status_code=err.status,
                headers={
                    "X-Prospect-Board-Refusal": "1",
                    "HX-Retarget": "#prospect-board-alert",
                    "HX-Reswap": "innerHTML",
                },
            )
        ctx = _board_template_ctx(**filters, board_alert=alert)
        return templates.TemplateResponse(
            request, "admin/prospect_board.html", ctx, status_code=err.status
        )
    except rules.ActivityError as err:
        raise HTTPException(status_code=err.status, detail=str(err)) from None

    if _is_htmx(request):
        ctx = _board_template_ctx(**filters, board_status=_move_status_message(result))
        return templates.TemplateResponse(request, "admin/_prospect_board.html", ctx)

    return redirect_local(prospect_context.board_url(**filters))
