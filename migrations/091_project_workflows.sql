-- Optional, internal Studio work only. No existing project is enrolled.
CREATE TABLE project_workflows (
    project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    specialty TEXT NOT NULL CHECK(specialty IN ('re','pl','fb')),
    prep_days INTEGER NOT NULL CHECK(prep_days BETWEEN 0 AND 30),
    edit_days INTEGER NOT NULL CHECK(edit_days BETWEEN 0 AND 90),
    followup_days INTEGER NOT NULL CHECK(followup_days BETWEEN edit_days AND 120),
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_run_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);

-- An ordinary task deletion leaves an empty slot. Only a withdrawal by
-- the workflow itself may repopulate that slot, e.g. after a pause.
CREATE TABLE project_workflow_steps (
    project_id INTEGER NOT NULL REFERENCES project_workflows(project_id) ON DELETE CASCADE,
    visit_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    step TEXT NOT NULL CHECK(step IN ('prep','edit','followup')),
    task_id INTEGER UNIQUE REFERENCES tasks(id) ON DELETE SET NULL,
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK(withdrawn IN (0,1)),
    PRIMARY KEY(project_id, visit_id, step)
);
CREATE INDEX idx_project_workflow_visits ON bookings(project_id, status, end_utc);
