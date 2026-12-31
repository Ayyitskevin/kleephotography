"""Keep a scheduled visit, its inquiry and the chosen Studio project together."""

import datetime as dt
from zoneinfo import ZoneInfo

from . import audit, config, db, mailer, notion_sync, security
from .sales import rules
from .validation import valid_email


class LinkConflict(Exception):
    """The selected record is no longer eligible."""


def _email_key(email):
    return rules.command_digest({"email": rules.text_key(email)})


def issue(project_id, event_type_id):
    token = security.new_slug(32)
    with db.tx() as con:
        row = con.execute(
            """
            SELECT p.client_id, c.email, e.slug FROM projects p
            JOIN clients c ON c.id=p.client_id JOIN event_types e ON e.id=?
            WHERE p.id=? AND p.status NOT IN ('archived','project_closed')
              AND e.active=1 AND e.creates_notion_session=1
        """,
            (event_type_id, project_id),
        ).fetchone()
        if not row or not valid_email((row["email"] or "").strip()):
            raise LinkConflict("Select an active shoot and check the project client’s email.")
        invite_id = con.execute(
            """
            INSERT INTO project_booking_invites
            (project_id,client_id,event_type_id,link_digest,email_digest)
            VALUES (?,?,?,?,?)""",
            (
                project_id,
                row["client_id"],
                event_type_id,
                rules.command_digest({"invite": token}),
                _email_key(row["email"]),
            ),
        ).lastrowid
        audit.log(
            con,
            "project",
            project_id,
            "issue_booking_link",
            diff={"invite_id": invite_id, "event_type_id": event_type_id},
        )
    return f"{config.BASE_URL}/book/{row['slug']}/invite/{token}"


def revoke(project_id, invite_id):
    with db.tx() as con:
        changed = con.execute(
            """UPDATE project_booking_invites SET revoked_at=datetime('now')
                 WHERE project_id=? AND id=? AND claimed_at IS NULL AND revoked_at IS NULL""",
            (project_id, invite_id),
        )
        if not changed.rowcount:
            raise LinkConflict("This link is no longer available.")
        audit.log(con, "project", project_id, "revoke_booking_link", diff={"invite_id": invite_id})


def available(read, token, event_id):
    row = read(
        """SELECT i.id, i.email_digest, c.email
               FROM project_booking_invites i
               JOIN projects p ON p.id=i.project_id AND p.client_id=i.client_id
               JOIN clients c ON c.id=p.client_id
               JOIN event_types e ON e.id=i.event_type_id
               WHERE i.link_digest=? AND i.event_type_id=? AND i.claimed_at IS NULL
                 AND i.revoked_at IS NULL AND i.expires_at>datetime('now')
                 AND e.active=1 AND e.creates_notion_session=1
                 AND p.status NOT IN ('archived','project_closed')""",
        (rules.command_digest({"invite": token}), event_id),
    )
    if not row or row["email_digest"] != _email_key(row["email"]):
        raise LinkConflict("This scheduling link is unavailable. Please request a new one.")
    return row


def claim(con, token, event_id, email, booking_id):
    """Called under the same writer lock as the slot claim. Holds consume a link too."""
    invite = available(lambda sql, args: con.execute(sql, args).fetchone(), token, event_id)
    if invite["email_digest"] != _email_key(email):
        raise LinkConflict("Use the email address invited to schedule this shoot.")
    con.execute(
        """UPDATE project_booking_invites SET claimed_at=datetime('now'), booking_id=?
                 WHERE id=?""",
        (booking_id, invite["id"]),
    )


def _candidates(con, booking):
    """Contact overlap suggests options. An agent may have many active listings."""
    email, phone = rules.text_key(booking["email"]), rules.phone_key(booking["phone"])
    matches = []
    for c in con.execute("SELECT id,name,company,email,phone FROM clients ORDER BY id"):
        reasons = []
        if email and email == rules.text_key(c["email"]):
            reasons.append("email")
        if phone and phone == rules.phone_key(c["phone"]):
            reasons.append("phone")
        if not reasons:
            continue
        projects = []
        if booking["creates_notion_session"]:
            projects = [
                dict(p)
                for p in con.execute(
                    """SELECT id,title,shoot_date FROM projects
                 WHERE client_id=? AND status NOT IN ('archived','project_closed')
                 ORDER BY id DESC""",
                    (c["id"],),
                )
            ]
        matches.append({**dict(c), "reason": " and ".join(reasons), "projects": projects})
    return matches


def _booking(con, bid):
    return con.execute(
        """SELECT b.id,b.event_type_id,b.token,b.start_utc,b.name,b.email,b.phone,
            b.venue_address,b.parking_notes,b.onsite_contact,b.dish_count,b.style_refs,b.notes,
            b.inquiry_id,b.referral_source,e.name AS event_name,e.creates_notion_session
            FROM bookings b JOIN event_types e ON e.id=b.event_type_id
            WHERE b.id=? AND b.status='confirmed' AND b.project_id IS NULL AND b.client_id IS NULL""",
        (bid,),
    ).fetchone()


def _review(b, matches):
    return rules.command_digest({"booking": dict(b), "candidates": matches})


def review(bid):
    with db.tx() as con:
        b = _booking(con, bid)
        if not b:
            raise LinkConflict("This booking has changed or has already been linked.")
        matches = _candidates(con, b)
        return {
            "booking": {k: v for k, v in dict(b).items() if k != "token"},
            "matches": matches,
            "review_key": _review(b, matches),
        }


