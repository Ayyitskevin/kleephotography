-- 092 belongs to gallery mail history. Only deliberate form submissions
-- create a row. Retain the receipt if the job is later removed.
CREATE TABLE project_submissions (
    submission_id TEXT PRIMARY KEY NOT NULL,
    input_digest TEXT NOT NULL,
    project_id INTEGER UNIQUE REFERENCES projects(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
