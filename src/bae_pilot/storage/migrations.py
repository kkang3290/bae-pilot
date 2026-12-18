"""Ordered SQL migrations run inside the lock owner's startup transaction."""

import asyncio
from importlib.resources import files

from psycopg import sql

from bae_pilot.domain import AppError

MIGRATIONS = (
    "schema.sql",
    "002_relationship_memory.sql",
    "003_relationship_timeline.sql",
    "004_connector_state.sql",
    "005_scheduling.sql",
    "006_indexes.sql",
)


async def _version(db):
    versions = await db._all("SELECT version FROM schema_version")
    if len(versions) != 1 or versions[0]["version"] not in range(1, len(MIGRATIONS) + 1):
        raise AppError("unsupported_database_version", 503)
    return versions[0]["version"]


async def initialize(db, schema, *, migrate):
    """Create a new schema or advance an explicitly selected existing version."""
    await db._execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
    tables = await db._one(
        """SELECT count(*) AS total, bool_or(tablename='schema_version') AS versioned
           FROM pg_catalog.pg_tables WHERE schemaname=%s""",
        (schema,),
    )
    version = 0
    if tables["total"]:
        if not tables["versioned"]:
            raise AppError("unsupported_database_version", 503)
        version = await _version(db)
        if version < len(MIGRATIONS) and not migrate:
            raise AppError("database_upgrade_required", 503)

    for target in range(version + 1, len(MIGRATIONS) + 1):
        source = files("bae_pilot.storage").joinpath(MIGRATIONS[target - 1])
        script = await asyncio.to_thread(source.read_text, encoding="utf-8")
        await db._execute(script)
        # A conditional UPDATE can affect zero rows without raising an error.
        if await _version(db) != target:
            raise AppError("unsupported_database_version", 503)
