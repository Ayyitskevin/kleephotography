"""Home and Calendar use the same confirmed bookings and manual project dates."""

import calendar
import datetime as dt
from contextlib import closing
from typing import NamedTuple

from .. import db, scheduling


def _destination(row):
    if row["id"] is not None:
        anchor = f"visit-{row['booking_id']}" if row["upcoming"] else "job-heading"
        return f"/admin/studio/projects/{row['id']}#{anchor}"
    if row["project_id"] is None and row["client_id"] is None:
        return f"/admin/scheduling/booking/{row['booking_id']}/link"
    # A client-only visit or a conflicting client stamp needs manual review.
    return "/admin/scheduling/bookings"


class ScheduleEntry(NamedTuple):
    day: dt.date
    item: dict
    calendar_label: str


def _visit_rows(con, first_utc, end_utc):
    return con.execute(
        """SELECT b.id AS booking_id, b.project_id, b.client_id, b.start_utc,
                  COALESCE(datetime(b.end_utc),b.end_utc) > datetime('now') AS upcoming,
                  b.name AS booked_by, e.name AS event_name,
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


def calendar_entries(first: dt.date, end: dt.date) -> list[ScheduleEntry]:
    """Read one half-open interval in studio time. Only deduplicate a matching job date."""
    zone = scheduling._biz_tz()
    # A timestamp with an explicit offset can be dated a day either side of UTC.
    # Pad both edge dates, keep the range indexable and test exact studio days below.
    first_utc, end_utc = (
        dt.datetime.combine(day, dt.time.min, zone).astimezone(dt.UTC).date()
        for day in (first, end)
    )

    with closing(db.connect()) as con:
        con.execute("BEGIN")
        visits = _visit_rows(
            con,
            (first_utc - dt.timedelta(days=1)).isoformat(),
            (end_utc + dt.timedelta(days=2)).isoformat(),
        )
        dated = con.execute(
            """SELECT p.id, p.title, p.shoot_date, COALESCE(NULLIF(c.company,''), c.name) AS who
               FROM projects p JOIN clients c ON c.id=p.client_id WHERE p.status != 'archived'
                 AND p.shoot_date>=? AND p.shoot_date<? ORDER BY p.shoot_date,p.id""",
            (first.isoformat(), end.isoformat()),
        ).fetchall()

    entries = []
    booked = set()
    for row in visits:
        try:
            start = dt.datetime.fromisoformat(row["start_utc"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=dt.UTC)
            local = start.astimezone(zone)
        except (TypeError, ValueError):
            continue
        day = local.date()
        if not first <= day < end:
            continue
        label = f"{local:%H:%M} {row['event_name']} · {row['booked_by']}"
        if row["id"] is not None:
            booked.add((row["id"], day))
            label += f" · {row['title']}"
        entries.append(
            ScheduleEntry(
                day,
                {
                    "id": row["id"],
                    "title": row["title"],
                    "url": _destination(row),
                    "start_utc": scheduling._fmt_utc(start),
                    "aerial": bool(row["aerial"]),
                    "missing_address": bool(row["missing_address"]),
                    "needs_link": row["project_id"] is None and row["client_id"] is None,
                },
                label,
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
            ScheduleEntry(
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
                f"Project date · {row['title']}" + (f" · {row['who']}" if row["who"] else ""),
            )
        )

    # Keep visits in UTC order across repeated hours. Untimed dates go last.
    return sorted(entries, key=lambda e: (e.day, e.item["start_utc"] is None, e.item["start_utc"]))


def schedule(today: dt.date) -> dict:
    month_start = today.replace(day=1)
    through = today + dt.timedelta(days=14)
    end = max(
        today.replace(day=calendar.monthrange(today.year, today.month)[1]),
        through,
    ) + dt.timedelta(days=1)
    entries = calendar_entries(month_start, end)
    horizon = []
    confirmed = dates = 0
    for day, item, _ in entries:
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
            "shoot_days": {entry.day.day for entry in entries if entry.day.month == today.month},
            "today_day": today.day,
            "month_label": today.strftime("%B %Y"),
        },
    }
