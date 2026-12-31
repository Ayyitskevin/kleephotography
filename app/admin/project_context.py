"""Read-only preparation for the admin project page. Never infer links from contact details."""

import json
from contextlib import closing

from .. import db, project_workflows

STAGE_LABELS = {
    "inquiry_received": "Inquiry",
    "consultation_call": "Intro call",
    "proposal_sent": "Proposal",
    "contract_signed": "Contract",
    "retainer_paid": "Retainer",
    "session_planning": "Shoot",
    "project_closed": "Closed",
    "archived": "Archived",
}


def project_events(project, sources):
    """Read only known transitions and explicit handoffs. Never echo audit payloads."""
    rows = db.all_(
        """SELECT created_at, diff_json FROM audit_log
           WHERE entity_type='project' AND entity_id=? AND action='stage_move' AND created_at>=?
           ORDER BY created_at DESC, id DESC""",
        (project["id"], project["created_at"]),
    )
    events = []
    for row in rows:
        try:
            change = json.loads(row["diff_json"] or "{}")
        except (TypeError, ValueError):
            continue
        status = change.get("status") if isinstance(change, dict) else None
        if not isinstance(status, list) or len(status) != 2:
            continue
        if not all(isinstance(key, str) and key in STAGE_LABELS for key in status):
            continue
        old, new = status
        if old != new:
            events.append(
                {
                    "ts": row["created_at"],
                    "kind": "stage",
                    "text": f"Stage changed from {STAGE_LABELS[old]} to {STAGE_LABELS[new]}",
                }
            )
    for source in sources:
        events.append(
            {
                "ts": source["created_at"],
                "kind": "handoff",
                "text": f"Prospect linked to this project · {source['business']}",
                "url": f"/admin/studio/prospects/{source['prospect_id']}/handoff",
                "link_label": "View handoff",
            }
        )
    return events


def gallery_activity(history, emails):
    """Use verified attempts. The generic email log also holds non-gallery mail."""
    attempts = []
    linked = set()
    for gallery in history["rows"]:
        for item in gallery["history"]:
            if item["outcome"] == "accepted" and item["email_log_id"] is not None:
                linked.add((item["email_log_id"], gallery["id"]))
            attempts.append(
                {
                    "ts": item["finished_at"] or item["started_at"],
                    "kind": "gallery",
                    "text": f"{item['kind'].title()} email · {gallery['title']} · {item['label']}",
                    "url": f"#gallery-email-{item['id']}",
                    "link_label": "View attempt",
                    "id": item["id"],
                }
            )
    # SQLite timestamps can tie across galleries. The final time sort is stable.
    attempts.sort(key=lambda event: event["id"], reverse=True)
    remaining = [
        email
        for email in emails
        if email["doc_kind"] != "other" or (email["id"], email["doc_id"]) not in linked
    ]
    return attempts, remaining


# Shared by the repeat-project chooser and the advisory sales list.
_UPCOMING = """
WITH upcoming AS (
    SELECT id, project_id, client_id, COALESCE(datetime(start_utc),start_utc) AS start_utc
    FROM bookings
    WHERE status='confirmed' AND COALESCE(datetime(end_utc),end_utc) > datetime('now')
)
"""


def review_work(project_ids):
    """One task and one appointment summary per visible project, with no join fan-out."""
    if not project_ids:
        return {}
    marks = ",".join("?" * len(project_ids))
    rows = db.all_(
        _UPCOMING
        + f""", work AS (
            SELECT project_id, id, title, due_date,
                   ROW_NUMBER() OVER (
                       PARTITION BY project_id ORDER BY NULLIF(due_date,'') IS NULL, due_date, id DESC
                   ) AS position
              FROM tasks WHERE project_id IN ({marks}) AND done=0 AND canceled_at IS NULL
        )
        SELECT p.id, w.id AS task_id, w.title AS task_title, w.due_date, MIN(b.start_utc) AS next_visit
          FROM projects p LEFT JOIN work w ON w.project_id=p.id AND w.position=1
          LEFT JOIN upcoming b ON b.project_id=p.id AND (b.client_id IS NULL OR b.client_id=p.client_id)
         WHERE p.id IN ({marks}) GROUP BY p.id""",
        (*project_ids, *project_ids),
    )
    return {r["id"]: r for r in rows}


