-- No historical backfill. The 'other' log category also covers inquiry replies.
CREATE TABLE gallery_mail_attempts (
    id INTEGER PRIMARY KEY,
    submission_id TEXT NOT NULL UNIQUE,
    gallery_id INTEGER REFERENCES galleries(id) ON DELETE SET NULL,
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK(kind IN ('delivery','proofing','final')),
    outcome TEXT NOT NULL DEFAULT 'unknown' CHECK(outcome IN ('unknown','accepted','rejected')),
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    email_log_id INTEGER UNIQUE REFERENCES emails_log(id) ON DELETE SET NULL
);
CREATE INDEX idx_gallery_mail_history ON gallery_mail_attempts(gallery_id,project_id,id DESC);
