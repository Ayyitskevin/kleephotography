"""Calendly-style scheduling engine — pure-ish logic over the scheduler tables.

Responsibilities:
  * generate open time slots for an event type on a given local day, honouring
    weekly availability, date overrides, duration, slot step, buffers, minimum
    notice, per-day cap, and the booking window;
  * claim a slot atomically so two concurrent visitors cannot double-book.

Time model (see migration 033): availability is authored in business-local
minutes-from-midnight; booking instants are stored UTC. All wall-clock -> UTC
conversion happens here via zoneinfo, so DST is correct without stored offsets.

The claim path uses an explicit ``BEGIN IMMEDIATE`` transaction: the write lock
is taken BEFORE the open-slot re-check, which is what makes the check-then-insert
race-safe under SQLite/WAL (a second writer blocks on the lock, then re-checks and
sees the slot gone). Never trust a slot the client submits — ``book`` re-derives
the day's open slots inside the transaction and rejects anything not in that set.
"""

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from . import booking_links, config, db, gcal, jobs, security

log = logging.getLogger("mise.scheduling")

_UTC = dt.UTC


def _pending_ttl() -> str:
    """SQLite datetime modifier for the payment-hold window.

    The conflict queries treat a pending_payment hold as occupying its slot only
    while it is younger than this — so an abandoned checkout releases its slot
    the moment the window passes, exactly, without waiting for the hourly sweep
    (which merely tidies the expired rows afterwards)."""
    return f"-{config.BOOKING_PAY_TTL_MIN} minutes"


class SlotTaken(Exception):
    """Raised when a slot is no longer bookable (gone, blocked, or out of policy)."""


class CalendarUnavailable(Exception):
    """Raised when Google Calendar is connected under strict policy but free/busy failed."""


def _biz_tz() -> ZoneInfo:
    return ZoneInfo(config.TIMEZONE)


def _display_tz(name: str) -> ZoneInfo:
    """Visitor's tz for labels, falling back to business tz on anything invalid."""
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return _biz_tz()


def _parse_utc(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_UTC)


def _fmt_utc(d: dt.datetime) -> str:
    return d.astimezone(_UTC).strftime("%Y-%m-%d %H:%M:%S")


def now_utc() -> dt.datetime:
    return dt.datetime.now(_UTC)


# ── event-type lookups ───────────────────────────────────────────────────────


def active_event_types() -> list:
    return db.all_("SELECT * FROM event_types WHERE active=1 ORDER BY position, id")


def event_by_slug(slug: str):
    return db.one("SELECT * FROM event_types WHERE slug=? AND active=1", (slug,))


# ── availability windows for a local day ─────────────────────────────────────


def _windows_for_day(con, et, day: dt.date) -> list[tuple[int, int]]:
    """Return [(start_min, end_min), ...] of business-local availability for `day`.

    A date override (event-specific preferred over global) wins outright: a block
    yields []; a custom-hours override yields its single window. Otherwise the
    weekly rules for that weekday apply (event-specific preferred over global)."""
    iso = day.isoformat()
    ov = con.execute(
        """SELECT available, start_min, end_min FROM date_overrides
           WHERE day=? AND (event_type_id=? OR event_type_id IS NULL)
           ORDER BY event_type_id IS NULL, id DESC LIMIT 1""",
        (iso, et["id"]),
    ).fetchone()
    if ov is not None:
        if not ov["available"] or ov["start_min"] is None or ov["end_min"] is None:
            return []
        return [(ov["start_min"], ov["end_min"])]

    wd = day.weekday()
    rows = con.execute(
        """SELECT start_min, end_min FROM availability_rules
           WHERE event_type_id=? AND weekday=? ORDER BY start_min""",
        (et["id"], wd),
    ).fetchall()
    if not rows:
        rows = con.execute(
            """SELECT start_min, end_min FROM availability_rules
               WHERE event_type_id IS NULL AND weekday=? ORDER BY start_min""",
            (wd,),
        ).fetchall()
    return [(r["start_min"], r["end_min"]) for r in rows]


