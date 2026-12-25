-- Retry receipt for one accepted public contact submission.
-- The key and digest identify the request. The form body is not stored.
-- Writing this table is a later change; this file only adds it.
CREATE TABLE intake_receipts (
    operation_key TEXT PRIMARY KEY CHECK (
        length(operation_key) BETWEEN 16 AND 100
        AND operation_key NOT GLOB '*[^A-Za-z0-9_-]*'
    ),
    request_digest TEXT NOT NULL CHECK (
        length(request_digest) = 64
        AND request_digest NOT GLOB '*[^0-9a-f]*'
    ),
    inquiry_id INTEGER NOT NULL REFERENCES inquiries(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
