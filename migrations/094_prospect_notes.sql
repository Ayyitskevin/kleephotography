-- Private observations, separate from editable research and contact events.
-- Corrections append to the same prospect's history. No research backfill.
CREATE TABLE prospect_notes (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE RESTRICT,
    body TEXT NOT NULL CHECK(length(trim(body)) BETWEEN 1 AND 4000),
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    operation_key TEXT NOT NULL UNIQUE CHECK(length(operation_key) BETWEEN 16 AND 100),
    request_digest TEXT NOT NULL,
    correction_of_id INTEGER CHECK(correction_of_id IS NULL OR correction_of_id < id),
    UNIQUE (id, prospect_id),
    FOREIGN KEY (correction_of_id, prospect_id)
        REFERENCES prospect_notes(id, prospect_id) ON DELETE RESTRICT
);

CREATE INDEX idx_prospect_notes_history ON prospect_notes(prospect_id, recorded_at DESC, id DESC);