def client_projects(client_id: int, *, active_only: bool = False):
    """Show the same confirmed visits as the workspace, in one query per client.

    Keep the client history in creation order. When choosing a job for another
    visit, show active jobs with the nearest confirmed visit first.
    """
    return db.all_(
        _UPCOMING
        + """
           SELECT p.id, p.title, p.status, p.shoot_date, p.created_at,
                  COUNT(b.id) AS visit_count, MIN(b.start_utc) AS next_visit,
                  MIN(b.start_utc) <= datetime('now') AS in_progress
           FROM projects p LEFT JOIN upcoming b
             ON b.project_id=p.id AND (b.client_id IS NULL OR b.client_id=p.client_id)
           WHERE p.client_id=? AND (?=0 OR p.status NOT IN ('archived','project_closed'))
           GROUP BY p.id
           ORDER BY CASE WHEN ? THEN MIN(b.start_utc) END ASC NULLS LAST,
                    p.created_at DESC, p.id DESC""",
        (client_id, active_only, active_only),
    )


def _missing_intake(booking):
    if not booking["slug"].startswith("re-"):
        return []
    fields = (
        ("venue_address", "property address"),
        ("parking_notes", "access or parking notes"),
        ("onsite_contact", "on-site contact"),
    )
    return [label for key, label in fields if not (booking[key] or "").strip()]


def workspace(project, today: str, delivery) -> dict:
    key = (project["id"], project["client_id"])
    # A legacy booking can have a project link without a separate client
    # stamp. Keep that explicit link but exclude conflicting client stamps.
    with closing(db.connect()) as con:
        con.execute("BEGIN")
        bookings = con.execute(
            """WITH visits AS (
                   SELECT b.id, COALESCE(datetime(b.start_utc),b.start_utc) AS start_utc,
                          COALESCE(datetime(b.end_utc),b.end_utc) AS end_utc,
                          b.venue_address, b.dish_count, b.onsite_contact, b.parking_notes,
                          b.style_refs, b.notes, e.name AS event_name, e.slug
                   FROM bookings b JOIN event_types e ON e.id=b.event_type_id
                   WHERE b.project_id=? AND (b.client_id IS NULL OR b.client_id=?)
                     AND b.status='confirmed'
               )
               SELECT *, end_utc <= datetime('now') AS past, start_utc <= datetime('now') AS started
               FROM visits ORDER BY start_utc, id""",
            key,
        ).fetchall()
        prep = project_workflows.open_prep_tasks(con, project["id"])
        task = con.execute(
            """SELECT id, title, due_date, COUNT(*) OVER() AS total FROM tasks
               WHERE project_id=? AND done=0 AND canceled_at IS NULL
               ORDER BY NULLIF(due_date,'') IS NULL, due_date, id DESC LIMIT 1""",
            (project["id"],),
        ).fetchone()
    visits = [
        {**row, "prep_task": prep.get(row["id"]), "missing_intake": _missing_intake(row)}
        for row in bookings
        if not row["past"]
    ]
    previous = next((row for row in reversed(bookings) if row["past"]), None)

    # A conversion can be undone. Only show threads that still belong to this job.
    briefs = db.all_(
        """SELECT i.id, i.message, i.service, i.shoot_date, i.created_at,
                  m.direction, m.body, m.created_at AS last_at, m.channel
           FROM inquiries i
           LEFT JOIN messages m ON m.id=(
               SELECT id FROM messages WHERE inquiry_id=i.id
               ORDER BY created_at DESC, id DESC LIMIT 1
           )
           WHERE i.converted_project_id=? AND i.converted_client_id=?
             AND i.converted_at IS NOT NULL
           ORDER BY COALESCE(m.created_at,i.created_at) DESC, i.id DESC""",
        key,
    )
    due = task["due_date"] if task else None
    board_url = f"/admin/tasks?project_id={project['id']}"
    task_url = f"{board_url}#task-{task['id']}" if task else board_url
    # Suggestions only. A client request never turns into a confirmed session.
    if task and due and due <= today:
        label, url = "Review overdue task" if due < today else "Review today’s task", task_url
    elif delivery and delivery["failed"]:
        label, url = "Review failed files", f"/admin/galleries/{delivery['gallery']['id']}"
    elif visits and visits[0]["prep_task"]:
        label, url = "Review prep task", f"{board_url}#task-{visits[0]['prep_task']['id']}"
    elif visits:
        label, url = "Review shot list", "#project-shots"
    elif task:
        label, url = "Review next task", task_url
    elif delivery:
        label, url = "Review gallery", f"/admin/galleries/{delivery['gallery']['id']}"
    elif briefs:
        label, url = "Review inquiry", f"/admin/inbox?tab=archived&sel={briefs[0]['id']}"
    elif previous:
        label, url = "Open gallery library", "/admin/galleries"
    else:
        label, url = "Review schedule", "/admin/scheduling/bookings"
    return {
        "visits": visits,
        "previous": previous,
        "briefs": briefs,
        "task": task,
        "task_url": task_url,
        "board_url": board_url,
        "today": today,
        "action": {"label": label, "url": url},
    }
