"""Side-effects of a booking: confirmation/cancellation emails (client + Kevin),
the .ics invite, the Odysseus inbox hook, and the dormant Notion writeback.

Kept separate from the routes so the public/admin handlers stay thin and the
'what happens when a booking is made' story lives in one place. Every outbound
step is best-effort and logged — a mail or Notion hiccup must never lose the
booking, which is already committed before any of this runs (fail loud, not lost).

confirm() and cancelled() are the `booking_confirmation` and `booking_cancellation`
jobs, staged in the transaction that changes the booking. A crash part-way through
runs the job again from the top, so its database writes must not repeat; a second
copy of an email is the accepted cost (ops/AT-LEAST-ONCE.md)."""

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from . import alerts, config, db, gcal, ics, mailer, notion_sync

log = logging.getLogger("mise.booking")
_UTC = dt.UTC


def _load(booking_id: int):
    return db.one(
        """SELECT b.*, e.name AS event_name, e.location, e.description AS event_desc,
                  e.auto_meet, e.confirm_note
           FROM bookings b JOIN event_types e ON e.id=b.event_type_id
           WHERE b.id=?""",
        (booking_id,),
    )


def _when(start_utc: str, tzname: str) -> str:
    d = dt.datetime.strptime(start_utc, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_UTC)
    try:
        local = d.astimezone(ZoneInfo(tzname or config.TIMEZONE))
    except Exception:
        local = d.astimezone(ZoneInfo(config.TIMEZONE))
    return local.strftime("%A, %B %-d, %Y · %-I:%M %p %Z").replace(" 0", " ")


def _manage_url(token: str) -> str:
    return f"{config.BASE_URL}/booking/{token}"


def calendar_identity(booking_id: int) -> tuple[str, int]:
    """Return the stable iCalendar UID and revision for a booking lineage."""
    con = db.connect()
    try:
        current = con.execute(
            "SELECT id, reschedule_of FROM bookings WHERE id=?", (booking_id,)
        ).fetchone()
        if not current:
            log.warning("calendar identity: booking %s vanished", booking_id)
            return ics.uid_for(booking_id), 0

        root_id = current["id"]
        sequence = 0
        seen = {root_id}
        parent_id = current["reschedule_of"]
        while parent_id is not None:
            if parent_id in seen:
                log.error("calendar identity: cycle in booking %s lineage", booking_id)
                break
            parent = con.execute(
                "SELECT id, reschedule_of FROM bookings WHERE id=?", (parent_id,)
            ).fetchone()
            if not parent:
                log.warning(
                    "calendar identity: booking %s has missing parent %s",
                    booking_id,
                    parent_id,
                )
                break
            root_id = parent["id"]
            sequence += 1
            seen.add(root_id)
            parent_id = parent["reschedule_of"]
        return ics.uid_for(root_id), sequence
    finally:
        con.close()


def _mail_failure_alert(booking_id: int, audience: str, reason: str) -> None:
    alerts.ops_alert(
        f"booking_email_failed:{audience}",
        f"Booking {booking_id} {audience} email could not be sent ({reason}). "
        f"Review the booking and contact the client manually: "
        f"{config.BASE_URL}/admin/bookings",
    )


