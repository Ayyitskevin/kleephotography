"""Read-only sales projections shared across board, peek, and queue views.

Every projection reads from one SQLite snapshot and performs zero writes.
"""

from contextlib import closing, nullcontext

from .. import db, outreach, specialties
from . import rules

MAX_CARDS_PER_LANE = 100

_PROSPECT_BOARD_SQL = """
SELECT p.*,
       t.id AS task_id,
       t.title AS task_title,
       t.due_date AS due_date,
       t.version AS task_version,
       h.project_id AS linked_project_id,
       h.client_id AS linked_client_id,
       pr.title AS linked_project_title,
       pr.status AS linked_project_status,
       (SELECT MAX(c.occurred_on)
          FROM prospect_contact_events c
         WHERE c.prospect_id = p.id AND c.direction = 'out') AS last_attempt_on,
       (SELECT c.occurred_on
          FROM prospect_contact_events c
         WHERE c.prospect_id = p.id
           AND c.outcome IN ('conversation', 'reply_received', 'not_interested')
         ORDER BY c.occurred_on DESC, c.id DESC
         LIMIT 1) AS last_reply_on,
       (SELECT c.outcome
          FROM prospect_contact_events c
         WHERE c.prospect_id = p.id
           AND c.outcome IN ('conversation', 'reply_received', 'not_interested')
         ORDER BY c.occurred_on DESC, c.id DESC
         LIMIT 1) AS latest_response_outcome,
       lc.occurred_on AS last_contact_on,
       lc.direction AS last_contact_direction,
       lc.outcome AS last_contact_outcome,
       (SELECT COUNT(*)
          FROM prospect_message_drafts d
         WHERE d.prospect_id = p.id) AS draft_count
  FROM prospects p
  LEFT JOIN tasks t
    ON t.prospect_id = p.id AND t.done = 0 AND t.canceled_at IS NULL
  LEFT JOIN prospect_contact_events lc
    ON lc.id = (SELECT c.id
                  FROM prospect_contact_events c
                 WHERE c.prospect_id = p.id
                 ORDER BY c.occurred_on DESC, c.id DESC
                 LIMIT 1)
  LEFT JOIN prospect_handoffs h
    ON h.prospect_id = p.id
  LEFT JOIN projects pr
    ON pr.id = h.project_id
"""


def _enrich_card(row: dict, policy: dict, today: str) -> dict:
    held = bool(policy["held"])
    lane = rules.lane_for(row, held=held)
    lane_meta = rules.BOARD_LANE_MAP[lane]
    attention = rules.card_attention(row, held=held, outreach_label=policy["label"], today=today)
    due_date = row.get("due_date") or ""
    due_state = (
        "overdue"
        if row.get("task_id") and due_date and due_date < today
        else "today"
        if row.get("task_id") and due_date == today
        else "upcoming"
        if row.get("task_id") and due_date
        else "linked"
        if row.get("linked_project_id")
        else "closed"
        if lane == "closed"
        else "held"
        if lane == "on_hold"
        else "unplanned"
    )
    return {
        **row,
        "outreach": policy,
        "lane": lane,
        "lane_label": lane_meta["label"],
        "attention": attention,
        "due_state": due_state,
        "specialty_name": specialties.SPECIALTIES[row["specialty"]]["name"]
        if row.get("specialty") in specialties.SPECIALTIES
        else "Not decided",
    }


def _card_sort_key(card: dict) -> tuple:
    # The status line's own rank, then the oldest date first: the most overdue
    # follow-up, or the prospect left alone the longest.
    rank = card["attention"]["rank"]
    date = card.get("due_date") or card.get("last_contact_on") or "9999-99-99"
    return (rank, date, card["id"])


def board_projection(
    *,
    today: str,
    q: str = "",
    specialty: str = "",
    show_held: bool = False,
    connection=None,
) -> dict:
    """Build the full server-computed Outbound Sales Kanban view model in one read snapshot."""
    clean_q = (q or "").strip()[:200]
    clean_spec = specialty if specialty in specialties.SPECIALTIES else ""
    sql = _PROSPECT_BOARD_SQL + (
        " WHERE instr(lower(p.business || ' ' || p.contact_name || ' ' || p.email || ' ' "
        "|| p.phone), lower(?)) > 0 ORDER BY p.id ASC"
    )

    with closing(db.connect()) if connection is None else nullcontext(connection) as con:
        if connection is None:
            con.execute("BEGIN")
        policies = outreach.index(con, today)["prospects"]
        cards = [
            _enrich_card(dict(r), policies[r["id"]], today) for r in con.execute(sql, (clean_q,))
        ]

    def is_due(card):
        return not card["outreach"]["held"] and card["due_state"] in {"overdue", "today"}

    # Guided review searches by text only, so its count must ignore the specialty.
    review_due_count = sum(1 for c in cards if is_due(c))
    if clean_spec:
        cards = [c for c in cards if c["specialty"] == clean_spec]

    by_lane: dict[str, list[dict]] = {key: [] for key in rules.BOARD_LANE_KEYS}
    for card in cards:
        by_lane[card["lane"]].append(card)
    for key in by_lane:
        by_lane[key].sort(key=_card_sort_key)

    lane_counts = {key: len(items) for key, items in by_lane.items()}
    visible_keys = [
        lane["key"] for lane in rules.BOARD_LANES if lane["key"] != "on_hold" or show_held
    ]
    share_max = max((lane_counts[k] for k in rules.OPEN_BOARD_LANES), default=0)

    columns = []
    for key in visible_keys:
        meta = rules.BOARD_LANE_MAP[key]
        items = by_lane[key]
        shown = items[:MAX_CARDS_PER_LANE]
        count = len(items)
        share_pct = int(round(100 * count / share_max)) if meta["open"] and share_max else 0
        columns.append(
            {
                **meta,
                "count": count,
                "cards": shown,
                "truncated": max(0, count - len(shown)),
                "share_pct": share_pct,
            }
        )

    due_count = sum(1 for c in cards if is_due(c))
    unplanned_count = sum(
        1 for c in cards if c["lane"] in rules.OPEN_BOARD_LANES and c["due_state"] == "unplanned"
    )
    active_count = sum(lane_counts[k] for k in rules.OPEN_BOARD_LANES)
    held_count = lane_counts["on_hold"]

    return {
        "today": today,
        "q": clean_q,
        "specialty": clean_spec,
        "show_held": show_held,
        "columns": columns,
        "lane_counts": lane_counts,
        "total_matching": len(cards),
        "active_count": active_count,
        "due_count": due_count,
        "review_due_count": review_due_count,
        "unplanned_count": unplanned_count,
        "held_count": held_count,
        "closed_count": lane_counts["closed"],
        "share_max": share_max,
    }


def prospect_card_detail(prospect_id: int, *, today: str, connection=None) -> dict | None:
    """Single-prospect read snapshot for the Kanban Quick-Actions peek drawer."""
    sql = _PROSPECT_BOARD_SQL + " WHERE p.id = ?"
    with closing(db.connect()) if connection is None else nullcontext(connection) as con:
        if connection is None:
            con.execute("BEGIN")
        row = con.execute(sql, (prospect_id,)).fetchone()
        if row is None:
            return None
        policy = outreach.index(con, today)["prospects"][prospect_id]
        card = _enrich_card(dict(row), policy, today)
        card["can_draft"] = (
            not policy["held"]
            and card["qualification"] != "not_fit"
            and (card.get("latest_response_outcome") or "") != "not_interested"
        )
        return card
