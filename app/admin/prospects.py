"""Manual outbound prospect capture. No inquiry, client, project or sender writes."""

import re
from contextlib import closing

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import audit, db, security, specialties
from ..render import templates
from ..sales import rules
from ..validation import valid_email
from . import prospect_context, prospect_followups

router = APIRouter(prefix="/admin/studio/prospects", dependencies=[Depends(security.require_admin)])
QUALIFICATIONS = rules.QUALIFICATIONS
LIMITS = {
    "business": 200,
    "contact_name": 200,
    "email": 254,
    "phone": 40,
    "source": 200,
    "notes": 4000,
}
IDENTITY_FIELDS = ("business", "contact_name", "email", "phone")
FIELDS = (*IDENTITY_FIELDS, "specialty", "source", "qualification", "notes")
PAGE_SIZE = 50


def _form_values(
    business: str = Form(""),
    contact_name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    specialty: str = Form(""),
    source: str = Form(""),
    qualification: str = Form("unreviewed"),
    notes: str = Form(""),
) -> dict:
    return {
        "business": business.strip(),
        "contact_name": contact_name.strip(),
        "email": email.strip(),
        "phone": phone.strip(),
        "specialty": specialty,
        "source": source.strip(),
        "qualification": qualification,
        "notes": notes.strip(),
    }


def _validate(values: dict) -> str | None:
    if not values["business"] or not values["source"]:
        return "Enter a business or venue and where you found it."
    for field, limit in LIMITS.items():
        if len(values[field]) > limit:
            return f"{field.replace('_', ' ').capitalize()} must be {limit} characters or fewer."
    if any("\x00" in v for v in values.values()):
        return "Remove the invalid character from the form."
    if values["specialty"] and values["specialty"] not in specialties.SPECIALTIES:
        return "Choose one of the listed photography specialties."
    if values["qualification"] not in QUALIFICATIONS:
        return "Choose one of the listed qualifications."
    if values["email"] and not valid_email(values["email"]):
        return "Enter a complete email address, or leave it blank."
    phone = values["phone"]
    if phone and (
        not re.fullmatch(r"\+?[0-9 ()\-.]+", phone)
        or not 10 <= len(re.sub(r"[^0-9]", "", phone)) <= 15
    ):
        return "Use a 10-digit US phone or a country-code number; put extensions in notes."
    return None


def _matches(con, values: dict, exclude_id: int | None = None) -> list[dict]:
    """Compare legacy records without rewriting them or assuming client means paid.

    Exact normalized email, phone, or business + contact matches block capture.
    A small solo CRM can scan these columns; imports need an indexed identity model.
    Archived/converted inquiries still count, preserving their conversation history.
    """
    email = rules.text_key(values["email"])
    phone = rules.phone_key(values["phone"])
    business = rules.text_key(values["business"])
    name = rules.text_key(values["contact_name"])
    sources = (
        (
            "Outbound prospect",
            "SELECT id, business, contact_name, email, phone FROM prospects",
            "/admin/studio/prospects/",
        ),
        (
            "Client record",
            "SELECT id, company AS business, name AS contact_name, email, phone FROM clients",
            "/admin/studio/clients/",
        ),
        (
            "Inbound inquiry",
            "SELECT id, business, name AS contact_name, email, phone, converted_at, dismissed_at FROM inquiries",
            "/admin/inbox?",
        ),
    )
    found = []
    for kind, sql, prefix in sources:
        for row in con.execute(sql):
            if kind == "Outbound prospect" and row["id"] == exclude_id:
                continue
            reasons = []
            if email and email == rules.text_key(row["email"]):
                reasons.append("same email")
            if phone and phone == rules.phone_key(row["phone"]):
                reasons.append("same phone")
            if business == rules.text_key(row["business"]) and name == rules.text_key(
                row["contact_name"]
            ):
                reasons.append("same business and contact")
            if reasons:
                href = f"{prefix}{row['id']}"
                if kind == "Inbound inquiry":
                    tab = "archived" if row["converted_at"] or row["dismissed_at"] else "all"
                    href = f"{prefix}tab={tab}&sel={row['id']}"
                found.append(
                    {
                        "kind": kind,
                        "label": row["business"] or row["contact_name"],
                        "contact": row["contact_name"],
                        "href": href,
                        "reason": ", ".join(reasons),
                    }
                )
    return found


def _form(
    request,
    values,
    *,
    prospect_id=None,
    error=None,
    matches=(),
    reviewed=False,
    status=200,
    expected_qualification=None,
):
    activity = {}
    if prospect_id:
        activity = prospect_followups.detail_context(prospect_id)
        activity["history"] = prospect_followups.history_context(request, prospect_id)
    return templates.TemplateResponse(
        request,
        "admin/prospect_form.html",
        {
            **activity,
            **(prospect_context.review_context(request) if prospect_id else {}),
            **(prospect_context.board_context(request) if prospect_id else {}),
            "values": values,
            "prospect_id": prospect_id,
            "expected_qualification": (
                expected_qualification
                if expected_qualification is not None
                else values.get("qualification", "")
            ),
            "error": error,
            "matches": matches,
            "reviewed": reviewed,
            "qualifications": QUALIFICATIONS,
            "specialties": specialties.SPECIALTIES,
        },
        status_code=status,
    )


