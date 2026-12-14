"""One non-reconnecting lock owner for writes, bounded read-only sessions for queries."""

from datetime import datetime

from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


def record(row):
    """Keep epoch seconds at the service boundary."""
    return {
        key: value.timestamp() if isinstance(value, datetime) else value
        for key, value in row.items()
    }


class Queries:
    def __init__(self, db):
        self.db = db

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


async def configure_session(connection, schema):
    await connection.execute(
        sql.SQL("""SET search_path TO {}, pg_catalog;
                   SET statement_timeout = '10s';
                   SET lock_timeout = '5s';
                   SET idle_in_transaction_session_timeout = '15s'""").format(
            sql.Identifier(schema)
        )
    )


def read_pool(settings):
    async def configure(connection):
        await configure_session(connection, settings.database_schema)
        await connection.execute("SET default_transaction_read_only = on")
        await connection.execute("SET default_transaction_isolation = 'repeatable read'")

    return AsyncConnectionPool(
        settings.database_url.get_secret_value(),
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "connect_timeout": 5,
            "application_name": "baepilot-reader",
        },
        min_size=0,
        max_size=settings.db_read_pool_size,
        timeout=5,
        open=False,
        configure=configure,
    )
