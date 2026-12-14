-- Opaque transport state must never be part of an event, model input or API response.
-- Conversation scopes outlive credentials. Never hand them to another bot.
CREATE TABLE connector_accounts (
    channel TEXT NOT NULL, account_id TEXT NOT NULL,
    self_id TEXT NOT NULL, installation TEXT NOT NULL,
    PRIMARY KEY (channel,account_id)
);
CREATE TABLE connector_replies (
    scope TEXT PRIMARY KEY REFERENCES conversations(scope) ON DELETE CASCADE,
    record_id BIGINT NOT NULL REFERENCES events(record_id) ON DELETE CASCADE,
    context BYTEA NOT NULL
);
CREATE TABLE connector_cursors (
    channel TEXT NOT NULL, account_id TEXT NOT NULL, self_id TEXT NOT NULL,
    position TEXT NOT NULL,
    PRIMARY KEY (channel,account_id,self_id)
);
UPDATE schema_version SET version=4 WHERE version=3;