@router.get("", response_class=HTMLResponse)
def prospect_list(request: Request, q: str = "", page: int = 1):
    q = q.strip()[:200]
    page = max(1, page)
    where = "instr(lower(business || ' ' || contact_name || ' ' || email || ' ' || phone), lower(?)) > 0"
    total = db.one(f"SELECT COUNT(*) AS n FROM prospects WHERE {where}", (q,))["n"]
    page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    rows = db.all_(
        f"SELECT *, (SELECT h.project_id FROM prospect_handoffs h WHERE h.prospect_id=prospects.id) AS linked_project_id "
        f"FROM prospects WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (q, PAGE_SIZE, (page - 1) * PAGE_SIZE),
    )
    return templates.TemplateResponse(
        request,
        "admin/prospects.html",
        {
            "prospects": rows,
            "q": q,
            "page": page,
            "total": total,
            "has_next": page * PAGE_SIZE < total,
            "qualifications": QUALIFICATIONS,
            "specialties": specialties.SPECIALTIES,
        },
    )


@router.get("/new", response_class=HTMLResponse)
def new_prospect(request: Request):
    return _form(request, {"qualification": "unreviewed"})


@router.post("/review", response_class=HTMLResponse)
def review_prospect(request: Request, values: dict = Depends(_form_values)):
    if error := _validate(values):
        return _form(request, values, error=error, status=400)
    with closing(db.connect()) as con:
        matches = _matches(con, values)
    return _form(request, values, matches=matches, reviewed=True)


@router.post("")
def create_prospect(request: Request, values: dict = Depends(_form_values)):
    if error := _validate(values):
        return _form(request, values, error=error, status=400)
    # The review page is advisory; the authoritative check is under the write lock.
    with db.tx() as con:
        matches = _matches(con, values)
        if matches:
            return _form(request, values, matches=matches, reviewed=True, status=409)
        pid = con.execute(
            "INSERT INTO prospects (business, contact_name, email, phone, specialty, source, "
            "qualification, notes, business_key, contact_key, email_key, phone_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                *(values[field] for field in FIELDS),
                rules.text_key(values["business"]),
                rules.text_key(values["contact_name"]),
                rules.text_key(values["email"]) or None,
                rules.phone_key(values["phone"]) or None,
            ),
        ).lastrowid
        audit.log(con, "prospect", pid, "create", diff=values)
    return prospect_context.redirect_to_prospect(pid)


@router.get("/{prospect_id}", response_class=HTMLResponse)
def prospect_detail(request: Request, prospect_id: int):
    row = db.get_or_404("SELECT * FROM prospects WHERE id=?", (prospect_id,))
    return _form(request, dict(row), prospect_id=prospect_id)


@router.post("/{prospect_id}")
def update_prospect(
    request: Request,
    prospect_id: int,
    values: dict = Depends(_form_values),
    expected_qualification: str = Form(""),
):
    if error := _validate(values):
        return _form(
            request,
            values,
            prospect_id=prospect_id,
            error=error,
            status=400,
            expected_qualification=expected_qualification or values.get("qualification", ""),
        )
    with db.tx() as con:
        old = con.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        if old is None:
            raise HTTPException(status_code=404, detail="Prospect not found")
        if (
            expected_qualification
            and expected_qualification in QUALIFICATIONS
            and old["qualification"] != expected_qualification
        ):
            return _form(
                request,
                values,
                prospect_id=prospect_id,
                error=(
                    f"This prospect’s qualification changed in another tab "
                    f"(now {QUALIFICATIONS[old['qualification']]}). "
                    "Your entries are preserved; review and submit again to confirm."
                ),
                status=409,
                expected_qualification=old["qualification"],
            )
        # A later inbound inquiry must not prevent updating research/qualification.
        # Changing identity does require checking all records again.
        if any(values[field] != old[field] for field in IDENTITY_FIELDS):
            matches = _matches(con, values, exclude_id=prospect_id)
            if matches:
                return _form(
                    request,
                    values,
                    prospect_id=prospect_id,
                    matches=matches,
                    status=409,
                    expected_qualification=old["qualification"],
                )
        con.execute(
            "UPDATE prospects SET business=?, contact_name=?, email=?, phone=?, specialty=?, "
            "source=?, qualification=?, notes=?, business_key=?, contact_key=?, email_key=?, "
            "phone_key=?, updated_at=datetime('now') WHERE id=?",
            (
                *(values[field] for field in FIELDS),
                rules.text_key(values["business"]),
                rules.text_key(values["contact_name"]),
                rules.text_key(values["email"]) or None,
                rules.phone_key(values["phone"]) or None,
                prospect_id,
            ),
        )
        audit.log(
            con,
            "prospect",
            prospect_id,
            "update",
            diff={
                field: [old[field], value] for field, value in values.items() if old[field] != value
            },
        )
    return prospect_context.redirect_to_prospect(prospect_id, request)
