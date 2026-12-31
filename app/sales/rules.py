"""Shared sales values, validation and identities; no HTTP, database or provider access."""

import datetime as dt
import hashlib
import json
import re

QUALIFICATIONS = {
    "unreviewed": "Needs research",
    "potential_fit": "Potential fit",
    "not_fit": "Not a fit",
}
CHANNELS = {
    "email": "Email",
    "sms": "Text message",
    "call": "Phone call",
    "in_person": "In person",
    "other": "Other",
}
DIRECTIONS = {"out": "Outbound", "in": "Inbound"}
OUTCOMES = {
    "attempted": "Attempted contact",
    "no_answer": "No answer",
    "voicemail": "Left voicemail",
    "sent": "Manually sent",
    "conversation": "Had a conversation",
    "reply_received": "Received a reply",
    "not_interested": "Not interested",
    "other": "Other",
}
REPLY_OUTCOMES = {"reply_received", "conversation", "not_interested"}

BOARD_LANES = (
    {
        "key": "research",
        "label": "Needs research",
        "empty_hint": "Add a business to start researching outbound fits.",
        "open": True,
        "dot_token": "--sr-ink-soft",
    },
    {
        "key": "ready",
        "label": "Ready to pitch",
        "empty_hint": "Qualify researched prospects as Potential fit to stage outreach.",
        "open": True,
        "dot_token": "--sr-stock-re",
    },
    {
        "key": "contacted",
        "label": "Outreach sent",
        "empty_hint": "Log an outgoing call, email, text, or visit on a prospect to track outreach.",
        "open": True,
        "dot_token": "--sr-amber",
    },
    {
        "key": "engaged",
        "label": "In conversation",
        "empty_hint": "Log a reported reply or live conversation to move prospects here.",
        "open": True,
        "dot_token": "--sr-stock-pl",
    },
    {
        "key": "handed_off",
        "label": "Handed off",
        "empty_hint": "Use Start opportunity on an engaged prospect to link a real client and project.",
        "open": True,
        "dot_token": "--sr-ok",
    },
    {
        "key": "on_hold",
        "label": "On hold",
        "empty_hint": "Paused, stopped, or fully channel-excluded prospects appear here.",
        "open": False,
        "dot_token": "--sr-warn",
    },
    {
        "key": "closed",
        "label": "Closed / Not fit",
        "empty_hint": "Prospects marked Not a fit or Not interested collect here.",
        "open": False,
        "dot_token": "--sr-ink-faint",
    },
)
BOARD_LANE_MAP = {lane["key"]: lane for lane in BOARD_LANES}
BOARD_LANE_KEYS = tuple(lane["key"] for lane in BOARD_LANES)
OPEN_BOARD_LANES = tuple(lane["key"] for lane in BOARD_LANES if lane["open"])
# Same threshold as the project Sales review. It flags work for review.
# No task, contact or qualification changes when the threshold is reached.
QUIET_DAYS = 7

# One pick on the board's log form says channel, direction and outcome together.
# Every entry is a combination contact_values() accepts; rarer ones stay on the
# prospect page's full form.
BOARD_LOG_GROUPS = (
    (
        "I reached out",
        (
            ("emailed", "Emailed them", "email", "out", "sent"),
            ("texted", "Texted them", "sms", "out", "sent"),
            ("no_answer", "Called, no answer", "call", "out", "no_answer"),
            ("voicemail", "Called, left a voicemail", "call", "out", "voicemail"),
            ("called_talked", "Called and talked", "call", "out", "conversation"),
            ("visited", "Stopped by, nobody free", "in_person", "out", "attempted"),
            ("visited_talked", "Stopped by and talked", "in_person", "out", "conversation"),
            ("messaged", "Messaged another way", "other", "out", "attempted"),
        ),
    ),
    (
        "They got back to me",
        (
            ("they_emailed", "They emailed back", "email", "in", "reply_received"),
            ("they_texted", "They texted back", "sms", "in", "reply_received"),
            ("they_called", "They called and we talked", "call", "in", "conversation"),
            ("they_replied", "They answered another way", "other", "in", "reply_received"),
        ),
    ),
    (
        "They said no",
        (
            ("no_email", "Not interested, by email", "email", "in", "not_interested"),
            ("no_call", "Not interested, on a call", "call", "in", "not_interested"),
            ("no_other", "Not interested, another way", "other", "in", "not_interested"),
        ),
    ),
)
BOARD_LOG_CHOICES = {
    key: {"label": label, "channel": channel, "direction": direction, "outcome": outcome}
    for _group, choices in BOARD_LOG_GROUPS
    for key, label, channel, direction, outcome in choices
}