def _overlaps(
    con, et, start_utc: dt.datetime, end_utc: dt.datetime, exclude_id: int | None
) -> bool:
    """True if the new booking collides with any confirmed booking. Both sides are
    padded by their OWN buffers (the new one in Python, existing ones in SQL), so a
    buffer protects travel/turnaround time symmetrically — a new slot can sit no
    closer than buffer minutes to an existing booking, regardless of event type."""
    lo = _fmt_utc(start_utc - dt.timedelta(minutes=et["buffer_before_min"]))
    hi = _fmt_utc(end_utc + dt.timedelta(minutes=et["buffer_after_min"]))
    row = con.execute(
        """SELECT COUNT(*) AS n FROM bookings b
           JOIN event_types e ON e.id=b.event_type_id
           WHERE (b.status='confirmed'
                  OR (b.status='pending_payment' AND b.created_at >= datetime('now', ?)))
             AND datetime(b.start_utc, '-'||e.buffer_before_min||' minutes') < ?
             AND datetime(b.end_utc,   '+'||e.buffer_after_min ||' minutes') > ?
             AND (? IS NULL OR b.id != ?)""",
        (_pending_ttl(), hi, lo, exclude_id, exclude_id),
    ).fetchone()
    return row["n"] > 0


def _busy_conflict(
    start_utc: dt.datetime, end_utc: dt.datetime, busy: list[tuple[dt.datetime, dt.datetime]] | None
) -> bool:
    """True if [start_utc, end_utc) overlaps any busy interval already on Kevin's
    Google calendar. `busy` is None when the calendar isn't available (fail-open:
    hide nothing). Calendar buffers are intentionally NOT applied here — an
    external event blocks only its own wall-clock span, not the Mise turnaround."""
    if not busy:
        return False
    return any(bs < end_utc and be > start_utc for bs, be in busy)


def _day_count(con, et, day: dt.date, exclude_id: int | None = None) -> int:
    """Confirmed bookings for this event on this LOCAL day (cap accounting).

    A reschedule excludes only the booking being replaced."""
    tz = _biz_tz()
    start = dt.datetime.combine(day, dt.time(), tz).astimezone(_UTC)
    end = start + dt.timedelta(days=1)
    row = con.execute(
        """SELECT COUNT(*) AS n FROM bookings
           WHERE (status='confirmed'
                  OR (status='pending_payment' AND created_at >= datetime('now', ?)))
             AND event_type_id=?
             AND start_utc >= ? AND start_utc < ?
             AND (? IS NULL OR id != ?)""",
        (_pending_ttl(), et["id"], _fmt_utc(start), _fmt_utc(end), exclude_id, exclude_id),
    ).fetchone()
    return row["n"]


def _slots_utc(
    con,
    et,
    day: dt.date,
    ref_utc: dt.datetime,
    busy: list[tuple[dt.datetime, dt.datetime]] | None = None,
    exclude_id: int | None = None,
) -> list[dt.datetime]:
    """Open slot start instants (UTC) for `day`, after all policy filters.

    `busy` (optional) is Google free/busy intervals for a range covering `day`;
    a slot that overlaps one is dropped so Mise never offers a time Kevin is
    already booked elsewhere. None = calendar unavailable -> no extra filtering.

    `exclude_id` releases only the original booking's local overlap and day-cap
    accounting while a replacement is claimed, but its current start is not
    offered as a replacement."""
    original_start = None
    if exclude_id is not None:
        original = con.execute(
            """SELECT start_utc FROM bookings
               WHERE id=? AND event_type_id=? AND status='confirmed'""",
            (exclude_id, et["id"]),
        ).fetchone()
        original_start = original["start_utc"] if original else None
    effective_exclude_id = exclude_id if original_start is not None else None
    today_local = ref_utc.astimezone(_biz_tz()).date()
    if day < today_local or (day - today_local).days > et["booking_window_days"]:
        return []
    if et["max_per_day"] and _day_count(con, et, day, effective_exclude_id) >= et["max_per_day"]:
        return []

    tz = _biz_tz()
    dur = dt.timedelta(minutes=et["duration_min"])
    step = et["slot_step_min"] or et["duration_min"]
    notice_cutoff = ref_utc + dt.timedelta(hours=et["min_notice_hours"])
    window_cutoff = ref_utc + dt.timedelta(days=et["booking_window_days"])
    midnight = dt.datetime.combine(day, dt.time(), tz)

    out: list[dt.datetime] = []
    for win_start, win_end in _windows_for_day(con, et, day):
        m = win_start
        while m + et["duration_min"] <= win_end:
            start_local = midnight + dt.timedelta(minutes=m)
            start_utc = start_local.astimezone(_UTC)
            end_utc = start_utc + dur
            if (
                start_utc >= notice_cutoff
                and start_utc <= window_cutoff
                and _fmt_utc(start_utc) != original_start
                and not _busy_conflict(start_utc, end_utc, busy)
                and not _overlaps(con, et, start_utc, end_utc, effective_exclude_id)
            ):
                out.append(start_utc)
            m += step
    return out


