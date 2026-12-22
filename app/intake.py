"""One way in for a public inquiry: the lead and the work it triggers, or neither.

The routes used to insert the lead, commit, and only then enqueue. A failure in
between answered the visitor with a 500 over a lead that was already saved, and
every retry of the form saved it again. ``record`` runs on the caller's
transaction, the same shape as ``jobs.stage``:

    with db.tx() as con:
        inquiry_id, job_ids = intake.record(con, {...}, notion=True)
    jobs.dispatch(job_ids)
"""

from . import db, jobs, mailer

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