class ActivityError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class BoardMoveRefused(ActivityError):
    """Structured refusal when a Kanban move needs a reviewed workflow or hit a race."""

    def __init__(
        self,
        message: str,
        *,
        action_label: str = "",
        action_href: str = "",
        status: int = 409,
        opens_log: bool = False,
    ):
        super().__init__(message, status=status)
        self.opens_log = opens_log
        self.action_label = action_label
        self.action_href = action_href


def command_digest(values: dict) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def clean_text(value: str, label: str, limit: int, *, required: bool = False) -> str:
    value = value.strip()
    if "\x00" in value or len(value) > limit or (required and not value):
        raise ActivityError(f"Enter {label} between {1 if required else 0} and {limit} characters.")
    return value


def date_value(value: str, label: str) -> str:
    try:
        parsed = dt.date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
    except ValueError:
        raise ActivityError(f"Choose a real {label} in YYYY-MM-DD format.") from None
    return value


def positive_id(value: str, label: str) -> int:
    if not re.fullmatch(r"[0-9]{1,18}", value) or int(value) < 1:
        raise ActivityError(f"The {label} is invalid. Reopen this prospect and review the form.")
    return int(value)


def operation_key(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", value):
        raise ActivityError(
            "The operation key is invalid. Reopen this prospect to start a new form."
        )
    return value


def text_key(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def phone_key(value: str | None) -> str:
    # US ten-digit and +1 forms are equivalent. Never guess other country codes.
    # Extensions are not accepted by capture; keep legacy extensions distinct.
    digits = re.sub(r"[^0-9]", "", value or "")
    return "1" + digits if len(digits) == 10 else digits


def task_change_values(action, version, note, due_date):
    if action not in {"complete", "reschedule", "cancel"}:
        raise ActivityError("Choose complete, reschedule, or cancel.")
    parsed_version = positive_id(version, "action version")
    note = clean_text(note, "a completion note or change reason", 1000, required=True)
    due_date = date_value(due_date, "due date") if action == "reschedule" else ""
    return parsed_version, note, due_date


def contact_values(channel, direction, outcome, occurred_on, notes, *, today):
    """Validate one reported contact. Shared by the prospect page and the board."""
    if channel not in CHANNELS or direction not in DIRECTIONS or outcome not in OUTCOMES:
        raise ActivityError("Choose a listed channel, direction, and outcome.")
    if (direction == "in" and outcome in {"attempted", "no_answer", "voicemail", "sent"}) or (
        direction == "out" and outcome == "reply_received"
    ):
        raise ActivityError("That outcome does not match the contact direction.")
    if outcome in {"no_answer", "voicemail"} and channel != "call":
        raise ActivityError("No answer and left voicemail apply to phone calls.")
    if outcome == "sent" and channel not in {"email", "sms"}:
        raise ActivityError("Manually sent applies to email or text messages.")
    occurred_on = date_value(occurred_on, "contact date")
    if occurred_on > today:
        raise ActivityError(
            "Contact history cannot be dated in the future. Schedule a next action instead."
        )
    return occurred_on, clean_text(notes, "contact notes", 4000)


def days_since(date_str: str | None, today: str) -> int | None:
    """Whole studio calendar days between an ISO YYYY-MM-DD date and today."""
    if not date_str or not today:
        return None
    try:
        then = dt.date.fromisoformat(date_str[:10])
        now = dt.date.fromisoformat(today[:10])
    except ValueError:
        return None
    delta = (now - then).days
    return delta if delta >= 0 else 0


def lane_for(facts: dict, *, held: bool) -> str:
    """Derive the single authoritative Kanban lane from recorded facts (first match wins).

    Precedence:
      1. handed_off — explicit prospect_handoffs row exists
      2. closed     — qualification == 'not_fit' or latest response is 'not_interested'
      3. on_hold    — effective outreach hold across linked records
      4. engaged    — latest response (in or out) is 'conversation' or 'reply_received'
      5. contacted  — any recorded outbound contact attempt
      6. ready      — qualification == 'potential_fit'
      7. research   — everything else ('unreviewed')
    """
    if facts.get("linked_project_id"):
        return "handed_off"
    latest_resp = facts.get("latest_response_outcome") or ""
    if facts.get("qualification") == "not_fit" or latest_resp == "not_interested":
        return "closed"
    if held:
        return "on_hold"
    if latest_resp in {"conversation", "reply_received"}:
        return "engaged"
    if facts.get("last_attempt_on"):
        return "contacted"
    if facts.get("qualification") == "potential_fit":
        return "ready"
    return "research"


def log_can_land(target_lane: str, facts: dict, *, held: bool, today: str) -> bool:
    """Could recording a contact today put this prospect in the target lane?

    Only decides whether a drop opens the log form. Saving never depends on it:
    a true contact is recorded wherever its facts then place the prospect.
    """
    if target_lane == "contacted":
        after = {**facts, "last_attempt_on": today}
    elif target_lane == "engaged":
        after = {**facts, "latest_response_outcome": "conversation"}
    else:
        return False
    return lane_for(after, held=held) == target_lane


def drop_plan(target_lane: str, facts: dict, *, held: bool) -> dict:
    """Decide whether moving a prospect to target_lane is a real qualification write or a refusal.

    Board moves NEVER fabricate contact events, handoffs, outreach holds, or task completions.
    """
    if target_lane not in BOARD_LANE_MAP:
        return {
            "kind": "refuse",
            "reason": "Choose one of the listed board columns.",
            "action": "detail",
        }
    current = lane_for(facts, held=held)
    if target_lane == current:
        return {"kind": "noop", "current": current}

    if current == "handed_off":
        return {
            "kind": "refuse",
            "reason": "This prospect is already linked to a project. Manage stages on the linked project or review the handoff record.",
            "action": "project",
        }

    if target_lane == "handed_off":
        return {
            "kind": "refuse",
            "reason": "Handed off requires the reviewed opportunity handoff form. Moving a card cannot create a client or project.",
            "action": "handoff",
        }

    if target_lane in {"contacted", "engaged"} and facts.get("qualification") == "not_fit":
        return {
            "kind": "refuse",
            "reason": "This prospect is marked Not a fit. Move it to Ready to pitch first, then log what happened.",
            "action": "detail",
        }

    if target_lane == "contacted":
        return {
            "kind": "refuse",
            "reason": "Outreach sent reflects recorded contact events. Log your actual attempt so contact history stays truthful.",
            "action": "contact",
        }

    if target_lane == "engaged":
        return {
            "kind": "refuse",
            "reason": "In conversation appears only after a reported reply or live conversation is logged.",
            "action": "contact",
        }

    if target_lane == "on_hold":
        return {
            "kind": "refuse",
            "reason": "Pausing or stopping outreach requires a reason in Outreach preferences.",
            "action": "outreach",
        }

    if target_lane == "closed":
        return {"kind": "qualify", "qualification": "not_fit", "reopen": False}

    # Remaining targets: "ready" or "research"
    if current == "on_hold":
        return {
            "kind": "refuse",
            "reason": "This prospect has an active outreach hold. Update Outreach preferences before returning it to active work.",
            "action": "outreach",
        }

    if current == "closed":
        if facts.get("latest_response_outcome") == "not_interested":
            return {
                "kind": "refuse",
                "reason": "This prospect is closed because their latest recorded response was Not interested. Log a newer reply or conversation to reopen.",
                "action": "contact",
            }
        new_qual = "potential_fit" if target_lane == "ready" else "unreviewed"
        return {"kind": "qualify", "qualification": new_qual, "reopen": True}

    if current in {"contacted", "engaged"}:
        return {
            "kind": "refuse",
            "reason": "Contact history is already recorded on this prospect. Moving the card cannot erase logged outreach or replies.",
            "action": "detail",
        }

    new_qual = "potential_fit" if target_lane == "ready" else "unreviewed"
    return {"kind": "qualify", "qualification": new_qual, "reopen": False}


def _days(count: int) -> str:
    return "1 day" if count == 1 else f"{count} days"


def _ago(count: int) -> str:
    return "today" if count == 0 else "yesterday" if count == 1 else f"{count} days ago"


def short_date(value: str) -> str:
    day = dt.date.fromisoformat(value)
    return f"{day:%a %b} {day.day}"


def draft_options(prospect: dict, policy: dict, response: str | None) -> dict:
    """Explain new draft availability. Saving and copying still recheck current state."""
    channels = []
    if policy.get("held"):
        reason = policy["label"] + ". Review outreach preferences."
    elif prospect["qualification"] == "not_fit":
        reason = "Marked Not a fit. Review the prospect before drafting."
    elif response == "not_interested":
        reason = "Last response was Not interested. Review contact history."
    else:
        contacts = {"email": prospect["email"].strip(), "sms": prospect["phone"].strip()}
        blocked = policy.get("blocked", ())
        channels = [key for key, recipient in contacts.items() if recipient and key not in blocked]
        if channels:
            reason = ""
        elif all(key in blocked for key in contacts):
            reason = "Email and text are excluded. Review outreach preferences."
        elif "email" in blocked:
            reason = "Email is excluded and no phone number is recorded for texts."
        elif "sms" in blocked:
            reason = "Texts are excluded and no email address is recorded."
        else:
            reason = "Add an email address or phone number to prepare a message."
    preferred = policy.get("preferred_channel")
    default = preferred if preferred in channels else next(iter(channels), "")
    return {"channels": channels, "reason": reason, "default": default}


def needs_next_step(facts: dict, *, held: bool) -> bool:
    # Handed off is an open board lane, but the project owns the next step.
    return (
        not facts.get("task_id")
        and not facts.get("linked_project_id")
        and lane_for(facts, held=held) in OPEN_BOARD_LANES
    )


def quiet_for_review(facts: dict, *, held: bool, today: str) -> bool:
    """Time since a recorded unanswered attempt. Never treat a call as an incoming reply."""
    return (
        needs_next_step(facts, held=held)
        and facts.get("last_contact_direction") == "out"
        and facts.get("last_contact_outcome") in {"attempted", "no_answer", "voicemail", "sent"}
        and (days_since(facts.get("last_contact_on"), today) or 0) >= QUIET_DAYS
    )


def reply_for_review(facts: dict, *, held: bool) -> bool:
    """The newest contact is a reply worth reviewing, regardless of task dates."""
    return (
        not held
        and not facts.get("linked_project_id")
        and facts.get("qualification") != "not_fit"
        and facts.get("last_contact_direction") == "in"
        and facts.get("last_contact_outcome") in REPLY_OUTCOMES
        and facts["last_contact_outcome"] != "not_interested"
    )


def reply_age(day: str | None, today: str) -> str | None:
    age = days_since(day, today)
    return _ago(age) if age is not None else None


def plan_title(card: dict) -> str:
    """Suggest replying only while an incoming response still needs review."""
    if reply_for_review(card, held=card["outreach"]["held"]):
        return "Reply and suggest a time"
    return {
        "research": "Research this business",
        "ready": "Send the first pitch",
        "engaged": "Follow up on the conversation",
    }.get(card["lane"], "Follow up")


def card_attention(facts: dict, *, held: bool, outreach_label: str, today: str) -> dict:
    """The one status line on a board card, plus the rank that orders its lane.

    Lower rank needs Kevin sooner. ``facts`` carries the newest contact by
    (occurred_on, id), so an answer sent the same day as a reply counts as sent.
    """

    def line(key, tone, icon, text, rank):
        return {"key": key, "tone": tone, "icon": icon, "text": text, "rank": rank}

    if facts.get("linked_project_id"):
        status = (facts.get("linked_project_status") or "").replace("_", " ").strip()
        text = f"Opportunity linked · {status.title()}" if status else "Opportunity linked"
        return line("handed_off", "ready", "i-check", text, 6)
    if facts.get("qualification") == "not_fit":
        return line("closed", "calm", "i-circle", "Marked not a fit", 6)
    if facts.get("latest_response_outcome") == "not_interested":
        return line("closed", "calm", "i-circle", "Not interested", 6)
    if held:
        return line("held", "warn", "i-x", outreach_label, 6)

    since = days_since(facts.get("last_contact_on"), today)
    inbound = since is not None and reply_for_review(facts, held=held)
    due_date = facts.get("due_date") or ""
    if facts.get("task_id") and due_date:
        title = facts.get("task_title") or "Follow up"
        lead = f"They answered {_ago(since)} · " if inbound else ""
        if due_date < today:
            late = _days(days_since(due_date, today) or 0)
            return line("overdue", "urgent", "i-warning", f"{lead}{title} · {late} overdue", 0)
        if due_date == today:
            return line("due_today", "signal", "i-calendar", f"{lead}{title} · due today", 1)
        text = f"{lead}{title} · {short_date(due_date)}"
        if inbound:
            return line("answered", "signal", "i-mail", text, 2)
        return line("scheduled", "calm", "i-calendar", text, 5)
    if since is None:
        return line("not_contacted", "warn", "i-plus", "Not contacted yet · no next step", 3)
    if inbound:
        return line("answered", "signal", "i-mail", f"They answered {_ago(since)} · your move", 2)
    if facts.get("last_contact_direction") == "in" or facts.get("last_contact_outcome") == "other":
        return line(
            "recorded", "calm", "i-clock", f"Contact recorded {_ago(since)} · review history", 3
        )
    if facts.get("last_contact_outcome") == "conversation":
        return line("talked", "warn", "i-plus", f"You talked {_ago(since)} · no next step", 3)
    if quiet_for_review(facts, held=held, today=today):
        text = f"Quiet for {_days(since)} · follow up or close"
        return line("quiet", "warn", "i-clock", text, 3)
    return line("waiting", "calm", "i-clock", f"Waiting · you tried {_ago(since)}", 4)