# ── public API ───────────────────────────────────────────────────────────────


def slots_for_day(
    et, day: dt.date, visitor_tz: str = "", exclude_id: int | None = None
) -> list[dict]:
    """Render-ready open slots for `day`: each item has the UTC value (form
    payload) plus a label in the visitor's timezone (falling back to business)."""
    disp = _display_tz(visitor_tz)
    tz = _biz_tz()
    day_start = dt.datetime.combine(day, dt.time(), tz).astimezone(_UTC)
    fb = gcal.free_busy(day_start, day_start + dt.timedelta(days=1))
    if fb.unavailable:
        return []
    con = db.connect()
    try:
        starts = _slots_utc(con, et, day, now_utc(), fb.intervals, exclude_id)
    finally:
        con.close()
    out = []
    for s in starts:
        local = s.astimezone(disp)
        out.append({"utc": _fmt_utc(s), "label": local.strftime("%-I:%M %p").lstrip("0")})
    return out


def days_with_slots(et, start_day: dt.date, n_days: int, exclude_id: int | None = None) -> set[str]:
    """ISO days in [start_day, start_day+n_days) that have at least one open slot —
    used to light up the month picker without an HTMX round-trip per day."""
    tz = _biz_tz()
    win_start = dt.datetime.combine(start_day, dt.time(), tz).astimezone(_UTC)
    win_end = dt.datetime.combine(start_day + dt.timedelta(days=n_days), dt.time(), tz).astimezone(
        _UTC
    )
    fb = gcal.free_busy(win_start, win_end)
    if fb.unavailable:
        return set()
    con = db.connect()
    try:
        ref = now_utc()
        return {
            d.isoformat()
            for i in range(n_days)
            for d in [start_day + dt.timedelta(days=i)]
            if _slots_utc(con, et, d, ref, fb.intervals, exclude_id)
        }
    finally:
        con.close()


def _confirmed_lineage_ids(con, booking_id: int) -> set[int] | None:
    """Confirmed members of a booking's full reschedule tree.

    None means the lineage is structurally corrupt. Callers fail closed so a
    stale or forked bearer link cannot mutate one branch while another remains
    confirmed.
    """
    ancestors: set[int] = set()
    current_id = booking_id
    while True:
        if current_id in ancestors:
            log.error("cycle in reschedule ancestry for booking %s", booking_id)
            return None
        ancestors.add(current_id)
        row = con.execute("SELECT reschedule_of FROM bookings WHERE id=?", (current_id,)).fetchone()
        if row is None:
            log.error("missing booking %s in reschedule ancestry for %s", current_id, booking_id)
            return None
        parent_id = row["reschedule_of"]
        if parent_id is None:
            root_id = current_id
            break
        current_id = parent_id

    seen: set[int] = set()
    confirmed: set[int] = set()
    frontier = [root_id]
    while frontier:
        current_id = frontier.pop()
        if current_id in seen:
            log.error("cycle in reschedule descendants for booking %s", booking_id)
            return None
        seen.add(current_id)
        row = con.execute("SELECT status FROM bookings WHERE id=?", (current_id,)).fetchone()
        if row is None:
            log.error("missing booking %s in reschedule descendants for %s", current_id, booking_id)
            return None
        if row["status"] == "confirmed":
            confirmed.add(current_id)
        children = con.execute(
            "SELECT id FROM bookings WHERE reschedule_of=? ORDER BY id", (current_id,)
        ).fetchall()
        frontier.extend(child["id"] for child in children)
    return confirmed


