"""Opt-in Studio tasks. One set per confirmed visit, even after a reschedule."""

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from . import audit, config, db

log = logging.getLogger("mise.project_workflows")

PRESETS = {
    "re": (
        "Real estate",
        (1, 1, 3),
        (
            "Confirm property access, staging and arrival time",
            "Edit listing photos and prepare MLS and full-size exports",
            "Review delivery and check whether the agent needs revisions",
        ),
    ),
    "pl": (
        "Portraits",
        (2, 7, 14),
        (
            "Confirm wardrobe, location and the weather backup",
            "Cull portraits and prepare the proof gallery",
            "Check favorite selections and plan final retouching",
        ),
    ),
    "fb": (
        "Food and beverage",
        (2, 3, 7),
        (
            "Confirm dish order, styling and kitchen timing",
            "Edit hero shots and prepare menu and social crops",
            "Review delivery and seasonal refresh needs",
        ),
    ),
}
CLOSED = ("archived", "project_closed")


class WorkflowConflict(Exception):
    """The page needs to be refreshed before applying changes."""


def settings(specialty, prep, edit, followup):
    if specialty not in PRESETS or not (
        0 <= prep <= 30 and 0 <= edit <= 90 and edit <= followup <= 120
    ):
        raise ValueError(
            "Choose a preset and valid day counts. Follow-up must be on or after editing."
        )
    return {"specialty": specialty, "prep_days": prep, "edit_days": edit, "followup_days": followup}


def _visits(con, pid, since):
    # Follow replacement chains to a stable visit id. The UNION also bounds a
    # corrupt cycle. No lead, manually entered shoot date or payment hold qualifies.
    return con.execute(
        """
        WITH RECURSIVE lineage(visit,start_utc,id,parent) AS (
            SELECT b.id,b.start_utc,b.id,b.reschedule_of FROM bookings b
            JOIN projects p ON p.id=b.project_id
            WHERE p.id=? AND b.status='confirmed' AND b.end_utc>=COALESCE(?,datetime('now'))
              AND (b.client_id IS NULL OR b.client_id=p.client_id)
              AND p.status NOT IN ('archived','project_closed')
            UNION
            SELECT l.visit,l.start_utc,b.id,b.reschedule_of
            FROM lineage l JOIN bookings b ON b.id=l.parent
        )
        SELECT id, MIN(start_utc) AS start_utc, MIN(visit) AS booking_id FROM lineage
        WHERE parent IS NULL GROUP BY id HAVING COUNT(*)=1 ORDER BY start_utc,id
        """,
        (pid, since),
    ).fetchall()


def open_prep_tasks(con, pid):
    """Map a workflow's original visit ids to the current confirmed bookings.

    Use the same chain, cut-off and ambiguity checks as the workflow planner.
    Reading a workspace must never run a sync or recreate a skipped step.
    """
    rows = con.execute(
        """SELECT s.visit_id, t.id, t.due_date, w.started_at
               FROM project_workflow_steps s
               JOIN project_workflows w ON w.project_id=s.project_id AND w.enabled=1
               JOIN tasks t ON t.id=s.task_id AND t.project_id=s.project_id
               WHERE s.project_id=? AND s.step='prep' AND s.withdrawn=0
                 AND t.done=0 AND t.canceled_at IS NULL""",
        (pid,),
    ).fetchall()
    if not rows:
        return {}
    by_root = {row["visit_id"]: row for row in rows}
    since = rows[0]["started_at"]
    return {
        visit["booking_id"]: by_root[visit["id"]]
        for visit in _visits(con, pid, since)
        if visit["id"] in by_root
    }


def _plan(con, pid, options, since):
    titles = PRESETS[options["specialty"]][2]
    offsets = (-options["prep_days"], options["edit_days"], options["followup_days"])
    result = {}
    for visit in _visits(con, pid, since):
        instant = dt.datetime.fromisoformat(visit["start_utc"]).replace(tzinfo=dt.UTC)
        day = instant.astimezone(ZoneInfo(config.TIMEZONE)).date()
        for step, title, offset in zip(("prep", "edit", "followup"), titles, offsets, strict=True):
            result[visit["id"], step] = {
                "title": f"{title} · {day:%b %d} · #{visit['id']}",
                "due_date": (day + dt.timedelta(days=offset)).isoformat(),
            }
    return result


def _history(con, pid):
    return {
        (r["visit_id"], r["step"]): r
        for r in con.execute(
            """
        SELECT s.*, t.done,t.title,t.due_date FROM project_workflow_steps s
        LEFT JOIN tasks t ON t.id=s.task_id AND t.project_id=s.project_id
        WHERE s.project_id=?""",
            (pid,),
        )
    }


def _status(row):
    if row is None or row["withdrawn"]:
        return "Planned"
    if row["task_id"] is None:
        return "Skipped"
    return "Completed" if row["done"] else "Open"


