-- One row per channel. Only a successful claim advances the next permitted start.
CREATE TABLE channel_throttles (
    channel TEXT PRIMARY KEY,
    next_start TIMESTAMPTZ NOT NULL
);
CREATE INDEX jobs_due_kind ON jobs(kind,due_at,job_id) WHERE status='pending';
CREATE INDEX outbox_unresolved ON outbox(scope) WHERE status IN ('sending','unknown');
UPDATE schema_version SET version=5 WHERE version=4;
