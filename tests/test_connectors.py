"""Channel registration and real schema upgrade boundaries."""

from importlib.resources import files

import psycopg
import pytest
from psycopg import sql

from bae_pilot.config import Settings
from bae_pilot.domain import AppError
from bae_pilot.storage.repositories import Store


def create_legacy_schema(db_config, version):
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(db_config["database_schema"]))
        )
        for name in (
            "schema.sql",
            "002_relationship_memory.sql",
            "003_relationship_timeline.sql",
            "004_connector_state.sql",
            "005_scheduling.sql",
        )[:version]:
            db.execute(files("bae_pilot.storage").joinpath(name).read_text())
        db.execute(
            "INSERT INTO conversations(scope,channel,account_id,conversation_id,mode) VALUES('test','mock','account','peer','paused')"
        )
        db.execute(
            "INSERT INTO events(scope,event_id,payload_hash,payload,direction,text,status,received_at) VALUES('test','old','hash','{}','inbound','keep','handled',now())"
        )

        if version >= 4:
            db.execute(
                "INSERT INTO connector_cursors VALUES ('wechat','account','bot','checkpoint')"
            )


@pytest.mark.parametrize("version", [3, 4, 5])
async def test_upgrade_preserves_events_and_adds_new_tables(db_config, version):
    create_legacy_schema(db_config, version)
    settings = Settings(**db_config)
    with pytest.raises(AppError, match="database_upgrade_required"):
        await Store.open(settings)
    for _ in range(2):
        store = await Store.open(settings, migrate=True)
        try:
            assert await store._all("SELECT * FROM channel_throttles") == []
            assert await store._one("SELECT version FROM schema_version") == {"version": 6}
            assert await store._all("SELECT text FROM events") == [{"text": "keep"}]
            assert await store._all("SELECT position FROM connector_cursors") == (
                [{"position": "checkpoint"}] if version >= 4 else []
            )
            assert await store._all("SELECT * FROM connector_replies") == []
            indexes = await store._one(
                "SELECT to_regclass('jobs_active') AS a, to_regclass('outbox_scope_sent') AS b, "
                "to_regclass('events_scope_outbound') AS c"
            )
            assert all(indexes.values())
        finally:
            await store.close()


async def test_upgrade_rolls_back_if_sql_does_not_advance_version(db_config):
    create_legacy_schema(db_config, 4)
    schema = sql.Identifier(db_config["database_schema"])
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        # Simulate a migration whose final UPDATE silently changes no rows.
        db.execute("CREATE RULE suppress_version AS ON UPDATE TO schema_version DO INSTEAD NOTHING")
    with pytest.raises(AppError, match="unsupported_database_version"):
        store = await Store.open(Settings(**db_config), migrate=True)
        await store.close()
    with psycopg.connect(db_config["database_url"]) as db:
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        assert db.execute("SELECT version FROM schema_version").fetchone() == (4,)
        assert db.execute(
            "SELECT to_regclass('channel_throttles'), to_regclass('jobs_due_kind'), to_regclass('outbox_unresolved')"
        ).fetchone() == (None, None, None)
        assert db.execute("SELECT position FROM connector_cursors").fetchone() == ("checkpoint",)
