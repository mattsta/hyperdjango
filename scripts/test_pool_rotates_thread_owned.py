#!/usr/bin/env python3
# hyper-test: db_isolated
"""A connection a thread owns rotates under the pool's rule, like a pooled one.

What was wrong: ``POOL_MAX_QUERIES`` and ``POOL_MAX_LIFETIME_SECONDS`` were
applied only when a connection came back to the pool. The connection a
thread OWNS -- the fast path every native worker thread takes, one connection
kept for the thread -- never came back, so it never rotated: after a
switchover where the old primary stayed up read-only, every worker thread's
statements kept reaching it (SQLSTATE 25006 on every write, indefinitely).

What this proves, against a real database, on the connection this thread
owns (no multiplexing mark, so every statement runs on it):

- with ``POOL_MAX_QUERIES`` = 3, the thread holds one connection across
  statements and is on another one within a few more statements than that;
  a transaction block run on that connection (BEGIN sent on it) is never
  rotated mid-block -- every statement in it runs on one connection, in the
  block -- and the connection rotates once the block ends;
- with ``POOL_MAX_LIFETIME_SECONDS`` = 1, a connection older than that is
  replaced before the thread's next statement (waited for by condition: the
  backend pid changes);
- no limit is spelled ``none`` (None), never 0: both settings refuse 0 by
  name, ``HYPER_POOL_MAX_QUERIES=none`` reads None, and the native bridge
  (``_db_configure``) takes None for no limit and refuses 0 naming the
  setting, rather than reading it as "off".

Peak RSS: ~70 MB (two pools of three connections).
"""

import asyncio
import os
import secrets
from unittest.mock import patch

from hyperdjango._hyperdjango_native import _db_close_pool, _db_configure

from hyperdjango.conf import (
    DEFAULTS,
    clear_settings_cache,
    get_setting,
    validate_settings,
)
from hyperdjango.database import Database
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.isolation import isolated_database_locator

DB_URL = isolated_database_url()
POOL_SIZE = 3
MAX_QUERIES = 3
LIFETIME_SECONDS = 1
#: How long the lifetime case waits for the rotation before calling it absent:
#: many times the lifetime, so only a connection that never rotates fails it.
LIFETIME_WAIT_ROUNDS = 200
LIFETIME_POLL_SECONDS = 0.05


def own_url() -> str:
    """The test database under an application_name of its own, so the pool
    (built with this test's rotation settings) is this test's alone."""
    joiner = "&" if "?" in DB_URL else "?"
    return f"{DB_URL}{joiner}application_name=hd_pool_rot_{secrets.token_hex(4)}"


async def by_queries() -> None:
    with override_setting("POOL_MAX_QUERIES", MAX_QUERIES):
        db = Database(own_url(), max_size=POOL_SIZE)
        await db.connect()
    try:
        first = await db.query_val("SELECT pg_backend_pid()")
        again = await db.query_val("SELECT pg_backend_pid()")
        check(
            "the thread holds one connection of its own across statements",
            first == again,
            repr((first, again)),
        )
        pids = [
            await db.query_val("SELECT pg_backend_pid()")
            for _ in range(MAX_QUERIES * 3)
        ]
        check(
            f"past POOL_MAX_QUERIES={MAX_QUERIES} the thread's next statement "
            "runs on another connection",
            any(pid != first for pid in pids),
            repr((first, pids)),
        )
        # A transaction block on this thread's connection (BEGIN sent on it)
        # keeps that connection past the rotation rule until it ends: given
        # back mid-block, the block's earlier statements would roll back with
        # the closed connection and its later ones run outside it.
        async with db.transaction():
            await db.execute("SET LOCAL application_name = 'hd_rot_block'")
            in_block = [
                await db.query_val("SELECT pg_backend_pid()")
                for _ in range(MAX_QUERIES * 3)
            ]
            still = await db.query_val("SELECT current_setting('application_name')")
        check(
            "a transaction block on the thread's connection is never rotated "
            "mid-block: every statement in it ran on one connection, in it",
            len(set(in_block)) == 1 and still == "hd_rot_block",
            repr((in_block, still)),
        )
        after = [
            await db.query_val("SELECT pg_backend_pid()")
            for _ in range(MAX_QUERIES * 3)
        ]
        check(
            "and once the block ends, the connection rotates",
            any(pid != in_block[0] for pid in after),
            repr((in_block[0], after)),
        )
    finally:
        await db.disconnect()


async def by_lifetime() -> None:
    with (
        override_setting("POOL_MAX_QUERIES", None),
        override_setting("POOL_MAX_LIFETIME_SECONDS", LIFETIME_SECONDS),
    ):
        db = Database(own_url(), max_size=POOL_SIZE)
        await db.connect()
    try:
        first = await db.query_val("SELECT pg_backend_pid()")
        current = first
        for _ in range(LIFETIME_WAIT_ROUNDS):
            current = await db.query_val("SELECT pg_backend_pid()")
            if current != first:
                break
            await asyncio.sleep(LIFETIME_POLL_SECONDS)
        check(
            f"a thread's connection older than POOL_MAX_LIFETIME_SECONDS="
            f"{LIFETIME_SECONDS} is replaced before its next statement",
            current != first,
            repr((first, current)),
        )
    finally:
        await db.disconnect()


def no_limit_is_none() -> None:
    for name in ("POOL_MAX_QUERIES", "POOL_MAX_LIFETIME_SECONDS"):
        with patch.dict(DEFAULTS, {name: 0}):
            refused = validate_settings()
        check(
            f"{name}=0 is refused and named (`none` is no limit)",
            any(name in e for e in refused),
            repr(refused),
        )
        with patch.dict(DEFAULTS, {name: None}):
            accepted = validate_settings()
        check(f"{name}=None is accepted", not any(name in e for e in accepted))
    with patch.dict(os.environ, {"HYPER_POOL_MAX_QUERIES": "none"}):
        clear_settings_cache()
        check(
            "HYPER_POOL_MAX_QUERIES=none reads None",
            get_setting("POOL_MAX_QUERIES") is None,
            repr(get_setting("POOL_MAX_QUERIES")),
        )
    clear_settings_cache()

    locator = isolated_database_locator()
    for label, queries, lifetime, setting in (
        ("max_queries 0", 0, None, "POOL_MAX_QUERIES"),
        ("max_lifetime 0", None, 0, "POOL_MAX_LIFETIME_SECONDS"),
        ("max_queries -1", -1, None, "POOL_MAX_QUERIES"),
    ):
        message = ""
        try:
            _db_close_pool(
                _db_configure(
                    locator.url,
                    1,
                    10_000,
                    0,
                    queries,
                    lifetime,
                    0,
                    locator.search_path or None,
                )
            )
        except ValueError as exc:
            message = str(exc)
        check(
            f"the native bridge refuses {label}, naming {setting}",
            setting in message and "None" in message,
            message,
        )
    handle = _db_configure(
        locator.url, 1, 10_000, 0, None, None, 0, locator.search_path or None
    )
    _db_close_pool(handle)
    check("the native bridge takes None for no rotation", handle >= 0)


def main() -> bool:
    no_limit_is_none()
    asyncio.run(by_queries())
    asyncio.run(by_lifetime())
    return finish()


if __name__ == "__main__":
    run_main(main)