def _link_studio(booking_id: int, inquiry_id: int | None) -> None:
    """Find-or-create the Studio client (always) and, for real-shoot event types,
    a project — so the booking, inquiry, client, project and Notion Session share one
    identity instead of spawning duplicate leads. Best-effort: the booking is already
    committed, so a CRM hiccup here must never lose it (fail loud, not lost).

    Runs before the Notion Session sync so the session-create branch can stamp the
    new project's notion_page_id, unifying project <-> Session for the pipeline."""
    # One transaction: a crash between the project insert and the bookings update
    # would otherwise leave a stray project behind and create a second on the re-run.
    with db.tx() as con:
        b = con.execute(
            """SELECT b.*, e.name AS event_name, e.creates_notion_session
                      FROM bookings b JOIN event_types e ON e.id=b.event_type_id
                      WHERE b.id=?""",
            (booking_id,),
        ).fetchone()
        if not b or b["status"] != "confirmed":
            return
        if b["client_id"]:  # already linked: a re-run must not create a second project
            # The first run may have linked Studio without its inquiry row.
            if inquiry_id and b["project_id"]:
                con.execute(
                    """UPDATE inquiries SET converted_at=datetime('now'),
                          converted_client_id=?, converted_project_id=?
                       WHERE id=? AND converted_at IS NULL""",
                    (b["client_id"], b["project_id"], inquiry_id),
                )
            return

        # A reschedule inherits the original booking's client/project — never a new lead.
        if b["reschedule_of"]:
            prev = con.execute(
                "SELECT client_id, project_id FROM bookings WHERE id=?", (b["reschedule_of"],)
            ).fetchone()
            if prev and prev["client_id"]:
                con.execute(
                    "UPDATE bookings SET client_id=?, project_id=? WHERE id=?",
                    (prev["client_id"], prev["project_id"], booking_id),
                )
                return

        existing = con.execute("SELECT id FROM clients WHERE email=?", (b["email"],)).fetchone()
        cid = (
            existing["id"]
            if existing
            else con.execute(
                "INSERT INTO clients (name, email, phone, notes) VALUES (?,?,?,?)",
                (
                    b["name"],
                    b["email"],
                    b["phone"] or "",
                    f"Auto-created from a Mise booking {b['created_at'][:10]}.",
                ),
            ).lastrowid
        )

        pid = None
        # Only real shoots (the same opt-in that spawns a Notion Session) get a project;
        # discovery/consult calls stay client-only so Kevin promotes them by hand if needed.
        if b["creates_notion_session"]:
            title = f"{b['event_name']} — {b['start_utc'][:10]}"
            pid = con.execute(
                """INSERT INTO projects (client_id, title, shoot_date, notes)
                            VALUES (?,?,?,?)""",
                (cid, title, b["start_utc"][:10], notion_sync.intake_summary(b) or None),
            ).lastrowid
            # Fade the mirrored inquiry out of the studio 'to convert' list so Kevin's
            # manual convert button can't double-create the same project.
            if inquiry_id:
                con.execute(
                    """UPDATE inquiries SET converted_at=datetime('now'),
                          converted_client_id=?, converted_project_id=? WHERE id=?""",
                    (cid, pid, inquiry_id),
                )

        con.execute(
            "UPDATE bookings SET client_id=?, project_id=? WHERE id=?", (cid, pid, booking_id)
        )
    if not existing:
        log.info("booking %s created client %s", booking_id, cid)
    if pid:
        log.info("booking %s spawned project %s", booking_id, pid)


