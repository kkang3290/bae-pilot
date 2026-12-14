-- Keep v1 snapshots intact. Upgrading must not trigger a model backfill of old chats.
ALTER TABLE conversations ADD COLUMN relationship_start BIGINT NOT NULL DEFAULT 0;
UPDATE conversations c SET relationship_start=COALESCE(
    (SELECT max(record_id) FROM events WHERE scope=c.scope), 0
);

CREATE TABLE relationship_memories (
    memory_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope TEXT NOT NULL REFERENCES conversations(scope),
    category TEXT NOT NULL CHECK (category IN ('experience','preference','agreement')),
    subject TEXT NOT NULL CHECK (subject IN ('peer','self','shared')),
    topic TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','cancelled','completed','retracted')),
    reported_by TEXT NOT NULL CHECK (reported_by IN ('peer','self')),
    recorded_by TEXT NOT NULL CHECK (recorded_by IN ('model','operator')),
    source_event_id BIGINT NOT NULL REFERENCES events(record_id),
    quote TEXT NOT NULL,
    source_version BIGINT NOT NULL CHECK (source_version >= source_event_id),
    previous_id BIGINT REFERENCES relationship_memories(memory_id),
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    terms TEXT[] NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX relationship_current ON relationship_memories(scope,category,subject,topic)
    WHERE is_current;
CREATE INDEX relationship_history ON relationship_memories(scope,memory_id DESC);
CREATE INDEX relationship_recent ON relationship_memories(scope,category,memory_id DESC)
    WHERE is_current AND status='active';
CREATE INDEX relationship_search ON relationship_memories USING gin(terms)
    WHERE is_current AND status<>'retracted';
UPDATE schema_version SET version=2 WHERE version=1;
