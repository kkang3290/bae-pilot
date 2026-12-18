-- Operational partial indexes for bounded queue checks, rate limiting, and outbound anchors.
CREATE INDEX jobs_active ON jobs(job_id) WHERE status IN ('pending', 'running');
CREATE INDEX outbox_scope_sent ON outbox(scope, sent_at DESC) WHERE status = 'sent';
CREATE INDEX events_scope_outbound ON events(scope, record_id DESC)
    WHERE direction = 'outbound' AND status <> 'echo';
UPDATE schema_version SET version = 6 WHERE version = 5;
