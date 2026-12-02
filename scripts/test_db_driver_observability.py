#!/usr/bin/env python3
# hyper-test: db_isolated
"""The database driver says what went wrong under the pool.

What was wrong: a failover, a reconnect, a TLS/auth/GSS failure and a cancel
emitted no metric; a handshake that gave up printed to raw stderr; a
failover list's connect failure named one error for the whole list; and
``pool_stats()`` did not say which host the pool reached or how the session
was carried.

What this proves, over a real server:
* ``pool_stats()`` carries ``host`` (the host the pool reached), ``tls`` /
  ``gss`` and ``tls_version``;
* a connect the driver gives up on is counted by reason
  (``_db_driver_stats()["connect_failures"]``, published as
  ``hyperdjango_db_connect_failures_total{reason}``) and its notes reach the
  platform's logger (``log_driver_notes``), not stderr;
* a failover list's failure names every host it tried, one outcome each --
  ``127.0.0.1:<closed> ConnectionRefused; <host>:<port> not read-only``;
* a pooled connection past ``POOL_MAX_QUERIES`` is replaced and counted
  ``connections_replaced{reason="queries"}``.

Measured peak RSS: ~150 MB.
"""

import asyncio
from urllib.parse import urlsplit, urlunsplit

from hyperdjango._hyperdjango_native import _db_configure, _db_driver_stats

from hyperdjango.connparams import describe_connection_url
from hyperdjango.database import Database, log_driver_notes
from hyperdjango.db import DatabaseError
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.pgwire import closed_loopback_port, closed_port_answer

DB_URL = isolated_database_url()


def _with_hosts(url: str, hosts: str, query: str) -> str:
    parts = urlsplit(url)
    userinfo = parts.netloc.rpartition("@")[0]
    netloc = f"{userinfo}@{hosts}" if userinfo else hosts
    joined = f"{parts.query}&{query}" if parts.query else query
    return urlunsplit(parts._replace(netloc=netloc, query=joined))


async def test_pool_stats(db: Database) -> None:
    await db.query_val("SELECT 1")
    stats = db.pool_stats()
    target = describe_connection_url(DB_URL).hosts[0]
    check(
        "pool_stats names the host it reached and how the session is carried",
        bool(stats["host"])
        and (target.unix or str(target.port) in str(stats["host"]))
        and stats["tls"] in (0, 1)
        and stats["gss"] in (0, 1)
        and isinstance(stats["tls_version"], str),
        repr({k: stats[k] for k in ("host", "tls", "gss", "tls_version")}),
    )


def test_connect_failures() -> None:
    before = dict(_db_driver_stats()["connect_failures"])
    log_driver_notes()
    # A port nothing listens on -- the failure is the point. Hosts answer it
    # differently (refused, or the SYN dropped and the connect timed out); the
    # host is asked first and the driver must report exactly that answer.
    dead = closed_loopback_port()
    answer = closed_port_answer(dead)
    try:
        # db-url-fixture: the closed port above.
        _db_configure(
            f"postgresql://u@127.0.0.1:{dead}/nothing", 1, 500, 0, None, None, 1, None
        )
        said = ""
    except RuntimeError as exc:
        said = str(exc)
    after = _db_driver_stats()["connect_failures"]
    reason = answer.driver_reason
    check(
        f"a connect given up on is counted under the reason it failed for "
        f"(this host: {answer.value} -> {answer.driver_error}, counted {reason})",
        f"err={answer.driver_error}" in said and after[reason] > before[reason],
        f"{before} -> {after}: {said[:200]}",
    )
    check(
        "the handshake's notes reach the logger (log_driver_notes)",
        log_driver_notes() >= 1,
    )


def test_per_host_outcomes() -> None:
    target = describe_connection_url(DB_URL).hosts[0]
    if target.unix:
        check("the per-host report needs a TCP database (skipped on a socket)", True)
        return
    dead = closed_loopback_port()
    answer = closed_port_answer(dead)
    url = _with_hosts(
        DB_URL,
        f"127.0.0.1:{dead},{target.host or target.hostaddr}:{target.port}",
        "target_session_attrs=read-only",
    )
    try:
        _db_configure(url, 1, 3000, 0, None, None, 1, None)
        said = ""
    except RuntimeError as exc:
        said = str(exc)
    log_driver_notes()
    check(
        "a failover list's failure names each host's outcome",
        f"hosts: 127.0.0.1:{dead} {answer.driver_error}" in said
        and f":{target.port} not read-only" in said,
        said,
    )


async def test_replacements() -> None:
    before = _db_driver_stats()["connections_replaced"]["queries"]
    with override_setting("POOL_MAX_QUERIES", 2):
        db = Database(DB_URL, max_size=33)
        await db.connect()
    try:
        for _ in range(8):
            await db.query_val("SELECT 1")
    finally:
        await db.disconnect()
    after = _db_driver_stats()["connections_replaced"]["queries"]
    check(
        "a connection past POOL_MAX_QUERIES is replaced and counted (queries)",
        after > before,
        f"{before} -> {after}",
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        await test_pool_stats(db)
    finally:
        await db.disconnect()
    await asyncio.to_thread(test_connect_failures)
    await asyncio.to_thread(test_per_host_outcomes)
    await test_replacements()


def main() -> bool:
    try:
        asyncio.run(run_tests())
    except DatabaseError as exc:
        check("the database answered", False, str(exc))
    return finish()


if __name__ == "__main__":
    run_main(main)
