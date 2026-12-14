-- Earlier versions did not distinguish real changes from corrections. Keep their
-- audit history intact, but only expose the latest non-retracted version.
ALTER TABLE relationship_memories
    DROP CONSTRAINT relationship_memories_category_check,
    ADD CONSTRAINT relationship_category CHECK (category IN ('experience','preference','agreement','feeling')),
    ADD CONSTRAINT feeling_speaker CHECK (category <> 'feeling' OR (subject=reported_by AND content=quote)),
    ADD COLUMN happened_on DATE,
    ADD COLUMN on_timeline BOOLEAN NOT NULL DEFAULT FALSE;
UPDATE relationship_memories SET on_timeline=TRUE WHERE is_current AND status<>'retracted';
ALTER TABLE relationship_memories ADD CONSTRAINT timeline_visibility
    CHECK (NOT on_timeline OR status<>'retracted');
CREATE INDEX timeline_topic ON relationship_memories(scope,topic,category,subject,memory_id DESC)
    WHERE on_timeline;
CREATE INDEX timeline_search ON relationship_memories USING gin(terms)
    WHERE on_timeline AND NOT is_current;

-- timeline_day is only an ordering key. A missing event date stays unknown.
CREATE VIEW relationship_timeline AS
SELECT r.*, COALESCE(happened_on, (source_time AT TIME ZONE 'Asia/Shanghai')::date) AS timeline_day
FROM (
    SELECT m.*, COALESCE((e.payload->>'occurred_at')::timestamptz, e.received_at) AS source_time
    FROM relationship_memories m
    JOIN events e ON e.record_id=m.source_event_id AND e.scope=m.scope
    WHERE m.on_timeline
) r;
UPDATE schema_version SET version=3 WHERE version=2;