def link(bid, *, choice=None, review_key=None):
    """Replay-safe confirmation, or an operator's explicit decision from Bookings.

    Until a match is reviewed the booking itself is the pending item. Avoid
    creating another convertible copy in Inbox while that decision is pending.
    """
    with db.tx() as con:
        b = _booking(con, bid)
        if not b:
            if choice is not None:
                raise LinkConflict("The booking is no longer waiting for a link.")
            return
        invited = con.execute(
            """SELECT i.client_id,i.project_id,i.email_digest,c.email,p.status,
                    p.client_id AS owner FROM project_booking_invites i
                    JOIN projects p ON p.id=i.project_id JOIN clients c ON c.id=i.client_id
                    WHERE i.booking_id=?""",
            (bid,),
        ).fetchone()
        cid = pid = None
        if choice is not None:
            matches = _candidates(con, b)
            options = {"new": (None, None)}
            for c in matches:
                options[f"client:{c['id']}"] = (c["id"], None)
                for p in c["projects"]:
                    options[f"project:{p['id']}"] = (c["id"], p["id"])
            if review_key != _review(b, matches) or choice not in options:
                raise LinkConflict("Booking or client details changed. Refresh the review.")
            cid, pid = options[choice]
        elif invited:
            if (
                invited["owner"] != invited["client_id"]
                or invited["status"] in ("archived", "project_closed")
                or _email_key(invited["email"]) != invited["email_digest"]
                or _email_key(b["email"]) != invited["email_digest"]
            ):
                return
            cid, pid = invited["client_id"], invited["project_id"]
        elif _candidates(con, b):
            return
        iid = b["inquiry_id"]
        if iid:
            current = con.execute(
                "SELECT converted_at,dismissed_at FROM inquiries WHERE id=?", (iid,)
            ).fetchone()
            if not current or current["converted_at"] or current["dismissed_at"]:
                raise LinkConflict("Review the existing inquiry before linking this booking.")
        when = (
            dt.datetime.fromisoformat(b["start_utc"])
            .replace(tzinfo=dt.UTC)
            .astimezone(ZoneInfo(config.TIMEZONE))
        )
        day = when.date().isoformat()
        if cid is None:
            cid = con.execute(
                """INSERT INTO clients(name,email,phone,notes) VALUES (?,?,?,?)""",
                (b["name"], b["email"].strip() or None, b["phone"] or None, f"From booking #{bid}"),
            ).lastrowid
        if pid is None and b["creates_notion_session"]:
            pid = con.execute(
                """INSERT INTO projects(client_id,title,shoot_date,notes)
                               VALUES (?,?,?,?)""",
                (cid, f"{b['event_name']} — {day}", day, notion_sync.intake_summary(b) or None),
            ).lastrowid
        if not iid:
            iid = con.execute(
                """INSERT INTO inquiries(name,email,phone,message,kind,shoot_date,service,referral_source,emailed)
                        VALUES (?,?,?,?,'booking',?,?,?,?)""",
                (
                    b["name"],
                    b["email"],
                    b["phone"],
                    f"Booked {b['event_name']} for {when:%A, %B %-d, %Y · %-I:%M %p %Z}.\n\n{b['notes']}",
                    day,
                    b["event_name"],
                    b["referral_source"],
                    int(mailer.configured()),
                ),
            ).lastrowid
        if pid:
            con.execute(
                """UPDATE inquiries SET converted_at=datetime('now'),
                converted_client_id=?,converted_project_id=? WHERE id=?""",
                (cid, pid, iid),
            )
        con.execute(
            "UPDATE bookings SET client_id=?,project_id=?,inquiry_id=? WHERE id=?",
            (cid, pid, iid, bid),
        )
        if pid:
            refresh_date(con, pid, day)
        audit.log(
            con,
            "booking",
            bid,
            "link_studio",
            actor="admin" if choice is not None else "system",
            diff={"client_id": cid, "project_id": pid, "inquiry_id": iid},
        )
        return pid or None


def refresh_date(con, pid, day, *, cancelled_start=None):
    """A second visit must not push a nearer confirmed appointment off the calendar."""
    if cancelled_start:
        # Leave a manually overridden project date alone.
        prior = dt.datetime.fromisoformat(cancelled_start).replace(tzinfo=dt.UTC)
        prior_day = prior.astimezone(ZoneInfo(config.TIMEZONE)).date().isoformat()
        if not con.execute(
            "SELECT 1 FROM projects WHERE id=? AND shoot_date=?", (pid, prior_day)
        ).fetchone():
            return
    nearest = con.execute(
        """SELECT start_utc FROM bookings b JOIN projects p ON p.id=b.project_id
            WHERE b.project_id=? AND (b.client_id IS NULL OR b.client_id=p.client_id)
              AND b.status='confirmed' AND b.end_utc>datetime('now') ORDER BY start_utc,b.id LIMIT 1""",
        (pid,),
    ).fetchone()
    if nearest:
        day = (
            dt.datetime.fromisoformat(nearest["start_utc"])
            .replace(tzinfo=dt.UTC)
            .astimezone(ZoneInfo(config.TIMEZONE))
            .date()
            .isoformat()
        )
    con.execute("UPDATE projects SET shoot_date=? WHERE id=?", (day, pid))
