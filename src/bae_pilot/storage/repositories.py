"""Short PostgreSQL transactions; never await a model or channel in a transaction."""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from bae_pilot import response_patterns, style_history, writing_style
from bae_pilot.domain import Acceptance, AppError, ConversationKey, IncomingEvent
from bae_pilot.models.context import messages_lower_bound
from bae_pilot.storage import migrations, relationships
from bae_pilot.storage.connections import Queries, configure_session, read_pool
from bae_pilot.storage.scheduling import POLL

logger = logging.getLogger(__name__)

MEMORY_BATCH_SIZE = 40


def timestamp(value):
    return datetime.fromtimestamp(value, UTC)


class Store(Queries):
    def __init__(self, connection, settings):
        super().__init__(connection)
        self._readers = read_pool(settings)
        self._settings = settings
        self._gate = asyncio.Lock()
        self._style_sources = {
            rule.scope: (settings.account_for(rule).self_id, rule.style_learning_after)
            for rule in settings.conversations
            if rule.style_learning
        }
        self._writing_styles = {}
        self._style_generation = dict.fromkeys(self._style_sources, 0)
        self._relationship_generation = {}
        self._style_history = {}

    async def load_style_history(self):
        # Startup only, before the first request. Database maintenance skips exports.
        self._style_history = await asyncio.to_thread(style_history.load, self._settings)

    @classmethod
    async def open(cls, settings, *, migrate=False):
        connection = None
        store = None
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
            # The pool has no write path and never replaces this session.
            locked = await store._one(
                "SELECT pg_try_advisory_lock(hashtextextended(current_database() || ':' || %s, 0)) AS locked",
                (settings.database_schema,),
            )
            if not locked["locked"]:
                raise AppError("database_in_use", 409)
            await configure_session(connection, settings.database_schema)
            async with store.transaction():
                await migrations.initialize(store, settings.database_schema, migrate=migrate)
            await store._readers.open()
            return store
        except BaseException as exc:
            if store is not None:
                with suppress(Exception):
                    await store._readers.close()
            if connection is not None:
                with suppress(Exception):
                    await connection.close()
            if isinstance(exc, psycopg.Error):
                raise AppError("database_unavailable", 503) from None
            raise

    async def close(self):
        try:
            await self._readers.close()
        finally:
            await self.db.close()

    @asynccontextmanager
    async def read(self):
        if self.db.closed:
            raise AppError("database_error", 503)
        try:
            async with self._readers.connection() as connection, connection.transaction():
                yield Queries(connection)
        except psycopg.Error:
            raise AppError("database_error", 503) from None

    def relationship_generation(self, scope):
        return self._relationship_generation.get(scope, 0)

    def _relationships_changed(self, scope):
        self._relationship_generation[scope] = self.relationship_generation(scope) + 1

    @asynccontextmanager
    async def _writer(self):
        async with self._gate:
            try:
                yield
            except psycopg.Error:
                raise AppError("database_error", 503) from None

    @asynccontextmanager
    async def transaction(self):
        async with self._writer(), self.db.transaction():
            yield

    async def _audit(self, scope, action, now, **details):
        await self._execute(
            "INSERT INTO audit_log(scope,action,details,created_at) VALUES(%s,%s,%s,%s)",
            (scope, action, Jsonb(details), timestamp(now)),
        )

    async def _routing_state(self, key):
        """Read fresh controls and delivery blockers at each decision, within its transaction."""
        return await self._one(
            """SELECT revision,last_processed,
                      mode='auto' AND NOT EXISTS (
                          SELECT FROM controls WHERE scope IN ('*',%s) AND mode<>'auto'
                      ) AS enabled,
                      EXISTS (
                          SELECT FROM outbox WHERE scope=c.scope AND status='unknown'
                      ) AS unknown_deliveries
               FROM conversations c WHERE scope=%s""",
            (key.account_scope, key.scope),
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
        payload = payload or {}
        current = await self._one(
            "SELECT job_id,first_at,payload FROM jobs WHERE kind=%s AND scope=%s AND status='pending'",
            (kind, scope),
        )
        if current:
            due = min(now + debounce, current["first_at"] + max_wait)
            if (
                kind == "memory"
                and current["payload"].get("source_version", 0) > payload["source_version"]
            ):
                return
            await self._execute(
                "UPDATE jobs SET due_at=%s,payload=%s WHERE job_id=%s",
                (timestamp(due), Jsonb(payload), current["job_id"]),
            )
        else:
            count = await self._one(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('pending','running')"
            )
            if count["n"] >= capacity:
                raise AppError("queue_full", 503)
            await self._execute(
                "INSERT INTO jobs(kind,scope,status,due_at,first_at,payload) VALUES(%s,%s,'pending',%s,%s,%s)",
                (kind, scope, timestamp(now + debounce), timestamp(now), Jsonb(payload)),
            )

    async def _insert_event(self, scope, event, status, now):
        row = await self._one(
            """INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING record_id""",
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
        return row["record_id"]

    async def ingest(
        self,
        event,
        *,
        initial_mode,
        authorized,
        now,
        debounce,
        max_wait,
        capacity,
        reply_context=None,
    ):
        key = event.key
        scope = key.scope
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
                status = "unsupported" if unsupported else "handoff"
                await self._execute(
                    "UPDATE conversations SET mode='handoff',revision=revision+1 WHERE scope=%s",
                    (scope,),
                )
                await self._cancel([scope])
            else:
                state = await self._routing_state(key)
                eligible = authorized and state["enabled"] and not state["unknown_deliveries"]
                status = "queued" if eligible else "ignored_mode"
                await self._execute(
                    "UPDATE conversations SET revision=revision+1 WHERE scope=%s", (scope,)
                )
                await self._cancel([scope], "superseded")
            record_id = await self._insert_event(scope, event, status, now)
            if status == "queued":
                if reply_context is not None:
                    await self._execute(
                        """INSERT INTO connector_replies(scope,record_id,context) VALUES(%s,%s,%s)
                           ON CONFLICT(scope) DO UPDATE SET record_id=excluded.record_id,
                           context=excluded.context""",
                        (scope, record_id, reply_context),
                    )
                await self._enqueue(
                    "process", scope, now, debounce=debounce, max_wait=max_wait, capacity=capacity
                )
        if event.origin == "human" and scope in self._style_sources:
            self._style_generation[scope] += 1
            self._writing_styles.pop(scope, None)
        return Acceptance(record_id=record_id, status=status)

    async def bind_accounts(self, bindings):
        async with self.transaction():
            for account, installation in bindings:
                params = (account.channel, account.account_id)
                await self._execute(
                    """INSERT INTO connector_accounts(channel,account_id,self_id,installation)
                       VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*params, account.self_id, installation),
                )
                bound = await self._one(
                    """SELECT self_id,installation FROM connector_accounts
                       WHERE channel=%s AND account_id=%s""",
                    params,
                )
                if (bound["self_id"], bound["installation"]) != (account.self_id, installation):
                    raise AppError("connector_identity_changed", 409)

    async def reply_context(self, intent):
        # This check is part of an in-flight delivery, independent of the read pool.
        async with self._writer():
            row = await self._one(
                """SELECT c.context FROM connector_replies c
                   JOIN runs r ON r.scope=c.scope AND r.last_event_id=c.record_id
                   JOIN outbox o ON o.run_id=r.run_id AND o.scope=c.scope
                   WHERE c.scope=%s AND o.send_id=%s AND o.status='sending'""",
                (intent.key.scope, intent.send_id),
            )
            return row["context"] if row else None

    async def connector_cursor(self, account):
        async with self.read() as reader:
            row = await reader._one(
                "SELECT position FROM connector_cursors WHERE channel=%s AND account_id=%s AND self_id=%s",
                (account.channel, account.account_id, account.self_id),
            )
            return row["position"] if row else ""

    async def save_connector_cursor(self, account, position):
        async with self.transaction():
            await self._execute(
                """INSERT INTO connector_cursors(channel,account_id,self_id,position)
                   VALUES(%s,%s,%s,%s) ON CONFLICT(channel,account_id,self_id)
                   DO UPDATE SET position=excluded.position""",
                (account.channel, account.account_id, account.self_id, position),
            )

    async def conversation(self, key):
        async with self.read() as reader:
            result = await reader._one(
                """SELECT c.*,
                          (SELECT count(*) FROM outbox WHERE scope=c.scope AND status='sending') AS in_flight,
                          EXISTS(SELECT FROM outbox WHERE scope=c.scope AND status='unknown') AS unknown_deliveries
                   FROM conversations c WHERE c.scope=%s""",
                (key.scope,),
            )
            if not result:
                raise AppError("conversation_not_found", 404)
            return result

    async def event(self, record_id):
        async with self.read() as reader:
            result = await reader._one("SELECT * FROM events WHERE record_id=%s", (record_id,))
            if not result:
                raise AppError("event_not_found", 404)
            return result

    async def messages(self, key, limit=50, before=None):
        async with self.read() as reader:
            rows = await reader._all(
                "SELECT record_id,payload,status FROM events WHERE scope=%s AND record_id<%s ORDER BY record_id DESC LIMIT %s",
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
        async with self.read() as reader:
            rows = await reader._all(
                "SELECT * FROM outbox WHERE scope=%s AND cursor<%s ORDER BY cursor DESC LIMIT %s",
                (key.scope, before or 9223372036854775807, limit),
            )
            return list(reversed(rows))

    @staticmethod
    async def _delivery(reader, send_id):
        result = await reader._one("SELECT * FROM outbox WHERE send_id=%s", (send_id,))
        if not result:
            raise AppError("delivery_not_found", 404)
        return result

    async def delivery(self, send_id):
        async with self.read() as reader:
            return await self._delivery(reader, send_id)

    async def latest_run(self, key):
        async with self.read() as reader:
            return await reader._one(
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
        scope = key.account_scope if key else "*"
        async with self.transaction():
            await self._execute(
                "INSERT INTO controls VALUES(%s,'auto',0) ON CONFLICT (scope) DO NOTHING", (scope,)
            )
            result = await self._one(
                """UPDATE controls SET mode=%s,revision=revision+1
                   WHERE scope=%s AND revision=%s RETURNING *""",
                (mode, scope, expected_revision),
            )
            if not result:
                raise AppError("revision_conflict")
            conversations = await self._all(
                "UPDATE conversations SET revision=revision+1 RETURNING scope"
                if key is None
                else "UPDATE conversations SET revision=revision+1 WHERE channel=%s AND account_id=%s RETURNING scope",
                () if key is None else (key.channel, key.account_id),
            )
            await self._cancel([item["scope"] for item in conversations])
            await self._audit(scope, "control_changed", now, mode=mode)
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
            running = await self._all("SELECT job_id,kind,scope FROM jobs WHERE status='running'")
            for job in running:
                pending = await self._one(
                    "SELECT job_id FROM jobs WHERE kind=%s AND scope=%s AND status='pending'",
                    (job["kind"], job["scope"]),
                )
                await self._execute(
                    "UPDATE jobs SET status=%s,due_at=%s WHERE job_id=%s",
                    ("cancelled" if pending else "pending", timestamp(now), job["job_id"]),
                )

    async def poll(
        self, now, *, generation_slots, memory_slots, send_slots, busy, memory_busy, channel_slots
    ):
        """Use one autocommit statement, without borrowing context readers."""
        async with self._writer():
            return await self._one(
                POLL,
                {
                    "now": timestamp(now),
                    "generation_slots": generation_slots,
                    "memory_slots": memory_slots,
                    "send_slots": send_slots,
                    "busy": list(busy),
                    "memory_busy": list(memory_busy),
                    "channels": list(channel_slots),
                    "remaining": list(channel_slots.values()),
                },
            )

    async def finish_job(self, job_id, *, error=None, retry_at=None):
        # A newer pending job already covers this job's sources. Don't retry both.
        async with self.transaction():
            await self._execute(
                """UPDATE jobs j SET error=%s, due_at=COALESCE(%s, j.due_at),
                       status=CASE
                           WHEN %s AND NOT EXISTS (
                               SELECT 1 FROM jobs p
                               WHERE p.kind=j.kind AND p.scope=j.scope AND p.status='pending'
                           ) THEN 'pending'
                           ELSE %s END
                   WHERE j.job_id=%s""",
                (
                    error,
                    timestamp(retry_at) if retry_at is not None else None,
                    error is not None and retry_at is not None,
                    "done" if error is None else "failed",
                    job_id,
                ),
            )

    async def snapshot(self, key, now, limit, max_chars, *, defer_memories=False):
        async with self.transaction():
            row = await self._routing_state(key)
            if not row or not row["enabled"] or row["unknown_deliveries"]:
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
            # Deduplicate IDs before fetching JSONB. The window and anchor may
            # include a delivery acknowledged after the newest queued event.
            rows = await self._all(
                """WITH selected AS (
                       SELECT record_id FROM events
                       WHERE scope=%(scope)s AND status='queued'
                         AND record_id>%(after)s AND record_id<=%(last)s
                       UNION
                       (SELECT record_id FROM events WHERE scope=%(scope)s AND status!='echo'
                        ORDER BY record_id DESC LIMIT %(window)s)
                       UNION
                       (SELECT record_id FROM events WHERE scope=%(scope)s AND status!='echo'
                        AND direction='outbound' ORDER BY record_id DESC LIMIT 1)
                   )
                   SELECT record_id,payload,status FROM selected JOIN events USING(record_id)
                   ORDER BY record_id""",
                {
                    "scope": key.scope,
                    "after": row["last_processed"],
                    "last": pending["last"],
                    "window": limit,
                },
            )
            queued = [
                item
                for item in rows
                if item["status"] == "queued"
                and row["last_processed"] < item["record_id"] <= pending["last"]
            ]
            anchor = next(
                (
                    item["record_id"]
                    for item in reversed(rows)
                    if item["payload"]["direction"] == "outbound"
                ),
                None,
            )
            if not defer_memories:
                snapshot.update(await self._recent_memory(self, key.scope))
                query = "\n".join(item["payload"]["text"] for item in reversed(queued))
                snapshot["relationship_memories"] = await relationships.recall(
                    self, key.scope, query, {}, timezone=self._settings.timezone
                )
            return {
                **snapshot,
                "queued_event_ids": [item["record_id"] for item in queued],
                "outbound_anchor_id": anchor,
                "messages": [{**item["payload"], "record_id": item["record_id"]} for item in rows],
                "history_window": limit,
            }

    async def finish_run(self, key, snapshot, result, now, ttl, min_interval, capacity=1000):
        async with self.transaction():
            row = await self._routing_state(key)
            current = (
                row["revision"] == snapshot["revision"]
                and row["enabled"]
                and not row["unknown_deliveries"]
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

    async def claim_delivery(self, send_id, key, authorized, now):
        async with self.transaction():
            row = await self._one(
                """SELECT * FROM outbox o
                   WHERE send_id=%s AND scope=%s AND status='pending'
                     AND least(not_before,expires_at)<=%s
                     AND NOT EXISTS (SELECT FROM outbox other
                         WHERE other.scope=o.scope AND other.status='sending')""",
                (send_id, key.scope, timestamp(now)),
            )
            if not row:
                return None
            conversation = await self._routing_state(key)
            error = None
            if not authorized or not conversation["enabled"]:
                error = "not_authorized"
            elif conversation["revision"] != row["source_revision"]:
                error = "stale_context"
            elif now >= row["expires_at"]:
                error = "reply_expired"
            elif conversation["unknown_deliveries"]:
                return None
            if error:
                await self._execute(
                    "UPDATE outbox SET status='cancelled',error=%s WHERE send_id=%s",
                    (error, send_id),
                )
                return None
            interval = self._settings.channel_limit(key.channel).min_interval_s
            if interval:
                reserved = await self._one(
                    """INSERT INTO channel_throttles(channel,next_start) VALUES(%s,%s)
                       ON CONFLICT(channel) DO UPDATE SET next_start=excluded.next_start
                       WHERE channel_throttles.next_start<=%s RETURNING channel""",
                    (key.channel, timestamp(now + interval), timestamp(now)),
                )
                if not reserved:
                    return None
            await self._execute("UPDATE outbox SET status='sending' WHERE send_id=%s", (send_id,))
            return row

    async def record_delivery(
        self, send_id, result, self_id, now, capacity=1000, reconciliation=False
    ):
        async with self.transaction():
            row = await self._one(
                """UPDATE outbox SET status=%s,external_message_id=%s,error=%s,
                          sent_at=CASE WHEN %s='sent' THEN %s ELSE sent_at END
                   WHERE send_id=%s AND status IN ('sending','unknown') RETURNING *""",
                (
                    result.status,
                    result.external_message_id,
                    result.reason,
                    result.status,
                    timestamp(now),
                    send_id,
                ),
            )
            if row is None:
                return await self._delivery(self, send_id)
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
                version = await self._insert_event(row["scope"], event, "sent", now)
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
            return row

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
        async with self.read() as reader:
            return await reader._one("SELECT * FROM mock_receipts WHERE send_id=%s", (send_id,))

    @staticmethod
    async def _recent_memory(reader, scope):
        # Preserve the version even when the last update cleared all items.
        rows = await reader._all(
            """SELECT c.memory_version,m.* FROM conversations c
               LEFT JOIN memories m USING(scope)
               WHERE c.scope=%s ORDER BY m.memory_id""",
            (scope,),
        )
        version = rows[0]["memory_version"] if rows else 0
        for item in rows:
            del item["memory_version"]
        return {
            "memory_version": version,
            "memories": [r for r in rows if r["memory_id"] is not None],
        }

    async def recent_memory(self, key):
        async with self.read() as reader:
            return await self._recent_memory(reader, key.scope)

    async def _schedule_memory(self, scope, version, now, capacity):
        try:
            await self._enqueue(
                "memory", scope, now, {"source_version": version}, capacity=capacity
            )
        except AppError as exc:
            if exc.code != "queue_full":
                raise
            await self._audit(scope, "memory_queue_full", now)

    async def schedule_memory_sync(self, key, now, capacity):
        async with self.transaction():
            row = await self._one(
                "SELECT memory_version FROM conversations WHERE scope=%s FOR UPDATE",
                (key.scope,),
            )
            if not row:
                raise AppError("conversation_not_found", 404)
            latest = await self._one(
                "SELECT MAX(record_id) AS last FROM events WHERE scope=%s",
                (key.scope,),
            )
            target = latest["last"] or 0
            if target <= row["memory_version"]:
                return {"scheduled": False, "target_version": row["memory_version"]}
            await self._enqueue(
                "memory", key.scope, now, {"source_version": target}, capacity=capacity
            )
            await self._audit(key.scope, "memory_sync_scheduled", now, target_version=target)
            return {"scheduled": True, "target_version": target}

    async def memories(self, key):
        return (await self.recent_memory(key))["memories"]

    async def relationship_memories(self, key, *, history=False, limit=50, before=None):
        async with self.read() as reader:
            return await relationships.list_memories(
                reader, key.scope, history=history, limit=limit, before=before
            )

    async def relationship_timeline(self, key, *, topic=None, limit=50, before=None):
        async with self.read() as reader:
            return await relationships.timeline(
                reader,
                key.scope,
                topic=topic,
                limit=limit,
                before=before,
                timezone=self._settings.timezone,
            )

    async def relationship_profile(self, key):
        async with self.read() as reader:
            self_id, after = self._style_sources.get(key.scope, (None, 0))
            return await relationships.profile(reader, key.scope, self_id=self_id, after=after)

    async def writing_style(self, key):
        if key.scope not in self._style_sources:
            return {"state": "disabled"}
        self_id, after = self._style_sources[key.scope]
        cached = self._writing_styles.get(key.scope)
        if cached is not None:
            return deepcopy(cached)
        # A concurrent manual send invalidates even a cache fill still in progress.
        generation = self._style_generation[key.scope]
        async with self.read() as reader:
            rows = await reader._all(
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
                await self._exchanges(reader, key.scope, self_id, after, rows[0]["record_id"])
                if rows
                else ()
            )
        learned = history.learn(rows, live)
        if self._style_generation[key.scope] == generation:
            self._writing_styles[key.scope] = learned
        return deepcopy(learned)

    async def _exchanges(self, reader, scope, self_id, after, latest):
        # Keep *all* intervening events as barriers, including bot echoes and
        # handled inputs (a channel need not echo automated sends). Anchor the
        # window at the manual reply, so further bot traffic cannot age it out.
        events = await reader._all(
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
        async with self.read() as reader:
            return await reader._all(
                """SELECT memory_id,topic,content,quote FROM relationship_memories
                   WHERE scope=%s AND is_current AND status<>'retracted' AND memory_id<%s
                   ORDER BY memory_id DESC LIMIT %s""",
                (key.scope, before or 2**63 - 1, limit),
            )

    async def recall(self, key, text, *, scores=None):
        async with self.read() as reader:
            return await relationships.recall(
                reader, key.scope, text, scores or {}, timezone=self._settings.timezone
            )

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
        self._relationships_changed(key.scope)
        return memory_id

    async def memory_batch(self, key, version, limit):
        """Take unprocessed sources oldest first, even when pending jobs were coalesced."""
        async with self.read() as reader:
            state = await reader._one(
                "SELECT memory_version,relationship_start FROM conversations WHERE scope=%s",
                (key.scope,),
            )
            if state["memory_version"] >= version:
                return None
            after = max(state["memory_version"], state["relationship_start"])
            # Look ahead by one ID to distinguish a full final batch from a backlog.
            fresh = await reader._all(
                f"""SELECT record_id FROM events
                    WHERE scope=%s AND record_id>%s AND record_id<=%s
                      AND {relationships.ELIGIBLE_SOURCE}
                    ORDER BY record_id LIMIT %s""",
                (key.scope, after, version, MEMORY_BATCH_SIZE + 1),
            )
            ids = [row["record_id"] for row in fresh[:MEMORY_BATCH_SIZE]]
            end = ids[-1] if len(fresh) > MEMORY_BATCH_SIZE else version
            rows = await reader._all(
                """WITH selected AS (
                       (SELECT record_id FROM events WHERE scope=%s AND record_id<=%s
                        AND status!='echo' ORDER BY record_id DESC LIMIT %s)
                       UNION SELECT unnest(%s::bigint[])
                   )
                   SELECT record_id,payload,received_at FROM selected JOIN events USING(record_id)
                   ORDER BY record_id""",
                (key.scope, end, limit, ids),
            )
            return end, rows, ids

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

        self._relationships_changed(key.scope)

    async def status(self):
        async with self.read() as reader:
            return {
                "conversations": await reader._all("SELECT * FROM conversations"),
                "controls": await reader._all("SELECT * FROM controls"),
                "jobs": await reader._all(
                    "SELECT status,COUNT(*) AS count FROM jobs GROUP BY status"
                ),
                "deliveries": await reader._all(
                    "SELECT status,COUNT(*) AS count FROM outbox GROUP BY status"
                ),
            }
