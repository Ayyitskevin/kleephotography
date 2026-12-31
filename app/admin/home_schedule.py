"""Home calendar, visit strip and headline use one studio-local read snapshot."""

import calendar
import datetime as dt
from contextlib import closing

from .. import db, scheduling


def _destination(row):
    if row["id"] is not None:
        return f"/admin/studio/projects/{row['id']}#job-heading"
    if row["project_id"] is None and row["client_id"] is None:
        return f"/admin/scheduling/booking/{row['booking_id']}/link"
    # A client-only visit or a conflicting client stamp needs manual review.
    return "/admin/scheduling/bookings"


def schedule(today: dt.date) -> dict:
    """Keep each confirmed visit. Collapse only a same-project, same-day date."""
    zone = scheduling._biz_tz()
    month_start = today.replace(day=1)
    through = today + dt.timedelta(days=14)
    end = max(
        today.replace(day=calendar.monthrange(today.year, today.month)[1]),
        through,
    ) + dt.timedelta(days=1)
    first_utc, end_utc = (
        scheduling._fmt_utc(dt.datetime.combine(day, dt.time.min, zone))
        for day in (month_start, end)
    )

    with closing(db.connect()) as con:
        con.execute("BEGIN")
        visits = con.execute(
            """SELECT b.id AS booking_id, b.project_id, b.client_id, b.start_utc,
                      p.id, COALESCE(p.title, e.name) AS title,
                      b.notes LIKE '%AERIAL PASS%' AS aerial,
                      (e.slug LIKE 're-%' AND trim(COALESCE(b.venue_address,''))='') AS missing_address
               FROM bookings b JOIN event_types e ON e.id=b.event_type_id
               LEFT JOIN projects p ON p.id=b.project_id
                 AND (b.client_id IS NULL OR b.client_id=p.client_id)
               WHERE b.status='confirmed' AND b.start_utc>=? AND b.start_utc<?
               ORDER BY b.start_utc, b.id""",
            (first_utc, end_utc),
        ).fetchall()
        dated = con.execute(
            """SELECT p.id, p.title, p.shoot_date
               FROM projects p WHERE p.status != 'archived'
                 AND p.shoot_date>=? AND p.shoot_date<? ORDER BY p.shoot_date,p.id""",
            (month_start.isoformat(), end.isoformat()),
        ).fetchall()

    entries = []
    booked = set()
    for row in visits:
        day = scheduling._parse_utc(row["start_utc"]).astimezone(zone).date()
        if row["id"] is not None:
            booked.add((row["id"], day))
        entries.append(
            (
                day,
                {
                    "id": row["id"],
                    "title": row["title"],
                    "url": _destination(row),
                    "start_utc": row["start_utc"],
                    "aerial": bool(row["aerial"]),
                    "missing_address": bool(row["missing_address"]),
                    "needs_link": row["project_id"] is None and row["client_id"] is None,
                },
            )
        )
    for row in dated:
        try:
            day = dt.date.fromisoformat(row["shoot_date"][:10])
        except (TypeError, ValueError):
            continue
        if (row["id"], day) in booked:
            continue
        entries.append(
            (
                day,
                {
                    "id": row["id"],
                    "title": row["title"],
                    "url": f"/admin/studio/projects/{row['id']}#job-heading",
                    "start_utc": None,
                    "aerial": False,
                    "missing_address": False,
                    "needs_link": False,
                },
            )
        )

    # The stable day sort keeps visits in UTC order, even across a repeated hour.
    horizon = []
    confirmed = dates = 0
    for day, item in sorted(entries, key=lambda entry: entry[0]):
        if not today <= day <= through:
            continue
        if item["start_utc"]:
            confirmed += 1
        else:
            dates += 1
        days_out = (day - today).days
        if days_out <= 7:
            horizon.append(dict(item, days_out=days_out, mon=day.strftime("%b"), day=day.day))

    return {
        "upcoming_n": dates,
        "confirmed_n": confirmed,
        "schedule_through": through.strftime("%b %-d"),
        "horizon_shoots": horizon,
        "mini_cal": {
            "weeks": calendar.Calendar(firstweekday=6).monthdayscalendar(today.year, today.month),
            "shoot_days": {d.day for d, _ in entries if d.month == today.month},
            "today_day": today.day,
            "month_label": today.strftime("%B %Y"),
        },
    }
