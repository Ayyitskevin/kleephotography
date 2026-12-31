-- One-use project scheduling links. 089 is reserved by the intake receipts PR.
-- Only a digest of the private link is stored. A hold claims the link, but
-- does not attach a booking to a project until confirmation.
CREATE TABLE project_booking_invites (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    event_type_id INTEGER NOT NULL REFERENCES event_types(id) ON DELETE CASCADE,
    link_digest TEXT NOT NULL UNIQUE,
    email_digest TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+14 days')),
    revoked_at TEXT,
    claimed_at TEXT,
    booking_id INTEGER UNIQUE REFERENCES bookings(id) ON DELETE SET NULL
);
CREATE INDEX idx_booking_invite_project ON project_booking_invites(project_id);
