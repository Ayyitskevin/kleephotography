"""Review terminal stage changes using the same snapshot as the eventual write."""

from fastapi import HTTPException

from .. import audit, db, scheduling
from .. import project_workflows as workflows
from ..sales import rules

DESTINATIONS = {"project_closed": "Close project", "archived": "Archive project"}


def project(con, pid):
    p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "Project missing")
    return p


def _bookings(con, p, now):
    # A paid slot claims its invitation before confirmation links it to Studio.
    params = (p["id"], p["id"])
    rows = con.execute(
        """SELECT b.id,b.status,b.project_id,b.client_id,b.reschedule_of,b.start_utc,b.end_utc
             FROM bookings b WHERE b.project_id=? OR b.id IN
             (SELECT booking_id FROM project_booking_invites WHERE project_id=?)
             ORDER BY b.start_utc,b.id""",
        params,
    ).fetchall()
    visits = []
    pending = []
    conflict = False
    for row in rows:
        if row["reschedule_of"] is not None:
            parent = con.execute(
                "SELECT client_id,project_id FROM bookings WHERE id=?", (row["reschedule_of"],)
            ).fetchone()
            if (
                not parent
                or parent["project_id"] not in (None, p["id"])
                or parent["client_id"] not in (None, p["client_id"])
            ):
                conflict = True
        if row["status"] not in ("confirmed", "pending_payment"):
            continue
        if row["client_id"] not in (None, p["client_id"]) or row["project_id"] not in (
            None,
            p["id"],
        ):
            conflict = True
        elif row["status"] == "pending_payment" or row["project_id"] is None:
            pending.append(row["id"])
        elif scheduling._confirmed_lineage_ids(con, row["id"]) != {row["id"]}:
            conflict = True
        elif row["end_utc"] > now:
            visits.append(row)
    return rows, visits, pending, conflict


def _galleries(con, p):
    return con.execute(
        """SELECT g.id,g.client_id,g.project_id,g.published,
              EXISTS(SELECT 1 FROM projects x WHERE x.gallery_id=g.id AND x.id<>?) AS disputed,
              (SELECT COUNT(*) FROM assets a WHERE a.gallery_id=g.id) AS total,
              (SELECT COUNT(*) FROM assets a WHERE a.gallery_id=g.id AND a.status='ready') AS ready,
              (SELECT COUNT(*) FROM assets a JOIN asset_renditions r ON r.asset_id=a.id
                   WHERE a.gallery_id=g.id AND r.status='pending') AS pending
           FROM galleries g WHERE g.project_id=? OR g.id=? ORDER BY g.id""",
        (p["id"], p["id"], p["gallery_id"]),
    ).fetchall()


def review(con, p, status, now):
    if status not in DESTINATIONS:
        raise HTTPException(400, "Choose close or archive")
    pid = p["id"]
    bookings, visits, pending, conflict = _bookings(con, p, now)
    invites = con.execute(
        """SELECT id,client_id,booking_id,claimed_at,revoked_at,expires_at
           FROM project_booking_invites WHERE project_id=? ORDER BY id""",
        (pid,),
    ).fetchall()
    unused = [
        r["id"]
        for r in invites
        if not r["claimed_at"] and not r["revoked_at"] and r["expires_at"] > now
    ]
    galleries = _galleries(con, p)
    if p["gallery_id"] and not any(g["id"] == p["gallery_id"] for g in galleries):
        conflict = True
    if any(r["client_id"] != p["client_id"] for r in invites) or any(
        r["disputed"]
        or r["client_id"] not in (None, p["client_id"])
        or r["project_id"] not in (None, pid)
        for r in galleries
    ):
        conflict = True
    workflow = con.execute("SELECT * FROM project_workflows WHERE project_id=?", (pid,)).fetchone()
    enabled = bool(workflow and workflow["enabled"])
    history = workflows._history(con, pid)
    plan = workflows._plan(con, pid, workflow, workflow["started_at"]) if enabled else {}
    outstanding = []
    for key in sorted(set(plan) | set(history)):
        step = history.get(key)
        state = workflows._status(step)
        if state == "Open" or (state == "Planned" and key in plan):
            task = step if state == "Open" else plan[key]
            outstanding.append(
                dict(
                    visit=key[0],
                    step=key[1],
                    state=state,
                    task_id=None if state == "Planned" else task["task_id"],
                    due=task["due_date"],
                )
            )
    manual = con.execute(
        """SELECT id,title,due_date,version FROM tasks t
           WHERE t.project_id=? AND done=0 AND canceled_at IS NULL
           AND NOT EXISTS(SELECT 1 FROM project_workflow_steps s WHERE s.task_id=t.id)
           ORDER BY id""",
        (pid,),
    ).fetchall()
    warnings = []
    if manual:
        warnings.append(f"{len(manual)} manual reminder(s) will stay open in Tasks.")
    if not galleries:
        warnings.append("No gallery is linked.")
    elif any(
        not r["total"] or r["ready"] != r["total"] or r["pending"] or not r["published"]
        for r in galleries
    ):
        warnings.append("Some galleries are unpublished, empty or still need processing.")
    if status == "project_closed":
        warnings.append(
            "Confirm the handoff, including any delivery outside Mise. Email alone cannot verify receipt."
        )
    # Include stable facts, not the current second or a scheduler heartbeat.
    key = rules.command_digest(
        dict(
            project=dict(p),
            destination=status,
            bookings=list(map(dict, bookings)),
            visits=[r["id"] for r in visits],
            pending=pending,
            conflict=conflict,
            invites=list(map(dict, invites)),
            unused=unused,
            revision=workflow["revision"] if workflow else None,
            enabled=enabled,
            history=[dict(history[k]) for k in sorted(history)],
            pending_steps=outstanding,
            manual=list(map(dict, manual)),
            galleries=list(map(dict, galleries)),
            warnings=warnings,
        )
    )
    return dict(
        p=p,
        status=status,
        label=DESTINATIONS[status],
        key=key,
        enabled=enabled,
        conflict=conflict,
        visits=visits,
        pending=pending,
        unused=unused,
        steps=sorted(outstanding, key=lambda s: s["due"] or ""),
        warnings=warnings,
        blocked=bool(conflict or visits or pending or unused or outstanding),
    )


def pause(con, pid):
    if con.execute(
        """UPDATE project_workflows SET enabled=0,revision=revision+1
                      WHERE project_id=? AND enabled=1""",
        (pid,),
    ).rowcount:
        audit.log(con, "project", pid, "workflow_auto_paused", actor="system")


def recovery():
    """Potentially stranded work, without guessing why the stage changed."""
    return db.all_(
        """SELECT p.id,p.title,p.status,
                 (SELECT COUNT(*) FROM project_workflow_steps s
                   WHERE s.project_id=p.id AND s.withdrawn=1) AS withdrawn
           FROM projects p WHERE p.status IN ('archived','project_closed')
             AND (EXISTS(SELECT 1 FROM bookings b WHERE b.project_id=p.id AND
                   ((b.status='confirmed' AND b.end_utc>datetime('now')) OR b.status='pending_payment'))
               OR EXISTS(SELECT 1 FROM project_booking_invites i JOIN bookings b ON b.id=i.booking_id
                  WHERE i.project_id=p.id AND (b.status='pending_payment'
                    OR (b.status='confirmed' AND b.project_id IS NULL))))
           ORDER BY p.id DESC"""
    )
