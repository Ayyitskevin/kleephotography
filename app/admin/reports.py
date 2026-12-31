import csv
import datetime as dt
import io
import logging

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .. import db, security
from ..render import templates
from ..sales.reporting import outbound_report
from . import common, home_context, studio
from .financials import _RANGE_LABELS, _RANGES, _range_bounds, _usd0
from .lookups import PROJECT_STATUSES

log = logging.getLogger("mise.admin.reports")
router = APIRouter(prefix="/admin/reports", dependencies=[Depends(security.require_admin)])


def _prior_bounds(key: str) -> tuple[str, str]:
    """(start, end) of the period immediately before the current one, for
    'vs prior' trend deltas. Mirrors financials._range_bounds shape."""
    today = studio._today()
    if key == "month":
        cur = today.replace(day=1)
        end = cur
        start = (
            dt.date(cur.year - 1, 12, 1) if cur.month == 1 else dt.date(cur.year, cur.month - 1, 1)
        )
    elif key == "ytd":
        start, end = dt.date(today.year - 1, 1, 1), dt.date(today.year, 1, 1)
    elif key == "lastyear":
        start, end = dt.date(today.year - 2, 1, 1), dt.date(today.year - 1, 1, 1)
    else:  # quarter
        q_start_month = 3 * ((today.month - 1) // 3) + 1
        end = dt.date(today.year, q_start_month, 1)
        pm = q_start_month - 3
        start = dt.date(today.year - 1, pm + 12, 1) if pm <= 0 else dt.date(today.year, pm, 1)
    return start.isoformat(), end.isoformat()


def _trend(cur: int, prior: int) -> dict:
    """Up/down/flat delta vs the prior period. Green up, clay down, muted flat."""
    if prior == 0:
        if cur == 0:
            return {"text": "—", "tone": "flat"}
        return {"text": "▲ new", "tone": "up"}
    pct = round(100 * (cur - prior) / prior)
    if pct > 0:
        return {"text": f"▲ {pct}%", "tone": "up"}
    if pct < 0:
        return {"text": f"▼ {abs(pct)}%", "tone": "down"}
    return {"text": "▬ 0%", "tone": "flat"}


@router.get("", response_class=HTMLResponse)
def reports(
    request: Request,
    period: str = Query("ytd", alias="range"),
    outbound: str = "",
    channel: str = "",
    offset: int = 0,
):
    """Read-only business analytics. Invoice payments are collected cash on this
    page; issued invoices are not bookings. Confirmed scheduling rows are counted
    separately. Inquiries give leads.
    The range pill (month/quarter/YTD/last-year — shared with the Income page)
    scopes the headline numbers; the funnel, top clients and engagement panels
    stay all-time pipeline snapshots. No writes, so nothing narrates to the
    Notion Activity Log."""
    if period not in _RANGE_LABELS:
        period = "ytd"
    r_start, r_end = _range_bounds(period)

    collected = db.one(
        """SELECT COALESCE(SUM(amount_cents), 0) AS cents, COUNT(*) AS n
           FROM payments WHERE created_at >= ? AND created_at < ?""",
        (r_start, r_end),
    )
    outstanding = common.open_invoice_balance()
    issued = db.one(
        """SELECT COUNT(*) AS n, COALESCE(SUM(total_cents), 0) AS cents
           FROM invoices
           WHERE status != 'draft' AND created_at >= ? AND created_at < ?""",
        (r_start, r_end),
    )
    bookings = db.one(
        """SELECT COUNT(*) AS n FROM bookings
           WHERE status='confirmed' AND created_at >= ? AND created_at < ?""",
        (r_start, r_end),
    )["n"]
    leads_range = db.one(
        """SELECT COUNT(*) AS n FROM inquiries
           WHERE created_at >= ? AND created_at < ?
             AND dismissed_at IS NULL""",
        (r_start, r_end),
    )["n"]

    # prior period (same kind, immediately before) for honest 'vs prior' deltas
    p_start, p_end = _prior_bounds(period)
    prior_collected = db.one(
        "SELECT COALESCE(SUM(amount_cents),0) AS cents FROM payments "
        "WHERE created_at >= ? AND created_at < ?",
        (p_start, p_end),
    )["cents"]
    prior_issued = db.one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total_cents),0) AS cents FROM invoices "
        "WHERE status != 'draft' AND created_at >= ? AND created_at < ?",
        (p_start, p_end),
    )
    prior_bookings = db.one(
        """SELECT COUNT(*) AS n FROM bookings
           WHERE status='confirmed' AND created_at >= ? AND created_at < ?""",
        (p_start, p_end),
    )["n"]
    prior_leads = db.one(
        "SELECT COUNT(*) AS n FROM inquiries WHERE created_at >= ? "
        "AND created_at < ? AND dismissed_at IS NULL",
        (p_start, p_end),
    )["n"]

    avg_val = round(issued["cents"] / issued["n"]) if issued["n"] else 0
    prior_avg = round(prior_issued["cents"] / prior_issued["n"]) if prior_issued["n"] else 0
    kpis = [
        {
            "label": "Revenue",
            "value": _usd0(collected["cents"]),
            "trend": _trend(collected["cents"], prior_collected),
        },
        {
            "label": "Confirmed bookings",
            "value": str(bookings),
            "trend": _trend(bookings, prior_bookings),
        },
        {"label": "Avg invoice", "value": _usd0(avg_val), "trend": _trend(avg_val, prior_avg)},
        {
            "label": "New leads",
            "value": str(leads_range),
            "trend": _trend(leads_range, prior_leads),
        },
    ]

    # rolling 12-month collected revenue (Python buckets so empty months show 0).
    # Twelve months wrap the calendar, so the label carries the year the two
    # six-month reels can leave off. The template sizes the bars from chart_max,
    # so no per-month percentage is asked for here — one bar-height rule.
    chart, chart_max = common.month_money_series(
        studio._today(), 12, lambda m: m.strftime("%b %y"), bars=False
    )

    # pipeline: projects by status with booked (non-draft) invoice value, plus
    # the longest-sitting project per stage. stage_changed_at (migration 032) is
    # set on every advance, so this is true time-in-stage; COALESCE to created_at
    # covers rows that haven't moved since the column was added / since creation.
    pstat = {
        r["status"]: r
        for r in db.all_(
            """SELECT p.status,
                  COUNT(DISTINCT p.id) AS n,
                  COALESCE(SUM(CASE WHEN i.status != 'draft'
                                    THEN i.total_cents ELSE 0 END), 0) AS cents,
                  CAST(MAX(julianday('now')
                           - julianday(COALESCE(p.stage_changed_at, p.created_at)))
                       AS INT) AS oldest_days
           FROM projects p LEFT JOIN invoices i ON i.project_id = p.id
           GROUP BY p.status"""
        )
    }

    def _cur(s, k):
        return pstat[s][k] if s in pstat else 0

    # Current stage snapshot. Later stages are also counted in earlier bars
    # because moves are forward-only. That is not evidence someone passed
    # through each stage, and archived is not treated as lost.
    funnel_stages = [s for s in PROJECT_STATUSES if s != "archived"]
    total_active = sum(_cur(s, "n") for s in funnel_stages)
    funnel = []
    prev_reach = None
    for i, s in enumerate(funnel_stages):
        reach = sum(_cur(funnel_stages[j], "n") for j in range(i, len(funnel_stages)))
        funnel.append(
            {
                "status": s,
                "current": _cur(s, "n"),
                "cents": _cur(s, "cents"),
                "reach": reach,
                "pct": round(100 * reach / total_active) if total_active else 0,
                "conv": (round(100 * reach / prev_reach) if prev_reach else None),
                "oldest_days": _cur(s, "oldest_days"),
            }
        )
        prev_reach = reach

    won = _cur("project_closed", "n")
    archived = {"n": _cur("archived", "n"), "cents": _cur("archived", "cents")}
    total_all = total_active + archived["n"]
    win_rate = round(100 * won / total_all) if total_all else 0

    # leads & conversion (all-time)
    leads_total = db.one("SELECT COUNT(*) AS n FROM inquiries WHERE dismissed_at IS NULL")["n"]
    leads_converted = db.one(
        "SELECT COUNT(*) AS n FROM inquiries "
        "WHERE converted_at IS NOT NULL AND dismissed_at IS NULL"
    )["n"]
    conv_rate = round(100 * leads_converted / leads_total) if leads_total else 0
    leads_by_kind = db.all_(
        """SELECT COALESCE(kind, 'contact') AS kind, COUNT(*) AS n
           FROM inquiries WHERE dismissed_at IS NULL
           GROUP BY COALESCE(kind, 'contact')
           ORDER BY n DESC"""
    )
    # Where leads come FROM (revenue roadmap item 3). Answered is split from
    # unanswered so the share is honest: 6 of 40 saying "Google" is a hint, not
    # a landslide. Values are constrained to REFERRAL_SOURCES at the form
    # handlers, so this GROUP BY can never sprout attacker-typed rows.
    leads_by_source = db.all_(
        """SELECT referral_source AS source, COUNT(*) AS n
           FROM inquiries
           WHERE dismissed_at IS NULL AND referral_source IS NOT NULL
           GROUP BY referral_source ORDER BY n DESC"""
    )
    leads_unattributed = db.one(
        "SELECT COUNT(*) AS n FROM inquiries WHERE dismissed_at IS NULL AND referral_source IS NULL"
    )["n"]

    # delivery & engagement (all-time)
    delivery = {
        "galleries": db.one("SELECT COUNT(*) AS n FROM galleries")["n"],
        "delivered": db.one("SELECT COUNT(*) AS n FROM projects WHERE status='project_closed'")[
            "n"
        ],
        "downloads": db.one("SELECT COUNT(*) AS n FROM downloads")["n"],
        "emails": db.one("SELECT COUNT(DISTINCT email) AS n FROM visitors WHERE email IS NOT NULL")[
            "n"
        ],
        "submissions": db.one("SELECT COUNT(*) AS n FROM form_submissions")["n"],
    }

    # Top clients by lifetime cash collected (all-time). Cash from payments is the
    # truth (R21); n_paid_projects counts distinct projects that actually paid, so
    # >=2 flags a repeat booker. Only paying clients appear — it's a value table.
    top_clients = db.all_(
        """SELECT c.id, c.name, c.company,
                  COALESCE(SUM(pm.amount_cents), 0) AS collected_cents,
                  COUNT(DISTINCT i.project_id) AS n_paid_projects,
                  MAX(pm.created_at) AS last_paid
           FROM clients c
           JOIN projects p ON p.client_id = c.id
           JOIN invoices i ON i.project_id = p.id
           JOIN payments pm ON pm.invoice_id = i.id
           GROUP BY c.id
           ORDER BY collected_cents DESC, last_paid DESC
           LIMIT 10"""
    )

    ranges = [{"key": k, "label": lbl, "on": k == period} for k, lbl in _RANGES]

    return templates.TemplateResponse(
        request,
        "admin/reports.html",
        {
            "range": period,
            "range_label": _RANGE_LABELS[period],
            "ranges": ranges,
            "outbound": outbound_report(r_start, r_end, outbound, channel, offset),
            "prospect_work": home_context._ctx_prospect_work(studio._today().isoformat())[1],
            "collected": collected,
            "outstanding": outstanding,
            "issued": issued,
            "leads_range": leads_range,
            "kpis": kpis,
            "chart": chart,
            "chart_max": chart_max,
            "funnel": funnel,
            "win_rate": win_rate,
            "won": won,
            "archived": archived,
            "total_active": total_active,
            "leads_total": leads_total,
            "leads_converted": leads_converted,
            "conv_rate": conv_rate,
            "leads_by_kind": leads_by_kind,
            "leads_by_source": leads_by_source,
            "leads_unattributed": leads_unattributed,
            "delivery": delivery,
            "top_clients": top_clients,
        },
    )


@router.get("/revenue.csv", response_class=PlainTextResponse)
def revenue_csv():
    """Collected cash per month, all-time — for the accountant/spreadsheet.

    Reads common.collected_by_month rather than re-issuing the query. The comment
    below used to promise "the same wall-clock bucketing as the on-page chart";
    it was a second copy of that SQL keeping the promise by hand, which is how
    the earlier three copies drifted (see month_money_series). Now the file the
    accountant receives and the chart on screen cannot disagree, because there
    is one query."""
    by_ym = common.collected_by_month()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["month", "collected_usd"])
    for month in sorted(by_ym):
        w.writerow([month, f"{by_ym[month]['cents'] / 100:.2f}"])
    return buf.getvalue()
