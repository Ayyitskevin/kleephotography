"""Validated review and board navigation. Origin selects a return view, never a write target."""

import re
from urllib.parse import urlencode

from fastapi import HTTPException

from .. import specialties
from ..redirects import redirect_local
from ..sales import rules

REVIEW_QUEUES = {
    "due": "Due & overdue",
    "replies": "Replies to review",
    "upcoming": "Upcoming",
    "unplanned": "Needs next step",
    "quiet": f"Waiting {rules.QUIET_DAYS}+ days",
}


def review_context(request):
    review = request.query_params.get("review", "")
    if review not in REVIEW_QUEUES:
        return {}
    q = request.query_params.get("q", "").strip()[:200]
    params = {"review": review, "q": q}
    context = {}
    # Navigation only: never accept an arbitrary return URL or use this id for writes.
    if "review_origin" in request.query_params:
        origin = request.query_params["review_origin"]
        if not re.fullmatch(r"[0-9]{1,18}", origin) or int(origin) < 1:
            return {}
        context["review_origin"] = int(origin)
        params["review_origin"] = str(int(origin))
    return {**context, "review_query": "?" + urlencode(params), "review_params": params}


def board_url(*, q: str = "", specialty: str = "", show_held: bool = False) -> str:
    params = {}
    clean_q = (q or "").strip()[:200]
    if clean_q:
        params["q"] = clean_q
    if specialty in specialties.SPECIALTIES:
        params["specialty"] = specialty
    if show_held:
        params["show_held"] = "1"
    base = "/admin/studio/prospects/board"
    return f"{base}?{urlencode(params)}" if params else base


def board_context(request) -> dict:
    """Validated return context when an operator opens a form from the Outbound Sales Board."""
    if request.query_params.get("board") != "1":
        return {}
    q = request.query_params.get("q", "").strip()[:200]
    specialty = request.query_params.get("specialty", "")
    if specialty not in specialties.SPECIALTIES:
        specialty = ""
    show_held = request.query_params.get("show_held") == "1"
    params = {"board": "1"}
    if q:
        params["q"] = q
    if specialty:
        params["specialty"] = specialty
    if show_held:
        params["show_held"] = "1"
    return {
        "board_return": board_url(q=q, specialty=specialty, show_held=show_held),
        "board_query": "?" + urlencode(params),
    }


def redirect_to_prospect(prospect_id, request=None):
    """Back to this prospect. Only a numeric id may be part of the path.

    Anything else, including a scheme or a backslash host, stays on the list.
    ``redirect_local`` still refuses a target that is not a same-site path.
    """
    default = "/admin/studio/prospects"
    if isinstance(prospect_id, bool) or not isinstance(prospect_id, int):
        return redirect_local(default)
    if request is not None and (context := review_context(request)):
        return redirect_local(
            default
            + "/review-work"
            + context["review_query"]
            + f"&prospect_id={context.get('review_origin', prospect_id)}"
        )
    if request is not None and (bctx := board_context(request)):
        try:
            return redirect_local(f"{default}/{prospect_id}{bctx['board_query']}")
        except HTTPException:
            return redirect_local(default)
    try:
        return redirect_local(f"{default}/{prospect_id}")
    except HTTPException:
        return redirect_local(default)
