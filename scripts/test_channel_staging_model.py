"""The channel layer's large-message staging table comes from a model.

What was wrong. ``PgChannelLayer._stage_large_message`` ran a literal ``CREATE
UNLOGGED TABLE IF NOT EXISTS hyper_channel_messages`` the first time it staged
a message: a table beside no model, which ``hyper setup`` could not see, a
schema diff could not describe and the schema repair could not keep, with no
index for the TTL reaper's sweep.

What the fix is. ``ChannelMessage`` (``hyperdjango.channels``) describes the
table — UNLOGGED, ``TimestampMixin``, an index on ``created_at`` — and the
layer creates it from the model (``create_table_for_model``, the call ``hyper
setup`` makes), stages a message through the model's save, reads it back and
reaps it through the model's queryset.

What this proves, against a real database: ``channels.py`` carries no CREATE
statement; the model is in the registry ``hyper setup`` reads; a published
message past the NOTIFY limit is staged in an UNLOGGED table built from the
model with the reaper's index; a node resolving the reference delivers the
exact message; and the reaper removes a row past its TTL.

Measured peak RSS: 65 MB.

# hyper-test: db_isolated
"""

import asyncio
import pathlib
import re

from hyperdjango.channels import ChannelMessage, Message, PgChannelLayer
from hyperdjango.database import Database, set_db
from hyperdjango.query import _model_registry
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
ROOT = pathlib.Path(__file__).resolve().parent.parent
DDL = re.compile(r"CREATE\s+(UNLOGGED\s+)?(TABLE|INDEX)", re.IGNORECASE)
TABLE = "hyper_channel_messages"


async def run_tests() -> None:
    source = (ROOT / "hyperdjango" / "channels.py").read_text(encoding="utf-8")
    check("channels.py carries no CREATE statement", DDL.search(source) is None)
    registered = {cls._meta.table for cls in _model_registry.values()}
    check("the staging table is a model table hyper setup creates", TABLE in registered)

    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    publisher = PgChannelLayer(database_url=DB_URL)
    reader = PgChannelLayer(database_url=DB_URL)
    await publisher.connect()
    await reader.connect()
    try:
        big = "x" * 9000
        await publisher.channel("stage").publish({"text": big})
        persistence = await db.query_val(
            "SELECT relpersistence::text FROM pg_class WHERE oid = to_regclass($1)",
            TABLE,
        )
        check("the staging table is UNLOGGED", persistence == "u", persistence)
        indexes = {
            r["indexname"]
            for r in await db.query(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                "AND tablename = $1",
                TABLE,
            )
        }
        check(
            "it carries the reaper's index",
            "idx_channel_messages_created" in indexes,
            indexes,
        )
        staged = await ChannelMessage.objects.all()
        check(
            "the message was staged through the model, stamped",
            len(staged) == 1 and staged[0].created_at is not None,
            staged,
        )

        received: list[Message] = []
        reader.channel("stage").subscribe(received.append)
        await reader._deliver_ref(staged[0].id)
        check(
            "resolving the reference delivers the exact message",
            received and all(m.data == {"text": big} for m in received),
            received,
        )

        publisher.staging_message_ttl_seconds = 0
        publisher.staging_reap_interval_seconds = 0.0
        await publisher._reap_stale_staging_rows()
        check(
            "the reaper removes a row past its TTL",
            await db.query_val(f"SELECT COUNT(*) FROM {TABLE}") == 0,
        )
    finally:
        await publisher.disconnect()
        await reader.disconnect()
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