def confirm(booking_id: int) -> None:
    """Email client + Kevin with the invite; mirror to Odysseus + Notion."""
    # Recovery can run after a cancellation or replacement. Check before
    # contacting any provider, then reload after the calendar adds its link.
    if not db.one("SELECT 1 FROM bookings WHERE id=? AND status='confirmed'", (booking_id,)):
        return
    # Google calendar mirror runs FIRST (best-effort, never raises): for
    # auto_meet event types it mints the Meet link the emails below carry.
    # Same calls as before, just reordered — a gcal hiccup costs nothing but
    # the join line, and the manage page picks the link up on a later sync.
    gcal.on_booking_confirmed(booking_id)
    b = _load(booking_id)
    if not b:
        log.error("confirm: booking %s vanished", booking_id)
        return
    if b["status"] != "confirmed":
        log.warning("confirm: booking %s is no longer confirmed", booking_id)
        return
    if b["auto_meet"] and not b["meet_url"]:
        # A video call the client can't join is a no-show waiting to happen —
        # louder than the usual best-effort gcal shrug.
        alerts.ops_alert(
            "booking_meet_link_missing",
            f"Booking {booking_id} is a video event type but no Meet link was "
            f"created (Google Calendar down or not connected). Add one by hand "
            f"or the client has nothing to join: {config.BASE_URL}/admin/bookings",
        )
    biz_when = _when(b["start_utc"], config.TIMEZONE)
    cli_when = _when(b["start_utc"], b["tz"])
    uid, sequence = calendar_identity(booking_id)
    rescheduled = b["reschedule_of"] is not None
    loc = b["location"] or "Details to follow"
    summary = f"{b['event_name']} · {config.SITE_NAME}"
    details = (
        (f"Join the video call: {b['meet_url']}\n\n" if b["meet_url"] else "")
        + (f"{b['event_desc']}\n\n" if b["event_desc"] else "")
        + f"Manage this booking: {_manage_url(b['token'])}"
    )
    meet_line = f"  Join: {b['meet_url']}\n" if b["meet_url"] else ""
    # Kevin's per-event-type note (event_types.confirm_note); empty adds nothing.
    note = f"{b['confirm_note']}\n\n" if b["confirm_note"] else ""
    gcal_link = ics.google_link(
        summary=summary,
        details=details,
        location=loc,
        start_utc=b["start_utc"],
        end_utc=b["end_utc"],
    )
    if rescheduled:
        calendar_copy = (
            "The attached invite updates calendars that imported the original .ics file.\n"
            "If you used the Google Calendar link instead, remove or edit the old entry, "
            f"then add the new time here:\n{gcal_link}\n\n"
        )
    else:
        calendar_copy = (
            f"Add it to your calendar with the attached invite, or here:\n{gcal_link}\n\n"
        )

    if not mailer.configured():
        log.error("booking %s confirmed but mailer not configured — no emails sent", booking_id)
        _mail_failure_alert(booking_id, "confirmation", "mailer is not configured")
    else:
        invite = {
            "filename": "invite.ics",
            "method": "REQUEST",
            "content": ics.build(
                uid=uid,
                summary=summary,
                description=details,
                location=loc,
                start_utc=b["start_utc"],
                end_utc=b["end_utc"],
                organizer_email=config.GMAIL_USER,
                attendee_email=b["email"],
                sequence=sequence,
            ),
        }
        client_body = (
            f"Hi {b['name']},\n\n"
            f"Your booking {'has been rescheduled' if rescheduled else 'is confirmed'}:\n\n"
            f"  {b['event_name']}\n  {cli_when}\n  {loc}\n{meet_line}\n"
            f"{note}"
            f"{calendar_copy}"
            f"Need to change or cancel? {_manage_url(b['token'])}\n\n"
            f"— {config.SITE_NAME}\n"
        )
        kevin_body = (
            f"{'Rescheduled' if rescheduled else 'New'} booking via {config.BASE_URL}\n\n"
            f"Event: {b['event_name']}\nWhen: {biz_when}\n"
            + (f"Meet: {b['meet_url']}\n" if b["meet_url"] else "")
            + f"Name: {b['name']}\nEmail: {b['email']}\nPhone: {b['phone'] or '—'}\n\n"
            f"{b['notes'] or '(no note)'}\n\nManage: {_manage_url(b['token'])}\n"
        )
        try:
            mailer.send(
                b["email"],
                f"Booking {'rescheduled' if rescheduled else 'confirmed'} — {b['event_name']}",
                client_body,
                reply_to=config.GMAIL_USER,
                ics=invite,
            )
        except Exception as e:
            log.error("booking %s client email failed: %s", booking_id, e)
            _mail_failure_alert(booking_id, "client confirmation", type(e).__name__)
        try:
            # Kevin's copy doubles as the Odysseus inquiry_intake hook (it polls his inbox).
            mailer.send(
                config.GMAIL_USER,
                f"Booking{' RESCHEDULED' if rescheduled else ''} — "
                f"{b['name']} · {b['event_name']} · {biz_when}",
                kevin_body,
                reply_to=b["email"],
                ics=invite,
            )
        except Exception as e:
            log.error("booking %s kevin email failed: %s", booking_id, e)
            _mail_failure_alert(booking_id, "operator confirmation", type(e).__name__)

    # Mise-side inquiry row keeps the admin inquiry list + Odysseus consistent.
    iid = b["inquiry_id"]
    if iid is None:
        try:
            with db.tx() as con:
                iid = con.execute(
                    """INSERT INTO inquiries (name, email, business, message, kind,
                                              shoot_date, service, emailed, referral_source)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        b["name"],
                        b["email"],
                        None,
                        f"Booked {b['event_name']} for {biz_when}.\n\n{b['notes']}",
                        "booking",
                        b["start_utc"][:10],
                        b["event_name"],
                        1 if mailer.configured() else 0,
                        b["referral_source"],
                    ),
                ).lastrowid
                linked = con.execute(
                    """UPDATE bookings SET inquiry_id=? WHERE id=?
                       AND status='confirmed' AND inquiry_id IS NULL""",
                    (iid, booking_id),
                )
                if linked.rowcount != 1:
                    raise RuntimeError("booking changed while recording its inquiry")
        except Exception as e:
            iid = None  # rolled back; do not hand _link_studio an id that no longer exists
            log.error("booking %s inquiry-row mirror failed: %s", booking_id, e)

    # Link the booking into the Studio CRM (client always; project for real shoots).
    try:
        # Even when the inquiry row failed: that failure is logged, not retried,
        # so skipping here would leave the booking out of Studio for good.
        _link_studio(booking_id, iid)
    except Exception as e:
        log.error("booking %s studio link failed: %s", booking_id, e)

    try:
        notion_sync.sync_booking(booking_id)
    except Exception as e:
        log.error("booking %s notion writeback failed: %s", booking_id, e)

    # Seed/link the Notion Session spine (no-op unless the event type opted in
    # and NOTION_SESSIONS_DB is armed). Kept separate from the calendar-mirror
    # writeback above — different gate, different failure domain.
    try:
        notion_sync.sync_session_for_booking(booking_id)
    except Exception as e:
        log.error("booking %s notion session sync failed: %s", booking_id, e)


def cancelled(booking_id: int, by_admin: bool = False) -> None:
    """Email both parties a CANCEL invite so the held slot drops off calendars."""
    b = _load(booking_id)
    if not b:
        return
    cli_when = _when(b["start_utc"], b["tz"])
    summary = f"{b['event_name']} · {config.SITE_NAME}"
    uid, sequence = calendar_identity(booking_id)
    if mailer.configured():
        cancel_ics = {
            "filename": "cancel.ics",
            "method": "CANCEL",
            "content": ics.build(
                uid=uid,
                summary=summary,
                description="This booking was cancelled.",
                location=b["location"] or "",
                start_utc=b["start_utc"],
                end_utc=b["end_utc"],
                organizer_email=config.GMAIL_USER,
                attendee_email=b["email"],
                sequence=sequence + 1,
                cancelled=True,
            ),
        }
        body = (
            f"Hi {b['name']},\n\nYour booking has been cancelled:\n\n"
            f"  {b['event_name']}\n  {cli_when}\n\n"
            f"Book a new time any time: {config.BASE_URL}/book\n\n"
            f"— {config.SITE_NAME}\n"
        )
        try:
            mailer.send(
                b["email"],
                f"Booking cancelled — {b['event_name']}",
                body,
                reply_to=config.GMAIL_USER,
                ics=cancel_ics,
            )
        except Exception as e:
            log.error("booking %s cancel email failed: %s", booking_id, e)
        if not by_admin:
            try:
                mailer.send(
                    config.GMAIL_USER,
                    f"Booking CANCELLED — {b['name']} · {b['event_name']}",
                    f"{b['name']} cancelled their {b['event_name']} "
                    f"({_when(b['start_utc'], config.TIMEZONE)}).\n"
                    f"Reason: {b['cancel_reason'] or '—'}\n",
                    reply_to=b["email"],
                )
            except Exception as e:
                log.error("booking %s kevin cancel email failed: %s", booking_id, e)
    try:
        notion_sync.sync_booking(booking_id)
    except Exception as e:
        log.error("booking %s notion cancel writeback failed: %s", booking_id, e)

    # Drop the matching Google calendar event (best-effort; no-op if not connected).
    gcal.on_booking_cancelled(booking_id)
