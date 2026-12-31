"""Studio inquiry conversions and their explicit, non-destructive undo."""

import json
from typing import NamedTuple

from .. import audit, db, jobs, security
from . import rules


class Conversion(NamedTuple):
    client_id: int
    project_id: int | None
    proposal_id: int | None


def _inquiry(con, inquiry_id):
    row = con.execute("SELECT * FROM inquiries WHERE id=?", (inquiry_id,)).fetchone()
    if row is None:
        raise rules.ActivityError("Not found", 404)
    return row


class ClientReview(NamedTuple):
    inquiry: dict
    matches: list[dict]
    review_key: str


def _client_matches(con, inq):
    """Shared email accounts and recycled numbers are suggestions only."""
    email = rules.text_key(inq["email"])
    phone = rules.phone_key(inq["phone"])
    if not email and not phone:
        return []
    matches = []
    for row in con.execute("SELECT id,name,company,email,phone FROM clients ORDER BY id"):
        reasons = []
        if email and rules.text_key(row["email"]) == email:
            reasons.append("same email")
        if phone and rules.phone_key(row["phone"]) == phone:
            reasons.append("same phone")
        if reasons:
            matches.append({**dict(row), "reason": ", ".join(reasons)})
    return matches


def _recorded_conversion(con, inq, quote, choice, review_key):
    # The inquiry stores no proposal ID. Only the latest conversion receipt can
    # identify it; an older conversion (before undo) or a later quote cannot.
    row = con.execute(
        """SELECT action, diff_json FROM audit_log
           WHERE entity_type='inquiry' AND entity_id=? AND action IN ('convert','unconvert')
           ORDER BY id DESC LIMIT 1""",
        (inq["id"],),
    ).fetchone()
    conflict = rules.ActivityError(
        "Already converted. Review the linked record or undo the conversion first.", 409
    )
    if not row or row["action"] != "convert":
        raise conflict
    try:
        receipt = json.loads(row["diff_json"])
        result = Conversion(receipt["client_id"], receipt["project_id"], receipt["proposal_id"])
    except (TypeError, ValueError, KeyError):
        raise conflict from None
    cid, pid = inq["converted_client_id"], inq["converted_project_id"]
    if (
        not cid
        or result.client_id != cid
        or result.project_id != pid
        or quote != (result.proposal_id is not None)
        or receipt.get("choice", "") != choice
        or receipt.get("review_key", "") != review_key
    ):
        raise conflict
    if quote:
        if not isinstance(result.proposal_id, int):
            raise conflict
        proposal = con.execute(
            "SELECT slug FROM proposals WHERE id=? AND project_id=?", (result.proposal_id, pid)
        ).fetchone()
        # SQLite can recycle a deleted row's ID. Fingerprint the immutable slug
        # without putting a client access link into the audit log.
        digest = receipt.get("slug_digest")
        if not proposal or rules.command_digest({"slug": proposal["slug"]}) != digest:
            raise conflict
    return result


def convert_inquiry(
    inquiry_id: int, *, quote: bool, choice: str = "", review_key: str = ""
) -> Conversion | ClientReview:
    """Claim an active lead once. db.tx takes the writer lock before this read."""
    with db.tx() as con:
        inq = _inquiry(con, inquiry_id)
        if inq["dismissed_at"] is not None:
            raise rules.ActivityError("Restore this inquiry before converting it.", 409)
        if inq["converted_at"] is not None:
            return _recorded_conversion(con, inq, quote, choice, review_key)

        matches = _client_matches(con, inq)
        if matches or choice or review_key:
            # Compare the displayed records again under the writer lock. Only a
            # current candidate or an explicit new client is a valid decision.
            snapshot = {
                k: inq[k] for k in ("id", "name", "business", "email", "phone", "created_at")
            }
            current = rules.command_digest(
                {"inquiry": snapshot, "quote": quote, "matches": matches}
            )
            if not choice and not review_key:
                return ClientReview(snapshot, matches, current)
            if (
                not matches
                or review_key != current
                or choice not in {"new", *(str(row["id"]) for row in matches)}
            ):
                raise rules.ActivityError(
                    "Client details changed. Return to the inquiry and review again.", 409
                )

        if choice and choice != "new":
            cid = int(choice)
        else:
            cid = con.execute(
                "INSERT INTO clients (name, company, email, phone, notes) VALUES (?,?,?,?,?)",
                (
                    inq["name"],
                    inq["business"],
                    (inq["email"] or "").strip() or None,
                    (inq["phone"] or "").strip() or None,
                    f"From inquiry {inq['created_at'][:10]}:\n{inq['message']}",
                ),
            ).lastrowid

        pid = proposal_id = None
        slug_digest = None
        if quote or (inq["kind"] == "booking" and inq["shoot_date"]):
            title = inq["service"] or "Shoot"
            if inq["shoot_date"]:
                title += f" — {inq['shoot_date']}"
            pid = con.execute(
                "INSERT INTO projects (client_id, title, shoot_date) VALUES (?,?,?)",
                (cid, title, inq["shoot_date"]),
            ).lastrowid
            if quote:
                intro = (
                    f"Quote prepared from inquiry received {inq['created_at'][:10]}.\n\n"
                    f"{inq['message']}"
                )
                slug = security.new_slug()
                proposal_id = con.execute(
                    "INSERT INTO proposals (project_id, slug, title, intro) VALUES (?,?,?,?)",
                    (pid, slug, f"Quote — {title}", intro),
                ).lastrowid
                slug_digest = rules.command_digest({"slug": slug})

        result = Conversion(cid, pid, proposal_id)
        con.execute(
            """UPDATE inquiries SET converted_at=datetime('now'),
               converted_client_id=?, converted_project_id=? WHERE id=?""",
            (cid, pid, inquiry_id),
        )
        audit.log(
            con,
            "inquiry",
            inquiry_id,
            "convert",
            diff=result._asdict()
            | {"slug_digest": slug_digest, "choice": choice, "review_key": review_key},
        )
        job_id = jobs.stage(con, "notion_sync_inquiry", {"inquiry_id": inquiry_id})
    jobs.dispatch([job_id])
    return result


def unconvert_inquiry(inquiry_id: int) -> None:
    """Reopen the inquiry without touching any potentially edited records."""
    with db.tx() as con:
        inq = _inquiry(con, inquiry_id)
        if inq["converted_at"] is None:
            return
        con.execute(
            """UPDATE inquiries SET converted_at=NULL,
               converted_client_id=NULL, converted_project_id=NULL WHERE id=?""",
            (inquiry_id,),
        )
        audit.log(con, "inquiry", inquiry_id, "unconvert")
        job_id = jobs.stage(con, "notion_sync_inquiry", {"inquiry_id": inquiry_id})
    jobs.dispatch([job_id])
