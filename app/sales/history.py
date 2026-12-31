"""One read-only prospect timeline. Contacts, notes and handoffs have their own receipts.
Only task transitions come from audit_log. Never turn today's task into a past event.
"""

import json
from contextlib import closing
from dataclasses import dataclass

from .. import db
from . import rules

PAGE_SIZE = 50
KINDS = {"all": "All", "contact": "Contact", "task": "Task", "handoff": "Handoff", "note": "Notes"}
_TASK_LABELS = {
    "schedule": "Scheduled",
    "reschedule": "Rescheduled",
    "complete": "Completed",
    "cancel": "Canceled",
}

# Sort narrow keys first. Hydrate only this page, even for a long relationship.
_KEYS = """
WITH events(recorded_at, kind, source_id) AS (
    SELECT recorded_at, 'contact', id FROM prospect_contact_events
     WHERE prospect_id=? AND (?='' OR channel=?)
    UNION ALL
    SELECT a.created_at, 'task', a.id
      FROM tasks t JOIN audit_log a ON a.entity_id=t.id
     WHERE t.prospect_id=? AND a.entity_type='prospect_task'
       AND a.action IN ('schedule','reschedule','complete','cancel')
    UNION ALL
    SELECT recorded_at, 'note', id FROM prospect_notes WHERE prospect_id=?
    UNION ALL
    SELECT created_at, 'handoff', prospect_id FROM prospect_handoffs WHERE prospect_id=?
), filtered AS (
    SELECT * FROM events WHERE ?='all' OR kind=?
)
"""
_PAGE = """
, page AS (
    SELECT * FROM filtered
     WHERE ? IS NULL OR (recorded_at, kind, source_id) < (?, ?, ?)
     ORDER BY recorded_at DESC, kind DESC, source_id DESC LIMIT ?
)
SELECT page.*, c.channel, c.direction, c.outcome, c.occurred_on, c.notes,
       n.body AS note_body, n.correction_of_id,
       a.action, a.diff_json, t.title AS task_title, p.title AS project_title, p.id AS project_id
  FROM page
  LEFT JOIN prospect_contact_events c ON page.kind='contact' AND c.id=page.source_id
  LEFT JOIN prospect_notes n ON page.kind='note' AND n.id=page.source_id
  LEFT JOIN audit_log a ON page.kind='task' AND a.id=page.source_id
  LEFT JOIN tasks t ON t.id=a.entity_id
  LEFT JOIN prospect_handoffs h ON page.kind='handoff' AND h.prospect_id=page.source_id
  LEFT JOIN projects p ON p.id=h.project_id AND p.client_id=h.client_id
 ORDER BY page.recorded_at DESC, page.kind DESC, page.source_id DESC
"""


@dataclass(frozen=True)
class Event:
    recorded_at: str
    kind: str
    source_id: int
    label: str
    title: str
    notes: str = ""
    occurred_on: str = ""
    due: str = ""
    project_id: int | None = None


def _event(row) -> Event:
    key = row["recorded_at"], row["kind"], row["source_id"]
    if row["kind"] == "contact":
        return Event(
            *key,
            "Outgoing attempt" if row["direction"] == "out" else "Incoming contact",
            f"{rules.CHANNELS[row['channel']]} · {rules.OUTCOMES[row['outcome']]}",
            notes=row["notes"],
            occurred_on=row["occurred_on"],
        )
    if row["kind"] == "note":
        target = row["correction_of_id"]
        return Event(
            *key,
            "Correction" if target else "Internal note",
            f"Note #{row['source_id']}" + (f" · corrects note #{target}" if target else ""),
            notes=row["note_body"],
        )
    if row["kind"] == "handoff":
        return Event(
            *key,
            "Project handoff",
            (row["project_title"] or "Project unavailable")[:200],
            project_id=row["project_id"],
        )
    # Only surface documented task fields, never the raw audit payload.
    try:
        diff = json.loads(row["diff_json"] or "{}")
    except ValueError:
        diff = {}
    if not isinstance(diff, dict):
        diff = {}
    due = diff.get("due_date")
    if isinstance(due, list) and len(due) == 2 and all(isinstance(d, str) for d in due):
        due = f"{due[0][:10]} → {due[1][:10]}"
    note = diff.get("note")
    return Event(
        *key,
        _TASK_LABELS[row["action"]],
        row["task_title"][:200],
        notes=note[:1000] if isinstance(note, str) else "",
        due=due[:23] if isinstance(due, str) else "",
    )


def page(prospect_id: int, *, kind="all", channel="", before="") -> dict:
    notice = ""
    if kind not in KINDS or (channel and (kind != "contact" or channel not in rules.CHANNELS)):
        kind, channel, before = "all", "", ""
        notice = "Unknown history filter. Showing all activity."
    args = (prospect_id, channel, channel, prospect_id, prospect_id, prospect_id, kind, kind)
    with closing(db.connect()) as con:
        con.execute("BEGIN")
        counts = con.execute(
            "SELECT (SELECT COUNT(*) FROM prospect_contact_events WHERE prospect_id=?),"
            " (SELECT COUNT(*) FROM tasks WHERE prospect_id=?),"
            " EXISTS(SELECT 1 FROM prospect_handoffs WHERE prospect_id=?),"
            " (SELECT COUNT(*) FROM prospect_notes WHERE prospect_id=?)",
            (prospect_id, prospect_id, prospect_id, prospect_id),
        ).fetchone()
        # Resolve the cursor against this prospect and filter. Only a stored tuple
        # can set the boundary, including when a different prospect shares the time.
        anchor = None
        if before:
            if len(before) <= 64:
                anchor = con.execute(
                    _KEYS
                    + "SELECT * FROM filtered WHERE recorded_at || '|' || kind || '|' || source_id = ?",
                    (*args, before),
                ).fetchone()
            if anchor is None:
                notice = "History position unavailable. Showing the newest entries."
        stamp, source, row_id = anchor or (None, None, None)
        rows = con.execute(
            _KEYS + _PAGE, (*args, stamp, stamp, source, row_id, PAGE_SIZE + 1)
        ).fetchall()
    events = [_event(row) for row in rows[:PAGE_SIZE]]
    older = ""
    if len(rows) > PAGE_SIZE:
        last = events[-1]
        older = f"{last.recorded_at}|{last.kind}|{last.source_id}"
    return {
        "events": events,
        "kind": kind,
        "channel": channel,
        "notice": notice,
        "contact_count": counts[0],
        "task_count": counts[1],
        "has_handoff": bool(counts[2]),
        "note_count": counts[3],
        "older": older,
        "has_newer": anchor is not None,
    }
