"""Durable, manual gallery sends. Never retry an ambiguous SMTP handoff."""

import logging
import re
import secrets
import smtplib
import sqlite3
from contextlib import closing

from fastapi import HTTPException

from . import db, mailer
from .sales import rules

log = logging.getLogger(__name__)
KINDS = ("delivery", "proofing", "final")


def _owner(con, gallery):
    projects = con.execute(
        "SELECT id,client_id FROM projects WHERE gallery_id=? OR id=? ORDER BY id",
        (gallery["id"], gallery["project_id"]),
    ).fetchall()
    if not projects:
        return None, gallery["client_id"], gallery["project_id"] is not None
    p = projects[0]
    conflict = (
        len(projects) != 1
        or gallery["client_id"] not in (None, p["client_id"])
        or gallery["project_id"] not in (None, p["id"])
    )
    return p["id"], p["client_id"], conflict


def _context(con, g):
    pid, cid, conflict = _owner(con, g)
    latest = con.execute(
        """SELECT id,kind,outcome,started_at FROM gallery_mail_attempts
           WHERE gallery_id=? AND project_id IS ? AND client_id IS ? ORDER BY id DESC LIMIT 1""",
        (g["id"], pid, cid),
    ).fetchone()
    revision = rules.command_digest(
        dict(
            gallery=g["id"],
            slug=g["slug"],
            project=pid,
            client=cid,
            latest=latest["id"] if latest else None,
            outcome=latest["outcome"] if latest else None,
        )
    )
    return dict(pid=pid, cid=cid, conflict=conflict, latest=latest, revision=revision)


def _next_step(con, info):
    last = info["latest"]
    if not last or last["outcome"] != "accepted" or last["kind"] != "final" or info["conflict"]:
        return None
    pid = info["pid"]
    if not con.execute(
        """SELECT 1 FROM projects WHERE id=? AND client_id=?
                          AND status NOT IN ('project_closed','archived')""",
        (pid, info["cid"]),
    ).fetchone():
        return None
    visit = con.execute(
        """SELECT start_utc FROM bookings WHERE project_id=?
                      AND (client_id IS NULL OR client_id=?) AND status='confirmed'
                      AND end_utc>datetime('now') ORDER BY start_utc,id LIMIT 1""",
        (pid, info["cid"]),
    ).fetchone()
    if visit:
        return dict(
            label="Review shoot",
            url=f"/admin/studio/projects/{pid}#project-shots",
            start=visit["start_utc"],
        )
    task = con.execute(
        """SELECT t.id FROM project_workflow_steps s JOIN tasks t ON t.id=s.task_id
                     WHERE s.project_id=? AND t.project_id=? AND t.done=0
                     ORDER BY t.due_date,t.id LIMIT 1""",
        (pid, pid),
    ).fetchone()
    if task:
        return dict(label="Review task", url=f"/admin/tasks#task-{task['id']}")
    return dict(label="Review closeout", url=f"/admin/studio/projects/{pid}#project-closeout")


def composer(g):
    with closing(db.connect()) as con:
        con.execute("BEGIN")
        info = _context(con, g)
        info["action"] = _next_step(con, info)
    info["submission_id"] = secrets.token_hex(16) + "." + info["revision"]
    return info


def _reserve(gid, kind, submission_id, reviewed):
    if kind not in KINDS:
        raise HTTPException(400, "Unknown gallery email type.")
    with db.tx() as con:
        g = con.execute("SELECT * FROM galleries WHERE id=?", (gid,)).fetchone()
        if not g or not g["published"]:
            raise HTTPException(409, "Gallery is no longer published.")
        context = _context(con, g)
        nonce, _, revision = submission_id.partition(".")
        if context["conflict"]:
            raise HTTPException(409, "Resolve gallery ownership before sending.")
        if (
            not re.fullmatch(r"[0-9a-f]{32}", nonce)
            or revision != context["revision"]
            or (context["latest"] and not reviewed)
        ):
            raise HTTPException(
                409, "Refresh the gallery and review the last attempt before sending."
            )
        inserted = con.execute(
            """INSERT INTO gallery_mail_attempts(submission_id,gallery_id,project_id,client_id,kind)
               VALUES (?,?,?,?,?) ON CONFLICT(submission_id) DO NOTHING""",
            (submission_id, gid, context["pid"], context["cid"], kind),
        )
        if not inserted.rowcount:
            raise HTTPException(409, "This submission was already attempted. Review its history.")
        return inserted.lastrowid


