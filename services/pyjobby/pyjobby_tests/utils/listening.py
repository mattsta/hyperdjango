"""Waiting for the platform's LISTEN hub before a test NOTIFYs."""

from __future__ import annotations

import asyncio
import time

from hyperdjango.database import Database
from hyperdjango.listen import listener_stats

#: How long the hub may take to LISTEN on every wanted channel.
LISTEN_SETTLE_TIMEOUT_SECONDS = 10.0


async def until_listening(database: Database) -> None:
    """Return once the hub has every wanted channel LISTENed on its connection
    and read by the server: a NOTIFY committed earlier reaches nobody."""
    deadline = time.monotonic() + LISTEN_SETTLE_TIMEOUT_SECONDS
    while True:
        stats = listener_stats(database.url)
        if stats is not None and stats.listening and stats.settled:
            return
        assert time.monotonic() < deadline, f"listener never settled: {stats}"
        await asyncio.sleep(0.02)


#: Every channel this schema's triggers NOTIFY on, read from the catalog.
_EMITTED_CHANNELS_SQL = r"""
SELECT DISTINCT
       (regexp_match(pg_get_triggerdef(t.oid),
                     $re$jorb_notify\('([a-z_]+)'$re$))[1]
           AS channel
  FROM pg_trigger t
  JOIN pg_proc p ON p.oid = t.tgfoid
  JOIN pg_class c ON c.oid = t.tgrelid
 WHERE p.proname = 'jorb_notify' AND NOT t.tgisinternal
   AND c.relnamespace = current_schema()::regnamespace
"""


async def emitted_notify_channels(db: Database) -> set[str]:
    """Every channel the schema can actually NOTIFY on, from the catalog.

    Read out of ``pg_trigger`` rather than the schema text, so a channel that
    is declared but never wired to a trigger does not count. Only this
    schema's triggers: the run database holds every test file's schema, and
    a trigger another file drops between the scan and pg_get_triggerdef()
    reads back as NULL (or fails to open its relation)."""
    return {r["channel"] for r in await db.query(_EMITTED_CHANNELS_SQL)}
