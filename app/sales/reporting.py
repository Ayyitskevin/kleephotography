"""Read-only outbound activity. Each ledger uses its own date and row identity."""

import datetime as dt
import json
from contextlib import closing
from zoneinfo import ZoneInfo

from .. import config, db
from .rules import CHANNELS, OUTCOMES, REPLY_OUTCOMES

_PAGE = 25
_REPLIES = tuple(sorted(REPLY_OUTCOMES))
# Use the same classification for the totals, channel split and detail pages.
_PLACEHOLDERS = ",".join("?" for _ in _REPLIES)
_CONTACTS = f"""
    WITH contacts AS (
        SELECT id, prospect_id, channel, outcome, occurred_on,
               CASE WHEN direction='out' THEN 'outgoing' ELSE 'replies' END AS metric
        FROM prospect_contact_events
        WHERE occurred_on >= ? AND occurred_on < ?
          AND (direction='out' OR (direction='in' AND outcome IN ({_PLACEHOLDERS})))
    )"""
_HANDOFFS = """
    WITH handoffs AS (
        SELECT prospect_id, project_id, created_at, prospect_snapshot
        FROM prospect_handoffs WHERE created_at >= ? AND created_at < ?
    )"""


def _utc_midnight(day: str) -> str:
    """Resolve each local boundary independently, including across DST changes."""
    local = dt.datetime.combine(dt.date.fromisoformat(day), dt.time.min, ZoneInfo(config.TIMEZONE))
    return local.astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M:%S")


def _handoff_rows(con, bounds, offset):
    rows = con.execute(
        _HANDOFFS
        + """SELECT h.*, p.business, j.title
             FROM handoffs h JOIN prospects p ON p.id=h.prospect_id
             JOIN projects j ON j.id=h.project_id
             ORDER BY h.created_at DESC, h.prospect_id DESC LIMIT ? OFFSET ?""",
        (*bounds, _PAGE, offset),
    )
    for row in rows:
        item = dict(row)
        # Only the source recorded at handoff. Never guess from later edits.
        snapshot = json.loads(item.pop("prospect_snapshot"))
        item["source"] = snapshot.get("source") or "Unknown"
        yield item


def outbound_report(start: str, end: str, metric: str, channel: str, offset: int) -> dict:
    """Reconcile the selected detail page to its totals in one SQLite snapshot."""
    dates = (start, end, *_REPLIES)
    instants = (_utc_midnight(start), _utc_midnight(end))
    if metric not in {"outgoing", "replies", "handoffs"}:
        metric = ""
    if metric not in {"outgoing", "replies"} or channel not in CHANNELS:
        channel = ""

    with closing(db.connect()) as con:
        con.execute("BEGIN")
        totals = dict(
            con.execute(
                _CONTACTS
                + """SELECT COUNT(*) FILTER (WHERE metric='outgoing') AS outgoing,
                        COUNT(DISTINCT prospect_id) FILTER (WHERE metric='outgoing') AS prospects,
                        COUNT(*) FILTER (WHERE metric='replies') AS replies,
                        COUNT(*) FILTER (WHERE metric='replies' AND outcome='not_interested') AS declined
                 FROM contacts""",
                dates,
            ).fetchone()
        )
        totals.update(
            con.execute(
                _HANDOFFS
                + " SELECT COUNT(*) AS handoffs, COUNT(DISTINCT project_id) AS projects FROM handoffs",
                instants,
            ).fetchone()
        )
        by_channel = {
            row["channel"]: dict(row)
            for row in con.execute(
                _CONTACTS
                + """SELECT channel, COUNT(*) FILTER (WHERE metric='outgoing') AS outgoing,
                            COUNT(*) FILTER (WHERE metric='replies') AS replies
                     FROM contacts GROUP BY channel ORDER BY COUNT(*) DESC, channel""",
                dates,
            )
        }

        selected = by_channel.get(channel, {}) if channel else totals
        count = selected.get(metric, 0)
        offset = max(0, min(offset // _PAGE, (count - 1) // _PAGE)) * _PAGE
        rows = []
        if metric == "handoffs":
            rows = list(_handoff_rows(con, instants, offset))
        elif metric:
            rows = con.execute(
                _CONTACTS
                + """SELECT c.*, p.business FROM contacts c JOIN prospects p ON p.id=c.prospect_id
                     WHERE c.metric=? AND (?='' OR c.channel=?)
                     ORDER BY c.occurred_on DESC, c.id DESC LIMIT ? OFFSET ?""",
                (*dates, metric, channel, channel, _PAGE, offset),
            ).fetchall()

    return {
        **totals,
        "channels": CHANNELS,
        "outcomes": OUTCOMES,
        "by_channel": by_channel,
        "metric": metric,
        "channel": channel,
        "rows": rows,
        "count": count,
        "offset": offset,
        "page_size": _PAGE,
    }
