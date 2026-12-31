"""Read-only list of studio records that disagree. Nothing here writes."""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from .. import db, security
from ..render import templates

router = APIRouter(prefix="/admin", dependencies=[Depends(security.require_admin)])

PAGE = 50
_CAP = 200


def _rows(sql: str, params: tuple = ()) -> tuple[list, bool]:
    found = db.all_(sql + f" LIMIT {_CAP + 1}", params)
    return found[:_CAP], len(found) > _CAP


def discrepancies() -> tuple[list[dict], bool]:
    """Every row is something to review. A consistent studio returns none."""
    rows: list[dict] = []
    capped = False

    def take(sql: str, params: tuple = ()):
        nonlocal capped
        found, overflow = _rows(sql, params)
        capped = capped or overflow
        return found

    for r in take(
        """SELECT g.id, g.title, p.id AS project_id, p.title AS project_title
           FROM galleries g JOIN projects p ON p.id=g.project_id
           WHERE p.gallery_id IS NULL
           ORDER BY g.id"""
    ):
        rows.append(
            {
                "reason": "No primary gallery",
                "detail": f"{r['title']} is linked to {r['project_title']}, which has no primary gallery.",
                "href": f"/admin/studio/projects/{r['project_id']}",
                "label": "Open project",
            }
        )
    for r in take(
        """SELECT g.id, g.title, p.id AS project_id, p.title AS project_title
           FROM galleries g JOIN projects p ON p.id=g.project_id
           WHERE p.gallery_id IS NOT NULL AND p.gallery_id != g.id
           ORDER BY g.id"""
    ):
        rows.append(
            {
                "reason": "Additional gallery",
                "detail": f"{r['title']} is an extra gallery on {r['project_title']}. The primary link is unchanged.",
                "href": f"/admin/galleries/{r['id']}",
                "label": "Open gallery",
            }
        )
    for r in take(
        """SELECT p.id, p.title, p.gallery_id
           FROM projects p
           WHERE p.gallery_id IS NOT NULL
             AND NOT EXISTS (
               SELECT 1 FROM galleries g WHERE g.id=p.gallery_id AND g.project_id=p.id
             )
           ORDER BY p.id"""
    ):
        rows.append(
            {
                "reason": "Primary points elsewhere",
                "detail": f"{r['title']} names gallery {r['gallery_id']}, which does not point back.",
                "href": f"/admin/studio/projects/{r['id']}",
                "label": "Open project",
            }
        )
    for r in take(
        """SELECT g.id, g.title, c.name AS gallery_client, pc.name AS project_client
           FROM galleries g
           JOIN projects p ON p.id=g.project_id
           JOIN clients c ON c.id=g.client_id
           JOIN clients pc ON pc.id=p.client_id
           WHERE g.client_id != p.client_id
           ORDER BY g.id"""
    ):
        rows.append(
            {
                "reason": "Client mismatch",
                "detail": f"{r['title']} is filed under {r['gallery_client']}, while its project is {r['project_client']}.",
                "href": f"/admin/galleries/{r['id']}",
                "label": "Open gallery",
            }
        )
    for r in take(
        """SELECT bp.id, bp.amount_cents, b.id AS booking_id, b.name
           FROM booking_payments bp JOIN bookings b ON b.id=bp.booking_id
           WHERE b.client_id IS NULL AND b.project_id IS NULL
           ORDER BY bp.id"""
    ):
        dollars, cents = divmod(r["amount_cents"], 100)
        rows.append(
            {
                "reason": "Unallocated booking receipt",
                "detail": f"${dollars:,}.{cents:02d} from {r['name']} is not linked to a client or project.",
                "href": "/admin/scheduling/bookings",
                "label": "Open bookings",
            }
        )
    for r in take(
        """SELECT g.id, g.title FROM galleries g
           WHERE g.type='gallery' AND g.published=1
             AND NOT EXISTS (
               SELECT 1 FROM assets a WHERE a.gallery_id=g.id AND a.status='ready'
             )
           ORDER BY g.id"""
    ):
        rows.append(
            {
                "reason": "Published without ready files",
                "detail": f"{r['title']} is published and has no ready asset.",
                "href": f"/admin/galleries/{r['id']}",
                "label": "Open gallery",
            }
        )
    for r in take(
        """SELECT g.id, g.title, COUNT(*) AS n
           FROM galleries g JOIN assets a ON a.gallery_id=g.id
           WHERE g.published=1 AND a.status='failed'
           GROUP BY g.id ORDER BY g.id"""
    ):
        rows.append(
            {
                "reason": "Failed processing",
                "detail": f"{r['title']} has {r['n']} failed asset{'s' if r['n'] != 1 else ''}.",
                "href": f"/admin/galleries/{r['id']}",
                "label": "Open gallery",
            }
        )
    for r in take(
        """SELECT s.id, s.name, s.proof_target, g.id AS gallery_id, g.title,
                  (SELECT COUNT(*) FROM assets a WHERE a.section_id=s.id) AS n
           FROM sections s JOIN galleries g ON g.id=s.gallery_id
           WHERE s.proof_target > 0
             AND s.proof_target > (SELECT COUNT(*) FROM assets a WHERE a.section_id=s.id)
           ORDER BY s.id"""
    ):
        rows.append(
            {
                "reason": "Target cannot be met",
                "detail": f"{r['title']} / {r['name']} asks for {r['proof_target']} from {r['n']} frames.",
                "href": f"/admin/galleries/{r['gallery_id']}",
                "label": "Open gallery",
            }
        )
    for r in take(
        """SELECT p.id, p.title, i.id AS invoice_id, i.title AS invoice_title
           FROM projects p JOIN invoices i ON i.project_id=p.id
           WHERE p.status='archived' AND i.status IN ('sent','viewed','deposit_paid')
           ORDER BY i.id"""
    ):
        rows.append(
            {
                "reason": "Open invoice on archived project",
                "detail": f"{r['invoice_title']} is still open on archived {r['title']}.",
                "href": f"/admin/studio/invoices/{r['invoice_id']}",
                "label": "Open invoice",
            }
        )
    for r in take(
        """SELECT p.id, p.title, t.id AS task_id, t.title AS task_title
           FROM projects p JOIN tasks t ON t.project_id=p.id
           WHERE p.status='archived' AND t.done=0
           ORDER BY t.id"""
    ):
        rows.append(
            {
                "reason": "Open task on archived project",
                "detail": f"{r['task_title']} is still open on archived {r['title']}.",
                "href": "/admin/tasks",
                "label": "Open tasks",
            }
        )
    return rows, capped


@router.get("/integrity", response_class=HTMLResponse)
def integrity(request: Request, offset: int = Query(0, ge=0)):
    rows, capped = discrepancies()
    page = rows[offset : offset + PAGE]
    return templates.TemplateResponse(
        request,
        "admin/integrity.html",
        {
            "rows": page,
            "total": len(rows),
            "offset": offset,
            "page": PAGE,
            "next_offset": offset + PAGE if offset + PAGE < len(rows) else None,
            "capped": len(rows) >= _CAP,
        },
    )
