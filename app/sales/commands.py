"""Sales writes with explicit transaction ownership; no HTTP routes or providers.

``change_followup`` and ``move_prospect_on_board`` own their standalone transactions.
``apply_task_change`` joins its caller's existing transaction, keeping contact/handoff
writes and audit atomic. Callers still own authentication, signed input verification
and presentation.
"""

from .. import audit, db, outreach
from . import rules


def require_prospect(con, prospect_id):
    if not con.execute("SELECT 1 FROM prospects WHERE id=?", (prospect_id,)).fetchone():
        raise rules.ActivityError("Prospect not found.", 404)


def apply_task_change(
    con, prospect_id, task_id, version, action, note, due_date="", *, allow_retry=True
):
    """Apply validated values on the caller's open ``db.tx()`` connection.

    Never begin or commit here. The standalone task command allows an exact retry;
    a new contact or handoff must pass ``allow_retry=False`` so it cannot reuse an
    earlier transition. Their own operation receipts handle full-command retries.
    """
    task = con.execute(
        "SELECT * FROM tasks WHERE id=? AND prospect_id=?", (task_id, prospect_id)
    ).fetchone()
    if task is None:
        raise rules.ActivityError("This follow-up does not belong to this prospect.", 404)
    digest = rules.command_digest(
        {
            "prospect_id": prospect_id,
            "task_id": task_id,
            "version": version,
            "action": action,
            "note": note,
            "due_date": due_date,
        }
    )
    if allow_retry and task["version"] == version + 1 and task["last_command_digest"] == digest:
        return  # Exact retry of the most recent successful command; no audit/write.
    if task["version"] != version or task["done"] or task["canceled_at"]:
        raise rules.ActivityError(
            "This action changed since the form opened. Your entries are preserved; review the current action before trying again.",
            409,
        )
    if action == "complete":
        con.execute(
            "UPDATE tasks SET done=1, done_at=datetime('now'), completion_note=?, version=version+1, last_command_digest=? WHERE id=?",
            (note, digest, task_id),
        )
    elif action == "cancel":
        con.execute(
            "UPDATE tasks SET canceled_at=datetime('now'), cancel_reason=?, version=version+1, last_command_digest=? WHERE id=?",
            (note, digest, task_id),
        )
    else:
        con.execute(
            "UPDATE tasks SET due_date=?, version=version+1, last_command_digest=? WHERE id=?",
            (due_date, digest, task_id),
        )
    audit.log(
        con,
        "prospect_task",
        task_id,
        action,
        diff={
            "prospect_id": prospect_id,
            "version": [version, version + 1],
            "note": note,
            "due_date": [task["due_date"], due_date]
            if action == "reschedule"
            else task["due_date"],
        },
    )


def insert_contact(
    con,
    prospect_id,
    *,
    operation_key,
    digest,
    channel,
    direction,
    outcome,
    occurred_on,
    notes,
    task_id=None,
    task_action="keep",
):
    """Append one validated contact and its audit on the caller's open transaction."""
    event_id = con.execute(
        "INSERT INTO prospect_contact_events (prospect_id,operation_key,request_digest,channel,direction,outcome,occurred_on,notes,task_id,task_action) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            prospect_id,
            operation_key,
            digest,
            channel,
            direction,
            outcome,
            occurred_on,
            notes,
            task_id,
            task_action,
        ),
    ).lastrowid
    audit.log(
        con,
        "prospect_contact",
        event_id,
        "record",
        diff={
            "prospect_id": prospect_id,
            "channel": channel,
            "direction": direction,
            "outcome": outcome,
            "occurred_on": occurred_on,
            "notes": notes,
            "provenance": "manual",
            "task_id": task_id,
            "task_action": task_action,
        },
    )
    return event_id


def insert_followup(con, prospect_id, *, title, due_date, operation_key, digest, today):
    """Schedule the one pending next action on the caller's open transaction."""
    policy = outreach.for_prospect(con, prospect_id, today)
    if reason := outreach.blocked_reason(policy):
        raise rules.ActivityError(reason, 409)
    if con.execute(
        "SELECT 1 FROM tasks WHERE prospect_id=? AND done=0 AND canceled_at IS NULL",
        (prospect_id,),
    ).fetchone():
        raise rules.ActivityError(
            "This prospect already has a next action. Review or reschedule it first.", 409
        )
    task_id = con.execute(
        "INSERT INTO tasks (title,due_date,prospect_id,schedule_key,schedule_digest) VALUES (?,?,?,?,?)",
        (title, due_date, prospect_id, operation_key, digest),
    ).lastrowid
    audit.log(
        con,
        "prospect_task",
        task_id,
        "schedule",
        diff={"prospect_id": prospect_id, "title": title, "due_date": due_date},
    )
    return task_id