def _accept(attempt, to, subject):
    with db.tx() as con:
        row = con.execute(
            "SELECT project_id,gallery_id FROM gallery_mail_attempts WHERE id=?", (attempt,)
        ).fetchone()
        mail = con.execute(
            """INSERT INTO emails_log(project_id,doc_kind,doc_id,to_email,subject)
               VALUES (?,'other',?,?,?)""",
            (row["project_id"], row["gallery_id"], to, subject),
        )
        con.execute(
            """UPDATE gallery_mail_attempts SET outcome='accepted',
                    finished_at=datetime('now'),email_log_id=? WHERE id=?""",
            (mail.lastrowid, attempt),
        )


def send(gid, kind, to, subject, message, submission_id, reviewed):
    attempt = _reserve(gid, kind, submission_id, reviewed)
    # Commit the reservation before SMTP. A crash at either boundary leaves
    # 'unknown', never a queue item or permission to transmit again.
    try:
        mailer.send(to, subject, message)
    except (
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError,
        smtplib.SMTPAuthenticationError,
    ):
        db.run(
            """UPDATE gallery_mail_attempts SET outcome='rejected',finished_at=datetime('now')
                  WHERE id=?""",
            (attempt,),
        )
        raise HTTPException(
            502, "Mail server rejected the message. Check the gallery before trying again."
        ) from None
    except Exception:
        log.warning("Gallery mail outcome uncertain for attempt %s", attempt)
        raise HTTPException(
            502, "Send outcome unknown. Check sent mail before sending again."
        ) from None
    try:
        _accept(attempt, to, subject)
    except sqlite3.Error:
        log.error("Unable to record mail acceptance for attempt %s", attempt)
        raise HTTPException(
            503,
            "Mail server accepted the message but logging failed. Check sent mail before resending.",
        ) from None


def workspace(p):
    """Only current, undisputed project and client links can show an attempt."""
    with closing(db.connect()) as con:
        con.execute("BEGIN")
        rows = con.execute(
            """SELECT g.id,g.title,g.project_id,g.client_id,g.published,
                      COUNT(a.id) AS total,COALESCE(SUM(a.status='ready'),0) AS ready,
                      COALESCE(SUM(a.status='failed'),0) AS failed,
                      (SELECT count(*) FROM asset_renditions r JOIN assets x ON x.id=r.asset_id
                        WHERE x.gallery_id=g.id AND r.status='pending') AS pending
               FROM galleries g LEFT JOIN assets a ON a.gallery_id=g.id
               WHERE g.id=? OR g.project_id=? GROUP BY g.id
               ORDER BY g.id IS ? DESC,g.id DESC""",
            (p["gallery_id"], p["id"], p["gallery_id"]),
        ).fetchall()
        verified = []
        disputed = []
        for row in rows:
            pid, cid, conflict = _owner(con, row)
            if conflict or (pid, cid) != (p["id"], p["client_id"]):
                disputed.append(row["id"])
                continue
            history = con.execute(
                """SELECT id,kind,outcome,started_at,finished_at,email_log_id FROM gallery_mail_attempts
                   WHERE gallery_id=? AND project_id=? AND client_id=? ORDER BY id DESC""",
                (row["id"], pid, cid),
            ).fetchall()
            attempts = [
                {
                    **item,
                    "label": {
                        "accepted": "Accepted by mail server",
                        "rejected": "Rejected by mail server",
                    }.get(item["outcome"], "Outcome unknown. Check sent mail before resending."),
                }
                for item in history
            ]
            verified.append(dict(row, history=attempts))
        return dict(rows=verified, disputed=disputed)
