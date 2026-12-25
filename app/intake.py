"""One way in for a public inquiry: the lead and the work it triggers, or neither.

The routes used to insert the lead, commit, and only then enqueue. A failure in
between answered the visitor with a 500 over a lead that was already saved, and
every retry of the form saved it again. ``record`` runs on the caller's
transaction, the same shape as ``jobs.stage``:

    with db.tx() as con:
        inquiry_id, job_ids = intake.record(con, {...}, notion=True)
    jobs.dispatch(job_ids)
"""

import hashlib
import json
import re
import uuid

from . import db, jobs, mailer

KEY = re.compile(r"[A-Za-z0-9_-]{16,100}")

COLUMNS = frozenset(
    {
        "name",
        "email",
        "business",
        "message",
        "kind",
        "service",
        "shoot_date",
        "phone",
        "referral_source",
    }
)


def record(
    con, values: dict, *, notion: bool = False, acknowledge: bool = False
) -> tuple[int, list[int]]:
    """Insert one inquiry and stage its jobs on the caller's transaction.

    Returns (inquiry_id, job_ids). Dispatch the ids after commit; if the process
    dies first, the queue picks the rows up on its next sweep.
    """
    columns = [db.ident(name, COLUMNS) for name in values]
    inquiry_id = con.execute(
        f"INSERT INTO inquiries ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        tuple(values.values()),
    ).lastrowid
    kinds = ["inquiry_owner_email"]
    if acknowledge and mailer.configured():
        kinds.append("inquiry_acknowledgement")
    if notion:
        kinds.append("notion_sync_inquiry")
    return inquiry_id, [jobs.stage(con, kind, {"inquiry_id": inquiry_id}) for kind in kinds]


class ReplayConflict(Exception):
    """The same submission key arrived with a different stored request."""


def new_key() -> str:
    return uuid.uuid4().hex


def valid_key(value: str) -> bool:
    return bool(KEY.fullmatch(value))


def request_digest(values: dict) -> str:
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def accept(
    con,
    values: dict,
    *,
    key: str | None,
    notion: bool = False,
    acknowledge: bool = False,
) -> tuple[int, list[int]]:
    """Record one inquiry, or return the inquiry already stored for this key.

    A missing key keeps the older client path and writes no receipt. An exact
    replay returns the stored inquiry and no new jobs. A changed request raises
    ReplayConflict and writes nothing.
    """
    digest = request_digest(values)
    if key:
        row = con.execute(
            "SELECT inquiry_id, request_digest FROM intake_receipts WHERE operation_key=?",
            (key,),
        ).fetchone()
        if row:
            if row["request_digest"] != digest:
                raise ReplayConflict
            return row["inquiry_id"], []
    inquiry_id, job_ids = record(con, values, notion=notion, acknowledge=acknowledge)
    if key:
        con.execute(
            "INSERT INTO intake_receipts (operation_key, request_digest, inquiry_id) VALUES (?,?,?)",
            (key, digest, inquiry_id),
        )
    return inquiry_id, job_ids