def change_followup(prospect_id, task_id, *, action, version, note, due_date=""):
    """Validate and commit one explicit task change with its audit record.

    This accepts form-shaped values without depending on a request. Error handling
    and the fixed local return destination remain in the HTTP adapter.
    """
    parsed_version, clean_note, clean_date = rules.task_change_values(
        action, version, note, due_date.strip()
    )
    with db.tx() as con:
        require_prospect(con, prospect_id)
        apply_task_change(con, prospect_id, task_id, parsed_version, action, clean_note, clean_date)


def _board_action_link(prospect_id: int, action: str, facts: dict) -> tuple[str, str]:
    base = f"/admin/studio/prospects/{prospect_id}"
    if action == "handoff":
        return "Start opportunity", f"{base}/handoff"
    if action == "contact":
        return "Log contact", f"{base}#prospect-activity"
    if action == "outreach":
        return "Outreach preferences", f"{base}/outreach"
    if action == "project" and facts.get("linked_project_id"):
        return "Open linked project", f"/admin/studio/projects/{facts['linked_project_id']}"
    return "Open prospect", base


def move_prospect_on_board(
    prospect_id: int,
    *,
    target_lane: str,
    expected_qualification: str = "",
    today: str,
    via: str = "board",
) -> dict:
    """Re-verify live facts under write lock and apply an allowed qualification move.

    Never modifies contact events, tasks, handoffs, clients, projects, or preferences.
    Raises BoardMoveRefused (409) when the move requires a reviewed workflow or hit a race.
    """
    if target_lane not in rules.BOARD_LANE_MAP:
        raise rules.BoardMoveRefused(
            "Choose one of the listed board columns.",
            action_label="Reload board",
            action_href="/admin/studio/prospects/board",
            status=400,
        )
    if expected_qualification and expected_qualification not in rules.QUALIFICATIONS:
        raise rules.BoardMoveRefused(
            "The board state was invalid. Reload the board before trying again.",
            action_label="Reload board",
            action_href="/admin/studio/prospects/board",
            status=400,
        )

    with db.tx() as con:
        prospect = con.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        if prospect is None:
            raise rules.ActivityError("Prospect not found.", 404)

        handoff = con.execute(
            "SELECT project_id FROM prospect_handoffs WHERE prospect_id=?", (prospect_id,)
        ).fetchone()
        last_attempt = con.execute(
            "SELECT MAX(occurred_on) AS d FROM prospect_contact_events "
            "WHERE prospect_id=? AND direction='out'",
            (prospect_id,),
        ).fetchone()
        latest_resp = con.execute(
            "SELECT outcome FROM prospect_contact_events "
            "WHERE prospect_id=? AND outcome IN ('conversation','reply_received','not_interested') "
            "ORDER BY occurred_on DESC, id DESC LIMIT 1",
            (prospect_id,),
        ).fetchone()

        facts = {
            "id": prospect["id"],
            "qualification": prospect["qualification"],
            "linked_project_id": handoff["project_id"] if handoff else None,
            "last_attempt_on": last_attempt["d"] if last_attempt else None,
            "latest_response_outcome": latest_resp["outcome"] if latest_resp else None,
        }
        policy = outreach.for_prospect(con, prospect_id, today)
        held = bool(policy["held"])
        from_lane = rules.lane_for(facts, held=held)

        # Evaluate fact gates first so a forged move to handed_off/contacted/engaged/on_hold
        # always gets the clearest domain refusal.
        plan = rules.drop_plan(target_lane, facts, held=held)
        if plan["kind"] == "refuse":
            label, href = _board_action_link(prospect_id, plan["action"], facts)
            raise rules.BoardMoveRefused(
                plan["reason"], action_label=label, action_href=href, status=409
            )

        if plan["kind"] == "noop":
            return {
                "changed": False,
                "business": prospect["business"],
                "from_lane": from_lane,
                "to_lane": from_lane,
                "reopen": False,
            }

        # Stale-tab concurrency guard: if another tab already changed qualification, stop.
        if expected_qualification and prospect["qualification"] != expected_qualification:
            raise rules.BoardMoveRefused(
                f"{prospect['business']} changed in another tab. Review the current prospect before moving it.",
                action_label="Review current prospect",
                action_href=f"/admin/studio/prospects/{prospect_id}",
                status=409,
            )

        old_qual = prospect["qualification"]
        new_qual = plan["qualification"]
        if old_qual == new_qual:
            return {
                "changed": False,
                "business": prospect["business"],
                "from_lane": from_lane,
                "to_lane": from_lane,
                "reopen": False,
            }

        con.execute(
            "UPDATE prospects SET qualification=?, updated_at=datetime('now') WHERE id=?",
            (new_qual, prospect_id),
        )
        updated_facts = {**facts, "qualification": new_qual}
        to_lane = rules.lane_for(updated_facts, held=held)
        audit.log(
            con,
            "prospect",
            prospect_id,
            "qualification",
            diff={
                "qualification": [old_qual, new_qual],
                "lane": [from_lane, to_lane],
                "via": via,
            },
        )
        return {
            "changed": True,
            "business": prospect["business"],
            "from_lane": from_lane,
            "to_lane": to_lane,
            "reopen": bool(plan.get("reopen")),
        }
