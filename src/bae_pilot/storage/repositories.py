"""Short PostgreSQL transactions; never await a model or channel in a transaction."""

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from bae_pilot import response_patterns, style_history, writing_style
from bae_pilot.domain import Acceptance, AppError, ConversationKey, IncomingEvent
from bae_pilot.models.context import messages_lower_bound
from bae_pilot.storage import relationships

logger = logging.getLogger(__name__)

MIGRATIONS = ("schema.sql", "002_relationship_memory.sql", "003_relationship_timeline.sql")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def account_scope(key):
    return encode([key.channel, key.account_id])


def timestamp(value):
    return datetime.fromtimestamp(value, UTC)


def record(row):
    """Keep the existing epoch-seconds application/API contract, with native SQL timestamps."""
    return {
        key: value.timestamp() if isinstance(value, datetime) else value
        for key, value in row.items()
    }


class Store:
    def __init__(self, connection, settings):
        self.db = connection
        self._gate = asyncio.Lock()
        self._style_sources = {
            rule.scope: (settings.account_for(rule).self_id, rule.style_learning_after)
            for rule in settings.conversations
            if rule.style_learning
        }
        self._writing_styles = {}
        self._style_history = {}

    async def load_style_history(self, settings):
        # Startup only, before the first request. Database maintenance skips exports.
        self._style_history = await asyncio.to_thread(style_history.load, settings)

    @classmethod
    async def open(cls, settings, *, migrate=False):
        connection = None
        try:
            connection = await psycopg.AsyncConnection.connect(
                settings.database_url.get_secret_value(),
                autocommit=True,
                row_factory=dict_row,
                connect_timeout=5,
                application_name="baepilot",
            )
            store = cls(connection, settings)
            # A dedicated connection owns this lock for the Store's entire lifetime.
            # No pooling/reconnect: a lost lock session must not silently resume sending.
            locked = await store._one(
                "SELECT pg_try_advisory_lock(hashtextextended(current_database() || ':' || %s, 0)) AS locked",
                (settings.database_schema,),
            )
            if not locked["locked"]:
                raise AppError("database_in_use", 409)
            await store._execute("SET statement_timeout = '10s'")
            await store._execute("SET lock_timeout = '5s'")
            await store._execute("SET idle_in_transaction_session_timeout = '15s'")
            async with store.transaction():
                await store._execute(
                    sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                        sql.Identifier(settings.database_schema)
                    )
                )
                await store._execute(
                    sql.SQL("SET search_path TO {}, pg_catalog").format(
                        sql.Identifier(settings.database_schema)
                    )
                )
                tables = await store._all(
                    "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname=%s",
                    (settings.database_schema,),
                )
                version = 0
                if tables:
                    if not any(table["tablename"] == "schema_version" for table in tables):
                        raise AppError("unsupported_database_version", 503)
                    versions = await store._all("SELECT version FROM schema_version")
                    if len(versions) != 1 or versions[0]["version"] not in range(
                        1, len(MIGRATIONS) + 1
                    ):
                        raise AppError("unsupported_database_version", 503)
                    version = versions[0]["version"]
                    if version < len(MIGRATIONS) and not migrate:
                        raise AppError("database_upgrade_required", 503)
                for script in MIGRATIONS[version:]:
                    await store._run_sql_file(script)
            return store
        except BaseException as exc:
            if connection is not None:
                await connection.close()
            if isinstance(exc, psycopg.Error):
                raise AppError("database_unavailable", 503) from None
            raise

    async def close(self):
        await self.db.close()

    async def _run_sql_file(self, name):
        script = await asyncio.to_thread(Path(__file__).with_name(name).read_text)
        await self._execute(script)

    @asynccontextmanager
    async def transaction(self):
        async with self._gate:
            try:
                async with self.db.transaction():
                    yield
            except psycopg.Error:
                raise AppError("database_error", 503) from None

    async def _execute(self, query, args=None):
        async with self.db.cursor() as cursor:
            await cursor.execute(query, args)

    async def _one(self, query, args=None):
        async with self.db.cursor() as cursor:
            await cursor.execute(query, args)
            row = await cursor.fetchone()
            return record(row) if row is not None else None

    async def _all(self, query, args=None):
        async with self.db.cursor() as cursor:
            await cursor.execute(query, args)
            return [record(row) for row in await cursor.fetchall()]

    async def _audit(self, scope, action, now, **details):
        await self._execute(
            "INSERT INTO audit_log(scope,action,details,created_at) VALUES(%s,%s,%s,%s)",
            (scope, action, Jsonb(details), timestamp(now)),
        )

    async def _open(self, key):
        controls = await self._all(
            "SELECT mode FROM controls WHERE scope IN (%s,%s)", ("*", account_scope(key))
        )
        return all(item["mode"] == "auto" for item in controls)

    async def _unknown(self, scope):
        return (
            await self._one(
                "SELECT send_id FROM outbox WHERE scope=%s AND status='unknown' LIMIT 1", (scope,)
            )
            is not None
        )

    async def _cancel(self, scopes, status="cancelled"):
        await self._execute(
            "UPDATE outbox SET status=%s WHERE scope=ANY(%s::text[]) AND status='pending'",
            (status, scopes),
        )
        if status == "cancelled":
            await self._execute(
                "UPDATE jobs SET status='cancelled' WHERE scope=ANY(%s::text[]) AND status='pending'",
                (scopes,),
            )
            await self._execute(
                "UPDATE events SET status='ignored_control' WHERE scope=ANY(%s::text[]) AND status='queued'",
                (scopes,),
            )

    async def _enqueue(self, kind, scope, now, payload=None, debounce=0, max_wait=0, capacity=1000):
        current = await self._one(
            "SELECT * FROM jobs WHERE kind=%s AND scope=%s AND status='pending'", (kind, scope)
        )
        if current:
            due = min(now + debounce, current["first_at"] + max_wait)
            if kind == "memory" and current["payload"].get("source_version", 0) > (
                payload or {}
            ).get("source_version", 0):
                return
            await self._execute(
                "UPDATE jobs SET due_at=%s,payload=%s WHERE job_id=%s",
                (timestamp(due), Jsonb(payload or {}), current["job_id"]),
            )
        else:
            count = await self._one(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('pending','running')"
            )
            if count["n"] >= capacity:
                raise AppError("queue_full", 503)
            await self._execute(
                "INSERT INTO jobs(kind,scope,status,due_at,first_at,payload) VALUES(%s,%s,'pending',%s,%s,%s)",
                (kind, scope, timestamp(now + debounce), timestamp(now), Jsonb(payload or {})),
            )

    async def ingest(self, event, *, initial_mode, authorized, now, debounce, max_wait, capacity):
        key, scope = event.key, event.key.scope
        async with self.transaction():
            existing = await self._one(
                "SELECT record_id,payload_hash,status FROM events WHERE scope=%s AND event_id=%s",
                (scope, event.event_id),
            )
            if existing:
                if existing["payload_hash"] != event.payload_hash:
                    raise AppError("event_id_conflict")
                return Acceptance(
                    record_id=existing["record_id"], status=existing["status"], duplicate=True
                )
            await self._execute(
                "INSERT INTO conversations(scope,channel,account_id,conversation_id,mode) VALUES(%s,%s,%s,%s,%s) ON CONFLICT (scope) DO NOTHING",
                (scope, key.channel, key.account_id, key.conversation_id, initial_mode),
            )
            conversation = await self._one("SELECT * FROM conversations WHERE scope=%s", (scope,))
            echo = None
            if event.origin == "bot":
                echo = await self._one(
                    "SELECT send_id FROM outbox WHERE send_id=%s AND scope=%s AND text=%s AND status IN ('sending','sent','unknown')",
                    (event.client_send_id, scope, event.text),
                )
            unsupported = event.message_type != "text" or event.conversation_type != "direct"
            if echo:
                status = "echo"
            elif event.direction == "outbound" or unsupported:
                status = "handoff" if not unsupported else "unsupported"
                await self._execute(
                    "UPDATE conversations SET mode='handoff',revision=revision+1 WHERE scope=%s",
                    (scope,),
                )
                await self._cancel([scope])
            else:
                eligible = (
                    authorized
                    and conversation["mode"] == "auto"
                    and await self._open(key)
                    and not await self._unknown(scope)
                )
                status = "queued" if eligible else "ignored_mode"
                await self._execute(
                    "UPDATE conversations SET revision=revision+1 WHERE scope=%s", (scope,)
                )
                await self._cancel([scope], "superseded")
            inserted = await self._one(
                "INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING record_id",
                (
                    scope,
                    event.event_id,
                    event.payload_hash,
                    Jsonb(event.model_dump(mode="json")),
                    event.direction,
                    event.text,
                    status,
                    timestamp(now),
                ),
            )
            record_id = inserted["record_id"]
            if event.origin == "human":
                self._writing_styles.pop(scope, None)
            if status == "queued":
                await self._enqueue(
                    "process", scope, now, debounce=debounce, max_wait=max_wait, capacity=capacity
                )
            return Acceptance(record_id=record_id, status=status)

    async def conversation(self, key):
        async with self._gate:
            result = await self._one("SELECT * FROM conversations WHERE scope=%s", (key.scope,))
            if not result:
                raise AppError("conversation_not_found", 404)
            result["in_flight"] = (
                await self._one(
                    "SELECT COUNT(*) AS n FROM outbox WHERE scope=%s AND status='sending'",
                    (key.scope,),
                )
            )["n"]
            result["unknown_deliveries"] = await self._unknown(key.scope)
            return result

    async def event(self, record_id):
        async with self._gate:
            result = await self._one("SELECT * FROM events WHERE record_id=%s", (record_id,))
            if not result:
                raise AppError("event_not_found", 404)
            return result

    async def messages(self, key, limit=50, before=None):
        async with self._gate:
            rows = await self._all(
                "SELECT * FROM events WHERE scope=%s AND record_id<%s ORDER BY record_id DESC LIMIT %s",
                (key.scope, before or 9223372036854775807, limit),
            )
            return [
                {
                    **row["payload"],
                    "record_id": row["record_id"],
                    "status": row["status"],
                }
                for row in reversed(rows)
            ]

    async def outbox(self, key, limit=50, before=None):
        async with self._gate:
            rows = await self._all(
                "SELECT * FROM outbox WHERE scope=%s AND cursor<%s ORDER BY cursor DESC LIMIT %s",
                (key.scope, before or 9223372036854775807, limit),
            )
            return list(reversed(rows))

    async def delivery(self, send_id):
        async with self._gate:
            result = await self._one("SELECT * FROM outbox WHERE send_id=%s", (send_id,))
            if not result:
                raise AppError("delivery_not_found", 404)
            return result

    async def latest_run(self, key):
        async with self._gate:
            return await self._one(
                "SELECT * FROM runs WHERE scope=%s ORDER BY run_seq DESC LIMIT 1", (key.scope,)
            )

    async def change_mode(self, key, mode, expected_revision, now):
        async with self.transaction():
            row = await self._one("SELECT * FROM conversations WHERE scope=%s", (key.scope,))
            if not row:
                raise AppError("conversation_not_found", 404)
            if row["revision"] != expected_revision:
                raise AppError("revision_conflict")
            await self._execute(
                "UPDATE conversations SET mode=%s,revision=revision+1 WHERE scope=%s",
                (mode, key.scope),
            )
            await self._cancel([key.scope])
            await self._audit(key.scope, "mode_changed", now, mode=mode)
        return await self.conversation(key)

    async def change_control(self, mode, expected_revision, now, key=None):
        scope = account_scope(key) if key else "*"
        async with self.transaction():
            await self._execute(
                "INSERT INTO controls VALUES(%s,'auto',0) ON CONFLICT (scope) DO NOTHING", (scope,)
            )
            row = await self._one("SELECT * FROM controls WHERE scope=%s", (scope,))
            if row["revision"] != expected_revision:
                raise AppError("revision_conflict")
            await self._execute(
                "UPDATE controls SET mode=%s,revision=revision+1 WHERE scope=%s", (mode, scope)
            )
            conversations = await self._all(
                "SELECT scope FROM conversations"
                if key is None
                else "SELECT scope FROM conversations WHERE channel=%s AND account_id=%s",
                () if key is None else (key.channel, key.account_id),
            )
            scopes = [item["scope"] for item in conversations]
            await self._execute(
                "UPDATE conversations SET revision=revision+1 WHERE scope=ANY(%s::text[])",
                (scopes,),
            )
            await self._cancel(scopes)
            await self._audit(scope, "control_changed", now, mode=mode)
            result = await self._one("SELECT * FROM controls WHERE scope=%s", (scope,))
            result["in_flight"] = (
                await self._one(
                    "SELECT COUNT(*) AS n FROM outbox WHERE status='sending'"
                    if key is None
                    else "SELECT COUNT(*) AS n FROM outbox o JOIN conversations c ON c.scope=o.scope WHERE o.status='sending' AND c.channel=%s AND c.account_id=%s",
                    () if key is None else (key.channel, key.account_id),
                )
            )["n"]
            return result

    async def recover(self, now):
        async with self.transaction():
            await self._execute(
                "UPDATE outbox SET status='unknown',error='interrupted_send' WHERE status='sending'"
            )
            await self._execute(
                "UPDATE runs SET status='interrupted',error='interrupted_generation' WHERE status='running'"
            )
            running = await self._all("SELECT * FROM jobs WHERE status='running'")
            for job in running:
                pending = await self._one(
                    "SELECT job_id FROM jobs WHERE kind=%s AND scope=%s AND status='pending'",
                    (job["kind"], job["scope"]),
                )
                await self._execute(
                    "UPDATE jobs SET status=%s,due_at=%s WHERE job_id=%s",
                    ("cancelled" if pending else "pending", timestamp(now), job["job_id"]),
                )

    async def due_jobs(self, now):
        async with self._gate:
            return await self._all(
                "SELECT * FROM jobs WHERE status='pending' AND due_at<=%s ORDER BY (kind='process') DESC,due_at,job_id LIMIT 100",
                (timestamp(now),),
            )

    async def claim_job(self, job_id):
        async with self.transaction():
            claimed = await self._one(
                "UPDATE jobs SET status='running',attempts=attempts+1 WHERE job_id=%s AND status='pending' RETURNING job_id",
                (job_id,),
            )
            return claimed is not None

    async def finish_job(self, job_id, *, error=None, retry_at=None):
        async with self.transaction():
            job = await self._one("SELECT * FROM jobs WHERE job_id=%s", (job_id,))
            pending = await self._one(
                "SELECT job_id FROM jobs WHERE kind=%s AND scope=%s AND status='pending'",
                (job["kind"], job["scope"]),
            )
            status = "done" if error is None else "failed"
            if error and retry_at is not None and not pending:
                status = "pending"
            await self._execute(
                "UPDATE jobs SET status=%s,error=%s,due_at=%s WHERE job_id=%s",
                (
                    status,
                    error,
                    timestamp(retry_at if retry_at is not None else job["due_at"]),
                    job_id,
                ),
            )

    async def snapshot(self, key, now, limit, max_chars, *, defer_recall=False):
        async with self.transaction():
            row = await self._one("SELECT * FROM conversations WHERE scope=%s", (key.scope,))
            if (
                not row
                or row["mode"] != "auto"
                or not await self._open(key)
                or await self._unknown(key.scope)
            ):
                return None
            pending = await self._one(
                "SELECT COUNT(*) AS count,MAX(record_id) AS last,"
                "SUM(char_length(payload->>'text')) AS text_chars FROM events "
                "WHERE scope=%s AND record_id>%s AND status='queued'",
                (key.scope, row["last_processed"]),
            )
            if not pending["count"]:
                return None
            run_id = uuid.uuid4().hex
            await self._execute(
                "INSERT INTO runs(run_id,scope,revision,last_event_id,status,created_at) VALUES(%s,%s,%s,%s,'running',%s)",
                (run_id, key.scope, row["revision"], pending["last"], timestamp(now)),
            )
            snapshot = {
                "run_id": run_id,
                "revision": row["revision"],
                "last_event_id": pending["last"],
                "queued_count": pending["count"],
            }
            lower_bound = messages_lower_bound(pending["count"], pending["text_chars"])
            if lower_bound > max_chars:
                logger.warning(
                    "context_overflow",
                    extra={
                        "role": "snapshot",
                        "required_lower_bound": lower_bound,
                        "max_context_chars": max_chars,
                        "queued_count": pending["count"],
                    },
                )
                return {**snapshot, "context_overflow": True}
            queued = await self._all(
                "SELECT record_id,payload FROM events WHERE scope=%s AND record_id>%s "
                "AND record_id<=%s AND status='queued' ORDER BY record_id",
                (key.scope, row["last_processed"], pending["last"]),
            )
            queued_by_id = {item["record_id"]: item["payload"] for item in queued}
            recent = await self._all(
                "SELECT record_id,CASE WHEN record_id>%s AND record_id<=%s "
                "AND status='queued' THEN NULL ELSE payload END AS payload "
                "FROM events WHERE scope=%s AND status!='echo' ORDER BY record_id DESC LIMIT %s",
                (row["last_processed"], pending["last"], key.scope, limit),
            )
            for item in recent:
                if item["payload"] is None:
                    item["payload"] = queued_by_id[item["record_id"]]
            anchor = next(
                (item for item in recent if item["payload"]["direction"] == "outbound"), None
            )
            if anchor is None:
                anchor = await self._one(
                    "SELECT record_id,payload FROM events WHERE scope=%s AND direction='outbound' "
                    "AND status!='echo' ORDER BY record_id DESC LIMIT 1",
                    (key.scope,),
                )
            candidates = {item["record_id"]: item["payload"] for item in recent}
            candidates.update(queued_by_id)
            if anchor:
                candidates[anchor["record_id"]] = anchor["payload"]
            if not defer_recall:
                query = "\n".join(m["text"] for m in reversed(queued_by_id.values()))
                snapshot["relationship_memories"] = await relationships.recall(
                    self, key.scope, query, {}
                )
            return {
                **snapshot,
                "queued_event_ids": list(queued_by_id),
                "outbound_anchor_id": anchor["record_id"] if anchor else None,
                "messages": [
                    {**payload, "record_id": source_id}
                    for source_id, payload in sorted(candidates.items())
                ],
                "memories": await self._memories(key.scope),
                "memory_version": row["memory_version"],
                "history_window": limit,
            }

    async def finish_run(self, key, snapshot, result, now, ttl, min_interval, capacity=1000):
        async with self.transaction():
            row = await self._one("SELECT * FROM conversations WHERE scope=%s", (key.scope,))
            current = (
                row["revision"] == snapshot["revision"]
                and row["mode"] == "auto"
                and await self._open(key)
                and not await self._unknown(key.scope)
            )
            if result is None and current:
                # An unexpected child cancellation cannot acknowledge queued input.
                raise AppError("generation_cancelled", 503)
            await self._execute(
                "UPDATE runs SET status=%s,result=%s WHERE run_id=%s",
                (
                    "completed" if current else "superseded",
                    Jsonb(result) if result is not None else None,
                    snapshot["run_id"],
                ),
            )
            if not current:
                return None
            queued = snapshot.get("queued_event_ids", ())
            queued_ids = set(queued)
            if (
                snapshot.get("context_overflow")
                or len(queued_ids) != len(queued)
                or len(queued_ids) != snapshot["queued_count"]
                or snapshot["last_event_id"] not in queued_ids
                or not queued_ids.issubset(item["record_id"] for item in snapshot["messages"])
            ):
                raise AppError("incomplete_snapshot", 502)
            # Check the entire pending interval in one statement. A mismatch
            # rolls back all updates, including the run status above.
            confirmed = await self._all(
                "UPDATE events SET status='handled' WHERE scope=%s "
                "AND record_id>%s AND record_id<=%s AND status='queued' RETURNING record_id",
                (key.scope, row["last_processed"], snapshot["last_event_id"]),
            )
            if {item["record_id"] for item in confirmed} != queued_ids:
                raise AppError("incomplete_snapshot", 502)
            await self._execute(
                "UPDATE conversations SET last_processed=%s WHERE scope=%s",
                (snapshot["last_event_id"], key.scope),
            )
            if result["status"] == "handoff":
                await self._execute(
                    "UPDATE conversations SET mode='handoff',revision=revision+1 WHERE scope=%s",
                    (key.scope,),
                )
                await self._cancel([key.scope])
            if result["status"] == "no_reply":
                await self._schedule_memory(key.scope, snapshot["last_event_id"], now, capacity)
            if result["status"] != "reply":
                return None
            send_id = uuid.uuid4().hex
            previous = await self._one(
                "SELECT MAX(sent_at) AS last FROM outbox WHERE scope=%s AND status='sent'",
                (key.scope,),
            )
            not_before = max(now, (previous["last"] or 0) + min_interval)
            await self._execute(
                "INSERT INTO outbox(send_id,scope,run_id,source_revision,text,status,created_at,expires_at,not_before) VALUES(%s,%s,%s,%s,%s,'pending',%s,%s,%s)",
                (
                    send_id,
                    key.scope,
                    snapshot["run_id"],
                    snapshot["revision"],
                    result["reply"],
                    timestamp(now),
                    timestamp(now + ttl),
                    timestamp(not_before),
                ),
            )
            return send_id

    async def fail_run(self, run_id, error):
        async with self.transaction():
            await self._execute(
                "UPDATE runs SET status='failed',error=%s WHERE run_id=%s", (error, run_id)
            )

    async def pending_deliveries(self, now):
        async with self._gate:
            return await self._all(
                "SELECT * FROM outbox WHERE status='pending' AND not_before<=%s ORDER BY created_at LIMIT 100",
                (timestamp(now),),
            )

    async def claim_delivery(self, send_id, authorized, now):
        async with self.transaction():
            row = await self._one("SELECT * FROM outbox WHERE send_id=%s", (send_id,))
            if not row or row["status"] != "pending" or row["not_before"] > now:
                return None
            key = ConversationKey.from_scope(row["scope"])
            conversation = await self._one(
                "SELECT * FROM conversations WHERE scope=%s", (key.scope,)
            )
            error = None
            if not authorized or conversation["mode"] != "auto" or not await self._open(key):
                error = "not_authorized"
            elif conversation["revision"] != row["source_revision"]:
                error = "stale_context"
            elif now >= row["expires_at"]:
                error = "reply_expired"
            elif await self._unknown(key.scope):
                return None
            if error:
                await self._execute(
                    "UPDATE outbox SET status='cancelled',error=%s WHERE send_id=%s",
                    (error, send_id),
                )
                return None
            await self._execute("UPDATE outbox SET status='sending' WHERE send_id=%s", (send_id,))
            return row

    async def record_delivery(
        self, send_id, result, self_id, now, capacity=1000, reconciliation=False
    ):
        async with self.transaction():
            row = await self._one("SELECT * FROM outbox WHERE send_id=%s", (send_id,))
            if not row:
                raise AppError("delivery_not_found", 404)
            if row["status"] not in ("sending", "unknown"):
                return row
            await self._execute(
                "UPDATE outbox SET status=%s,external_message_id=%s,error=%s,sent_at=CASE WHEN %s='sent' THEN %s ELSE sent_at END WHERE send_id=%s",
                (
                    result.status,
                    result.external_message_id,
                    result.reason,
                    result.status,
                    timestamp(now),
                    send_id,
                ),
            )
            if result.status == "sent":
                key = ConversationKey.from_scope(row["scope"])
                event = IncomingEvent(
                    **key.model_dump(),
                    event_id="sent-" + send_id,
                    sender_id=self_id,
                    direction="outbound",
                    origin="bot",
                    text=row["text"],
                    client_send_id=send_id,
                )
                inserted = await self._one(
                    "INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at) VALUES(%s,%s,%s,%s,%s,%s,'sent',%s) RETURNING record_id",
                    (
                        key.scope,
                        event.event_id,
                        event.payload_hash,
                        Jsonb(event.model_dump(mode="json")),
                        "outbound",
                        event.text,
                        timestamp(now),
                    ),
                )
                version = inserted["record_id"]
                await self._execute(
                    "UPDATE conversations SET revision=revision+1 WHERE scope=%s", (key.scope,)
                )
                await self._schedule_memory(key.scope, version, now, capacity)
            await self._audit(
                row["scope"],
                "delivery_reconciled" if reconciliation else "delivery_result",
                now,
                send_id=send_id,
                status=result.status,
            )
        return await self.delivery(send_id)

    async def mock_send(self, intent, now):
        async with self.transaction():
            row = await self._one("SELECT * FROM mock_receipts WHERE send_id=%s", (intent.send_id,))
            if row and (row["scope"] != intent.key.scope or row["text"] != intent.text):
                raise AppError("send_id_conflict")
            if not row:
                await self._execute(
                    "INSERT INTO mock_receipts VALUES(%s,%s,%s,%s,%s)",
                    (
                        intent.send_id,
                        intent.key.scope,
                        intent.text,
                        "mock-" + intent.send_id,
                        timestamp(now),
                    ),
                )
            return "mock-" + intent.send_id

    async def mock_receipt(self, send_id):
        async with self._gate:
            return await self._one("SELECT * FROM mock_receipts WHERE send_id=%s", (send_id,))

    async def _memories(self, scope):
        return await self._all("SELECT * FROM memories WHERE scope=%s ORDER BY memory_id", (scope,))

    async def _schedule_memory(self, scope, version, now, capacity):
        try:
            await self._enqueue(
                "memory", scope, now, {"source_version": version}, capacity=capacity
            )
        except AppError as exc:
            if exc.code != "queue_full":
                raise
            await self._audit(scope, "memory_queue_full", now)

    async def memories(self, key):
        async with self._gate:
            return await self._memories(key.scope)

    async def relationship_memories(self, key, *, history=False, limit=50, before=None):
        async with self._gate:
            return await relationships.list_memories(
                self, key.scope, history=history, limit=limit, before=before
            )

    async def relationship_timeline(self, key, *, topic=None, limit=50, before=None):
        async with self._gate:
            return await relationships.timeline(
                self, key.scope, topic=topic, limit=limit, before=before
            )

    async def relationship_profile(self, key):
        async with self._gate:
            self_id, after = self._style_sources.get(key.scope, (None, 0))
            return await relationships.profile(self, key.scope, self_id=self_id, after=after)

    async def writing_style(self, key):
        if key.scope not in self._style_sources:
            return {"state": "disabled"}
        self_id, after = self._style_sources[key.scope]
        # Same gate as ingestion: a new manual send can never race a stale
        # cache fill. Only aggregate statistics survive the initial read.
        async with self._gate:
            cached = self._writing_styles.get(key.scope)
            if cached is None:
                rows = await self._all(
                    """SELECT record_id,text FROM events e JOIN conversations c USING(scope)
                       WHERE scope=%s AND record_id>greatest(c.relationship_start,%s)
                         AND direction='outbound' AND status='handoff'
                         AND payload->>'origin'='human' AND payload->>'sender_id'=%s
                         AND payload->>'client_send_id' IS NULL
                         AND payload->>'message_type'='text' AND payload->>'conversation_type'='direct'
                         AND char_length(text)<=240
                       ORDER BY record_id DESC LIMIT %s""",
                    (key.scope, after, self_id, writing_style.WINDOW),
                )
                history = self._style_history.get(key.scope, style_history.History())
                live = (
                    await self._exchanges(key.scope, self_id, after, rows[0]["record_id"])
                    if rows
                    else ()
                )
                cached = history.learn(rows, live)
                self._writing_styles[key.scope] = cached
            return deepcopy(cached)

    async def _exchanges(self, scope, self_id, after, latest):
        # Keep *all* intervening events as barriers, including bot echoes and
        # handled inputs (a channel need not echo automated sends). Anchor the
        # window at the manual reply, so further bot traffic cannot age it out.
        events = await self._all(
            """SELECT CASE
                    WHEN payload->>'client_send_id' IS NOT NULL
                      OR payload->>'conversation_type' IS DISTINCT FROM 'direct'
                      OR payload->>'message_type' IS DISTINCT FROM 'text' THEN 'other'
                    WHEN direction='outbound' AND status='handoff'
                      AND payload->>'origin'='human' AND payload->>'sender_id'=%s THEN 'self'
                    WHEN direction='inbound' AND status IN ('ignored_mode','ignored_control')
                      AND payload->>'origin'='peer' AND payload->>'sender_id'<>%s THEN 'peer'
                    ELSE 'other' END AS speaker,
                    CASE WHEN char_length(text)<=240 THEN text ELSE '' END AS body,
                    COALESCE((payload->>'occurred_at')::timestamptz, received_at) AS at_time
               FROM events e JOIN conversations c USING(scope)
               WHERE scope=%s AND record_id>greatest(c.relationship_start,%s) AND record_id<=%s
               ORDER BY record_id DESC LIMIT %s""",
            (self_id, self_id, scope, after, latest, response_patterns.EVENT_WINDOW),
        )
        return response_patterns.exchanges(
            (e["speaker"], e["body"], e["at_time"]) for e in reversed(events)
        )

    async def semantic_page(self, key, before, *, limit):
        async with self._gate:
            return await self._all(
                """SELECT memory_id,topic,content,quote FROM relationship_memories
                   WHERE scope=%s AND is_current AND status<>'retracted' AND memory_id<%s
                   ORDER BY memory_id DESC LIMIT %s""",
                (key.scope, before or 2**63 - 1, limit),
            )

    async def recall(self, key, text, *, scores=None):
        async with self._gate:
            return await relationships.recall(self, key.scope, text, scores or {})

    async def edit_relationship_memory(self, key, change, expected_id, now):
        async with self.transaction():
            (memory_id,) = await relationships.apply_changes(
                self,
                key.scope,
                0,
                change.source_event_id,
                [change],
                timestamp(now),
                operator=True,
                expected_id=expected_id,
            )
            await self._audit(key.scope, "relationship_memory_edited", now, memory_id=memory_id)
            return memory_id

    async def memory_batch(self, key, version, limit):
        """Take unprocessed sources oldest first, even when pending jobs were coalesced."""
        async with self._gate:
            state = await self._one(
                "SELECT memory_version,relationship_start FROM conversations WHERE scope=%s",
                (key.scope,),
            )
            if state["memory_version"] >= version:
                return None
            after = max(state["memory_version"], state["relationship_start"])
            fresh = await self._all(
                f"""SELECT record_id, payload, received_at FROM events
                    WHERE scope=%s AND record_id>%s AND record_id<=%s
                      AND {relationships.ELIGIBLE_SOURCE}
                    ORDER BY record_id LIMIT 41""",
                (key.scope, after, version),
            )
            end = fresh[39]["record_id"] if len(fresh) > 40 else version
            fresh = fresh[:40]
            rows = await self._all(
                "SELECT record_id,payload,received_at FROM events WHERE scope=%s AND record_id<=%s "
                "AND status!='echo' ORDER BY record_id DESC LIMIT %s",
                (key.scope, end, limit),
            )
            merged = {row["record_id"]: row for row in [*rows, *fresh]}
            return end, [merged[i] for i in sorted(merged)], [row["record_id"] for row in fresh]

    async def save_memories(self, key, version, items, now, *, changes=()):
        async with self.transaction():
            row = await self._one(
                "SELECT memory_version,relationship_start FROM conversations WHERE scope=%s FOR UPDATE",
                (key.scope,),
            )
            if row["memory_version"] >= version:
                return
            if items:
                # MemoryItem already requires at least one citation. Here we
                # verify that all citations belong to this conversation/version.
                cited = {source for item in items for source in item.source_event_ids}
                allowed = await self._all(
                    "SELECT record_id FROM events WHERE scope=%s AND record_id<=%s AND record_id=ANY(%s)",
                    (key.scope, version, list(cited)),
                )
                if {event["record_id"] for event in allowed} != cited:
                    raise AppError("invalid_memory_evidence", 502)
            created_at = timestamp(now)
            await relationships.apply_changes(
                self,
                key.scope,
                max(row["memory_version"], row["relationship_start"]),
                version,
                changes,
                created_at,
            )
            await self._execute("DELETE FROM memories WHERE scope=%s", (key.scope,))
            async with self.db.cursor() as cursor:
                await cursor.executemany(
                    "INSERT INTO memories(scope,kind,content,source_event_ids,source_version,created_at) VALUES(%s,%s,%s,%s,%s,%s)",
                    [
                        (
                            key.scope,
                            item.kind,
                            item.content,
                            item.source_event_ids,
                            version,
                            created_at,
                        )
                        for item in items
                    ],
                )
            await self._execute(
                "UPDATE conversations SET memory_version=%s WHERE scope=%s", (version, key.scope)
            )

    async def status(self):
        async with self._gate:
            return {
                "conversations": await self._all("SELECT * FROM conversations"),
                "controls": await self._all("SELECT * FROM controls"),
                "jobs": await self._all(
                    "SELECT status,COUNT(*) AS count FROM jobs GROUP BY status"
                ),
                "deliveries": await self._all(
                    "SELECT status,COUNT(*) AS count FROM outbox GROUP BY status"
                ),
            }