def book(
    et,
    start_utc_str: str,
    name: str,
    email: str,
    phone: str,
    notes: str,
    visitor_tz: str,
    exclude_id: int | None = None,
    referral: str | None = None,
    status: str = "confirmed",
    intake: dict | None = None,
    invite: str = "",
) -> tuple[int, str, list[int]]:
    """Atomically claim a slot. Returns (booking_id, manage_token, job_ids).

    A confirmed booking commits together with its queued confirmation, so a crash
    cannot leave a client booked and never told. The caller hands job_ids to
    jobs.run_now. A pending_payment hold stages nothing: the Stripe webhook does
    that when the money lands. ``intake`` (the shoot questions, all five keys)
    lands in the same commit because the confirmation reads it.

    Raises SlotTaken if the submitted instant is not currently an open slot
    (gone to a race, blocked, out of notice/window, or never valid). Raises
    CalendarUnavailable when Google is connected under strict policy and
    free/busy cannot be verified. The open-set is re-derived inside a BEGIN
    IMMEDIATE transaction, so the decision and the insert are a single
    serialized unit. Google free/busy is fetched before the lock so a network
    stall never holds the write lock.

    When exclude_id is present, this is an atomic replacement: the original
    must still be a confirmed booking for the same event, its client/intake and
    external projection identities move to the replacement, and its cancellation
    commits with the new hold. There is never a committed state with both rows
    confirmed."""
    try:
        start_utc = _parse_utc(start_utc_str)
    except ValueError:
        raise SlotTaken("malformed time")
    end_utc = start_utc + dt.timedelta(minutes=et["duration_min"])
    day_local = start_utc.astimezone(_biz_tz()).date()
    token = security.new_slug(20)
    day_start = dt.datetime.combine(day_local, dt.time(), _biz_tz()).astimezone(_UTC)
    fb = gcal.free_busy(day_start, day_start + dt.timedelta(days=1))
    if fb.unavailable:
        raise CalendarUnavailable("google free/busy unavailable")

    con = db.connect()
    con.isolation_level = None  # take manual control of the transaction
    try:
        con.execute("BEGIN IMMEDIATE")
        original = None
        if exclude_id is not None:
            original = con.execute(
                """SELECT * FROM bookings
                   WHERE id=? AND event_type_id=? AND status='confirmed'""",
                (exclude_id, et["id"]),
            ).fetchone()
            if original is None:
                raise SlotTaken("original booking is no longer confirmed")
            confirmed_lineage = _confirmed_lineage_ids(con, original["id"])
            if confirmed_lineage != {original["id"]}:
                log.error(
                    "refusing reschedule for booking %s with confirmed lineage %s",
                    original["id"],
                    confirmed_lineage,
                )
                raise SlotTaken("booking lineage is inconsistent")

        ref = now_utc()
        open_starts = {
            _fmt_utc(s) for s in _slots_utc(con, et, day_local, ref, fb.intervals, exclude_id)
        }
        if start_utc_str not in open_starts:
            raise SlotTaken("slot no longer available")

        if original is None:
            cur = con.execute(
                """INSERT INTO bookings (token, event_type_id, name, email, phone,
                                         notes, start_utc, end_utc, tz, reschedule_of,
                                         referral_source, status)
                   VALUES (?,?,?,?,?,?,?,?,?,NULL,?,?)""",
                (
                    token,
                    et["id"],
                    name,
                    email,
                    phone,
                    notes,
                    start_utc_str,
                    _fmt_utc(end_utc),
                    visitor_tz,
                    referral,
                    status,
                ),
            )
        else:
            cur = con.execute(
                """INSERT INTO bookings
                     (token, event_type_id, name, email, phone, notes,
                      start_utc, end_utc, tz, reschedule_of,
                      inquiry_id, google_event_id, notion_page_id,
                      notion_session_id, client_id, project_id,
                      venue_address, dish_count, parking_notes, style_refs,
                      onsite_contact, referral_source, paid_cents, paid_at,
                      stripe_session_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    token,
                    et["id"],
                    original["name"],
                    original["email"],
                    original["phone"],
                    original["notes"],
                    start_utc_str,
                    _fmt_utc(end_utc),
                    visitor_tz or original["tz"],
                    original["id"],
                    original["inquiry_id"],
                    original["google_event_id"],
                    original["notion_page_id"],
                    original["notion_session_id"],
                    original["client_id"],
                    original["project_id"],
                    original["venue_address"],
                    original["dish_count"],
                    original["parking_notes"],
                    original["style_refs"],
                    original["onsite_contact"],
                    original["referral_source"],
                    # A reschedule is the same purchase at a new time — the
                    # payment moves with it, and no second charge is ever made.
                    original["paid_cents"],
                    original["paid_at"],
                    original["stripe_session_id"],
                ),
            )
        bid = cur.lastrowid
        if invite and original is None:
            booking_links.claim(con, invite, et["id"], email, bid)
        if intake:
            con.execute(
                """UPDATE bookings SET venue_address=:venue_address, dish_count=:dish_count,
                      parking_notes=:parking_notes, style_refs=:style_refs,
                      onsite_contact=:onsite_contact WHERE id=:id""",
                {**intake, "id": bid},
            )

        if original is not None:
            released = con.execute(
                """UPDATE bookings
                      SET status='cancelled', cancel_reason='Rescheduled',
                          cancelled_at=datetime('now'), google_event_id=NULL,
                          notion_page_id=NULL
                    WHERE id=? AND event_type_id=? AND status='confirmed'""",
                (original["id"], et["id"]),
            )
            if released.rowcount != 1:
                raise SlotTaken("original booking is no longer confirmed")
            # The original confirmation job may still be waiting for recovery.
            con.execute(
                "UPDATE project_booking_invites SET booking_id=? WHERE booking_id=?",
                (bid, original["id"]),
            )
            if original["inquiry_id"]:
                con.execute(
                    "UPDATE inquiries SET shoot_date=? WHERE id=?",
                    (day_local.isoformat(), original["inquiry_id"]),
                )
            if original["project_id"]:
                booking_links.refresh_date(con, original["project_id"], day_local.isoformat())

        job_ids = []
        if original is not None or status == "confirmed":
            job_ids.append(jobs.stage(con, "booking_confirmation", {"booking_id": bid}))
        con.execute("COMMIT")
        return bid, token, job_ids
    except Exception:
        if con.in_transaction:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        con.close()


def expire_pending_payments() -> int:
    """Release slots held by checkouts that never paid.

    A pending_payment row occupies its slot (the conflict queries count it), so
    an abandoned Stripe checkout would otherwise block real bookings forever.
    Runs from the scheduler sweep. The webhook handles the race where payment
    lands AFTER expiry: money against a cancelled hold is treated as an anomaly
    (ack + audit + operator alert to refund), never a silent re-confirmation of
    a slot that may have been re-sold in between.
    """
    # db.run returns lastrowid, which is meaningless for an UPDATE — count via
    # the cursor so the log (and tests) report what actually happened.
    con = db.connect()
    try:
        cur = con.execute(
            """UPDATE bookings SET status='cancelled',
                      cancel_reason='Payment not completed',
                      cancelled_at=datetime('now')
                WHERE status='pending_payment'
                  AND created_at < datetime('now', ?)""",
            (f"-{config.BOOKING_PAY_TTL_MIN} minutes",),
        )
        con.commit()
        n = cur.rowcount
    finally:
        con.close()
    if n:
        log.info("released %d unpaid booking hold(s)", n)
    return n


def booking_by_token(token: str):
    return db.one(
        """SELECT b.*, e.name AS event_name, e.slug AS event_slug,
                  e.duration_min, e.location, e.min_notice_hours
           FROM bookings b JOIN event_types e ON e.id=b.event_type_id
           WHERE b.token=?""",
        (token,),
    )


def has_confirmed_replacement(booking_id: int) -> bool:
    """Whether another confirmed row exists in this reschedule lineage.

    Structural corruption also returns True so old invite URLs fail closed
    instead of emitting a cancellation for an ambiguous calendar identity.
    """
    con = db.connect()
    try:
        confirmed = _confirmed_lineage_ids(con, booking_id)
        if confirmed is None:
            return True
        return any(member_id != booking_id for member_id in confirmed)
    finally:
        con.close()


def cancel(token: str, reason: str = "", by_admin: bool = False) -> list[int]:
    """Cancel the sole confirmed member of a booking lineage.

    Returns the queued notification's job id for jobs.run_now, or an empty list if
    nothing was cancelled. The job commits with the cancellation, so a crash cannot
    drop the emails or leave the slot on the calendar. Ambiguous legacy split
    lineages fail closed for operator repair instead of cancelling an arbitrary branch.
    """
    con = db.connect()
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        booking = con.execute(
            "SELECT id,project_id,start_utc FROM bookings WHERE token=? AND status='confirmed'",
            (token,),
        ).fetchone()
        if booking is None:
            con.execute("ROLLBACK")
            return []

        confirmed_lineage = _confirmed_lineage_ids(con, booking["id"])
        if confirmed_lineage != {booking["id"]}:
            log.error(
                "refusing cancellation for booking %s with confirmed lineage %s",
                booking["id"],
                confirmed_lineage,
            )
            con.execute("ROLLBACK")
            return []

        cur = con.execute(
            """UPDATE bookings SET status='cancelled', cancel_reason=?,
                      cancelled_at=datetime('now')
               WHERE id=? AND status='confirmed'""",
            (reason, booking["id"]),
        )
        if cur.rowcount != 1:
            con.execute("ROLLBACK")
            return []
        if booking["project_id"]:
            booking_links.refresh_date(
                con, booking["project_id"], None, cancelled_start=booking["start_utc"]
            )
        job_id = jobs.stage(
            con, "booking_cancellation", {"booking_id": booking["id"], "by_admin": by_admin}
        )
        con.execute("COMMIT")
        return [job_id]
    except Exception:
        if con.in_transaction:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        con.close()
