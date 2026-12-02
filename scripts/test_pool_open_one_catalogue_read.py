# hyper-test: unit
"""Opening a pool reads both extension type OIDs in one catalogue statement.

What was wrong
--------------
``Database.open_pool`` called ``_db_register_vector`` and then
``_db_register_hstore`` (and the Django backend did the same in
``init_connection_state``). Each ran ``extensionTypeOid`` in ``zig/src/db.zig``
— its own statement against pg_extension/pg_depend/pg_type, which the driver
sends as a Parse/Describe round trip and a Bind/Execute round trip — so every
pool open made four round trips on a connection it had just opened, before it
could answer anything. In loaded pool-open samples those reads were the largest
single cost of the open.

Why it mattered
---------------
A pool open is on the path of every process start and every test file, and
under load each round trip waits behind the server's own contention; two
statements that ask the same catalogue the same question about two names are
one statement's work.

What this proves
----------------
Against a scripted PostgreSQL stand-in on a loopback socket that answers every
statement with the row ``(16400, 16500)``: ``Database.connect()`` sends exactly
one statement, it asks for both the ``vector`` and the ``hstore`` type, and it
costs two Syncs (one statement) — where the old open sent two statements and
four. ``_db_register_extension_types`` hands back the stand-in's answers as
``(vector_oid, hstore_oid)``, which is what the open registered. The budget
and refusals the open keeps are held by ``scripts/test_pool_open_deadline.py``.

Peak RSS: under 120 MB — one process, a handful of loopback sockets.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg_standin import PgStandIn  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_register_extension_types,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
)

BUDGET_MS = 2000
JOIN_CEILING_S = 15.0
VECTOR_OID = 16400
HSTORE_OID = 16500


@dataclass(slots=True)
class Opened:
    error: str = ""
    finished: bool = False
    oids: tuple[int, int] = (0, 0)
    sql_at_open: tuple[str, ...] = ()
    syncs_at_open: int = 0


def _open(server: PgStandIn) -> Opened:
    opened = Opened()

    def run() -> None:
        db = Database(server.url())
        try:
            asyncio.run(db.connect())
        except RuntimeError as exc:
            opened.error = str(exc)
            opened.finished = True
            return
        with server.lock:
            opened.sql_at_open = tuple(server.parsed_sql)
            opened.syncs_at_open = server.syncs
        try:
            opened.oids = _db_register_extension_types(db.pool_handle)
        finally:
            asyncio.run(db.disconnect())
        opened.finished = True

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(JOIN_CEILING_S)
    return opened


def main() -> bool:
    server = PgStandIn(row=(VECTOR_OID, HSTORE_OID))
    try:
        with override_setting("CONNECT_TIMEOUT_MS", BUDGET_MS):
            opened = _open(server)
    finally:
        server.close()
    check(
        "the pool opens against the stand-in",
        opened.finished and not opened.error,
        opened.error or f"still running after {JOIN_CEILING_S}s",
    )
    catalogue = [sql for sql in opened.sql_at_open if "pg_extension" in sql]
    check(
        "opening the pool sends one statement, and it reads pg_extension",
        len(opened.sql_at_open) == 1 and len(catalogue) == 1,
        repr(opened.sql_at_open),
    )
    check(
        "that statement asks for both the vector and the hstore type",
        bool(catalogue) and "'vector'" in catalogue[0] and "'hstore'" in catalogue[0],
        repr(catalogue),
    )
    check(
        "it costs one statement's two round trips (Parse/Describe, Bind/Execute)",
        opened.syncs_at_open == 2,
        f"{opened.syncs_at_open} Syncs",
    )
    check(
        "the OIDs registered are the catalogue's answers, vector then hstore",
        opened.oids == (VECTOR_OID, HSTORE_OID),
        repr(opened.oids),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
