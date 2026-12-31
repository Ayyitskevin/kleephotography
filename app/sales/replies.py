"""Read-only reply state shared by the dashboard and Inbox.

Bind the studio day once. Order by timestamp AND id because SQLite timestamps
have second precision. Only outbound SMS/email ends a wait. A call log by
itself needs review, even when its direction is outbound.
"""

THREADS = """
WITH activity AS (
    SELECT i.*, m.channel AS last_channel, m.direction AS last_direction,
           m.created_at AS last_at, m.body AS last_body,
           'inq_reply:' || i.id || COALESCE(':' || m.id, '') AS reply_key,
           sent.id AS sent_id, sent.created_at AS sent_at
    FROM inquiries i
    LEFT JOIN messages m ON m.id = (
        SELECT id FROM messages WHERE inquiry_id=i.id
        ORDER BY created_at DESC, id DESC LIMIT 1
    )
    LEFT JOIN messages sent ON sent.id = (
        SELECT id FROM messages WHERE inquiry_id=i.id
          AND direction='out' AND channel IN ('sms','email')
        ORDER BY created_at DESC, id DESC LIMIT 1
    )
), pending AS (
    SELECT a.*,
        CASE WHEN last_channel='call' OR (last_at IS NULL AND kind='call') THEN 'call'
             WHEN last_direction='out' THEN 'answered'
             WHEN COALESCE(TRIM(email),'')='' AND COALESCE(TRIM(phone),'')='' THEN 'missing'
             WHEN last_direction='in' AND (sent_id IS NOT NULL OR converted_at IS NOT NULL)
                 THEN 'followup'
             ELSE 'first' END AS reply_state,
        (SELECT x.created_at FROM messages x
         WHERE x.inquiry_id=a.id AND x.direction='in'
           AND (a.sent_id IS NULL OR (x.created_at,x.id) > (a.sent_at,a.sent_id))
           AND (a.converted_at IS NULL OR x.created_at >= a.converted_at)
         ORDER BY x.created_at, x.id LIMIT 1) AS first_unanswered
    FROM activity a
), threads AS (
    SELECT p.*,
        CASE WHEN sent_id IS NULL AND converted_at IS NULL AND kind NOT IN ('sms','call')
             THEN created_at ELSE COALESCE(first_unanswered,last_at,created_at)
        END AS waiting_since,
        dismissed_at IS NULL AND reply_state != 'answered'
        AND (converted_at IS NULL OR first_unanswered IS NOT NULL)
        AND NOT EXISTS (
            SELECT 1 FROM dismissed_nudges WHERE nudge_key=reply_key
              AND date(dismissed_at,'localtime')=?
        ) AS needs_review
    FROM pending p
)
"""

REVIEW = ("needs_review", "ORDER BY waiting_since, id")


def reply_evidence(inq, *, draft: bool = False) -> str:
    """Describe evidence recorded in Mise, including incomplete channels."""
    state = inq["reply_state"]
    if state == "answered":
        return "Reply recorded"
    if state == "call":
        return "Review call. A call log alone does not confirm a reply."
    if state == "missing":
        return "Review contact details. No email or phone on file."
    if state == "followup" and inq["first_unanswered"]:
        return "Client replied. Review the new message."
    if inq["sent_id"]:
        return "Reply recorded"
    if draft:
        return "Converted to a draft. No reply recorded."
    if inq["converted_at"]:
        return "Converted. No reply recorded."
    status = inq["owner_email_status"]
    if inq["owner_email_delivered_at"] or status == "delivered":
        return "Owner notified. No reply recorded."
    if status == "failed":
        return "Owner notification failed. No reply recorded."
    if status == "in_flight":
        return "Owner notification is sending. No reply recorded."
    return "No reply recorded."