def preview(pid, options):
    with db.tx() as con:
        saved = con.execute("SELECT * FROM project_workflows WHERE project_id=?", (pid,)).fetchone()
        if options is None:
            options = dict(saved) if saved else settings("re", *PRESETS["re"][1])
        history = _history(con, pid)
        rows = []
        for key, item in _plan(con, pid, options, saved["started_at"] if saved else None).items():
            old = history.get(key)
            state = _status(old)
            if state == "Completed":
                item = {"title": old["title"], "due_date": old["due_date"]}
            rows.append({**item, "state": state})
        return {"saved": saved, "options": options, "rows": rows, "presets": PRESETS}


def _sync(con, pid):
    workflow = con.execute(
        """SELECT w.*,p.status FROM project_workflows w
                         JOIN projects p ON p.id=w.project_id WHERE w.project_id=?""",
        (pid,),
    ).fetchone()
    if not workflow:
        return
    enabled = workflow["enabled"] and workflow["status"] not in CLOSED
    planned = _plan(con, pid, workflow, workflow["started_at"]) if enabled else {}
    history = _history(con, pid)
    counts = {"created": 0, "updated": 0, "withdrawn": 0}
    for key, row in history.items():
        if key in planned or _status(row) != "Open":
            continue
        # FK SET NULL records the retired task. Operator deletions lack the
        # withdrawn marker, so the next pass respects them as permanent skips.
        removed = con.execute(
            "DELETE FROM tasks WHERE id=? AND project_id=? AND done=0", (row["task_id"], pid)
        ).rowcount
        if removed:
            con.execute(
                """UPDATE project_workflow_steps SET withdrawn=1
                           WHERE project_id=? AND visit_id=? AND step=?""",
                (pid, *key),
            )
            counts["withdrawn"] += 1
    for key, item in planned.items():
        old = history.get(key)
        state = _status(old)
        values = (item["title"], item["due_date"])
        if state == "Planned":
            task_id = con.execute(
                "INSERT INTO tasks(title,due_date,project_id) VALUES (?,?,?)", (*values, pid)
            ).lastrowid
            con.execute(
                """INSERT INTO project_workflow_steps(project_id,visit_id,step,task_id)
                 VALUES (?,?,?,?) ON CONFLICT(project_id,visit_id,step) DO UPDATE SET
                 task_id=excluded.task_id,withdrawn=0""",
                (pid, *key, task_id),
            )
            counts["created"] += 1
        elif state == "Open" and values != (old["title"], old["due_date"]):
            counts["updated"] += con.execute(
                """UPDATE tasks SET title=?,due_date=?
                         WHERE id=? AND project_id=? AND done=0""",
                (*values, old["task_id"], pid),
            ).rowcount
    if workflow["enabled"] and not enabled:
        con.execute(
            "UPDATE project_workflows SET enabled=0, revision=revision+1 WHERE project_id=?", (pid,)
        )
        audit.log(con, "project", pid, "workflow_auto_paused", actor="system")
    con.execute(
        "UPDATE project_workflows SET last_run_at=datetime('now') WHERE project_id=?", (pid,)
    )
    if any(counts.values()):
        audit.log(con, "project", pid, "workflow_tasks", actor="system", diff=counts)


def configure(pid, revision, options):
    """None pauses. A stale tab cannot silently re-enable a paused workflow."""
    with db.tx() as con:
        row = con.execute(
            """SELECT p.status,COALESCE(w.revision,0) AS revision FROM projects p
                LEFT JOIN project_workflows w ON w.project_id=p.id WHERE p.id=?""",
            (pid,),
        ).fetchone()
        if not row or row["revision"] != revision:
            raise WorkflowConflict("This project changed. Reload the workflow before saving.")
        if options is None:
            if not revision:
                raise WorkflowConflict("There is no workflow to pause.")
            con.execute(
                "UPDATE project_workflows SET enabled=0,revision=revision+1 WHERE project_id=?",
                (pid,),
            )
        else:
            if row["status"] in CLOSED:
                raise WorkflowConflict("Reopen the project before enabling a workflow.")
            con.execute(
                """INSERT INTO project_workflows
                (project_id,enabled,specialty,prep_days,edit_days,followup_days)
                VALUES (:pid,1,:specialty,:prep_days,:edit_days,:followup_days)
                ON CONFLICT(project_id) DO UPDATE SET enabled=1,specialty=excluded.specialty,
                prep_days=excluded.prep_days,edit_days=excluded.edit_days,
                followup_days=excluded.followup_days,revision=revision+1""",
                {**options, "pid": pid},
            )
        audit.log(
            con, "project", pid, "workflow_saved" if options else "workflow_paused", diff=options
        )
        _sync(con, pid)


def sweep():
    """Serialize per project and isolate a bad visit from the rest of the studio."""
    for row in db.all_("SELECT project_id FROM project_workflows WHERE enabled=1"):
        pid = row["project_id"]
        try:
            with db.tx() as con:
                _sync(con, pid)
        except Exception:
            log.exception("Workflow failed for project %s", pid)
