"""What ``hyper setup`` does to a database, as one function: the schema's one
authority, callable in-process.

``setup_schema(models, db=db)`` installs the extensions the models need, then
drops the tables (``drop=True``, dependents first), creates every missing
table whole in foreign-key order, repairs every table that already existed to
its model and only then creates that table's indexes and triggers (which may
be over a column the repair added: :func:`~hyperdjango.migrations.provision_tables`),
and creates the declared functions, triggers and views. ``hyper setup`` is
this plus loading the application and running its seed. A service that
installs its own schema at runtime, or a test harness building a schema to
test against, calls this rather than reimplementing any part of it, so a
schema built in any of these ways is the one ``hyper setup`` would build.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from hyperdjango.conf import get_setting
from hyperdjango.connparams import own_session_url
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.fixtures import _sort_by_dependencies
from hyperdjango.locks import advisory_key_sql, advisory_key_text
from hyperdjango.logging import logger
from hyperdjango.migrations import provision_tables
from hyperdjango.models import (
    Model,
    create_extension,
    create_schema_objects,
    drop_order,
    drop_table_for_model,
    model_required_extensions,
    model_schema_objects,
)


@dataclass(frozen=True, slots=True)
class TableFailure:
    """A table whose DDL PostgreSQL refused, with the statement noted."""

    table: str
    error: str
    # The SQLSTATE PostgreSQL refused it with ("42501" insufficient
    # privilege, ...), empty when the failure was not the server's.
    sqlstate: str = ""


@dataclass(frozen=True, slots=True)
class SchemaSetupReport:
    """What a setup did: the tables it created (or found) and the declared
    objects it brought to their declarations."""

    tables: tuple[str, ...]
    functions: int
    triggers: int
    views: int


class SchemaSetupFailed(RuntimeError):
    """One or more tables could not be created or dropped; every other table
    was still attempted, so the failures are all named at once."""

    def __init__(self, failures: tuple[TableFailure, ...], attempted: int) -> None:
        names = ", ".join(failure.table for failure in failures)
        super().__init__(
            f"{len(failures)} of {attempted} table(s) could not be created: {names}"
        )
        self.failures = failures


class SetupLockTimeout(RuntimeError):
    """Another setup of the same schema held the setup lock for longer than
    ``SETUP_LOCK_WAIT_SECONDS``; the message names the session holding it."""


#: SQLSTATE lock_not_available: the setup lock wait ran out.
_LOCK_NOT_AVAILABLE = "55P03"

#: The setup lock's key text: one lock per schema (advisory_key_sql scopes the
#: id to the session's current schema).
_SETUP_KEY = advisory_key_text("hyper.setup")

#: Who holds a schema's setup lock. pg_locks splits a bigint advisory key
#: into its two 32-bit halves (classid high, objid low, objsubid 1), as
#: unsigned oids; the key is a signed bigint, so the halves are compared,
#: never the key rebuilt.
_HOLDERS_SQL = (
    f"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) "
    "SELECT a.pid, a.application_name, a.client_addr::text AS client, "
    "a.backend_start::text AS since FROM pg_locks l "
    "JOIN pg_stat_activity a ON a.pid = l.pid, k "
    "WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
    "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "AND l.classid = ((k.v >> 32) & 4294967295)::oid "
    "AND l.objid = (k.v & 4294967295)::oid "
    "AND a.pid <> pg_backend_pid()"
)


#: The application_name every setup-lock session carries, before its token.
SETUP_LOCK_APPLICATION = "hyper-setup-lock"


@contextlib.asynccontextmanager
async def _setup_lock(db: Database) -> AsyncIterator[None]:
    """Hold the schema's setup lock for the duration of a setup.

    Two setups of one schema at once (two deploy hosts, a rolling restart)
    used to interleave: one's repair met the other's half-created tables, and
    the second's DDL queued behind the first's at every table. The lock is a
    transaction-level advisory lock in a transaction of its own, on a
    connection of its own opened on the same locator so it resolves the same
    schema, held open until the setup ends.
    It does not make the setup one transaction: each table is still created
    and repaired in its own short one, so a live database's writers wait on
    one table at a time as before. A second setup waits at most
    ``SETUP_LOCK_WAIT_SECONDS`` for the first and then runs, finding the work
    done; past the bound it is refused, naming the session holding it.
    """
    holder = Database(
        own_session_url(db.url, SETUP_LOCK_APPLICATION),
        search_path=db.search_path,
        min_size=1,
        max_size=2,
    )
    await holder.connect()
    try:
        wait = get_setting("SETUP_LOCK_WAIT_SECONDS")
        waited: DatabaseError | None = None
        # ONE transaction on the holder, open for the whole setup, and the
        # lock a transaction-level advisory lock inside it: a transaction is
        # one pinned session from BEGIN to COMMIT, so the lock and its release
        # are on the same session by construction, and COMMIT (or the rollback
        # an exception brings) releases it however the setup ends. A session
        # lock released by a later statement could land on another of the
        # pool's sessions and miss. The holder's pins are its own
        # (keyed by the Database), so the setup's statements on ``db`` never
        # run inside this transaction.
        async with holder.transaction():
            await holder.execute(f"SET LOCAL lock_timeout = '{int(wait)}s'")
            try:
                await holder.execute(
                    f"SELECT pg_advisory_xact_lock({advisory_key_sql('$1')})",
                    _SETUP_KEY,
                )
            except DatabaseError as exc:
                if exc.sqlstate != _LOCK_NOT_AVAILABLE:
                    raise
                waited = exc
            if waited is None:
                yield
        if waited is not None:
            # Asked on the setup's own connection: the holder's transaction
            # ended with the refused wait.
            rows = await db.query(_HOLDERS_SQL, _SETUP_KEY)
            named = ", ".join(
                f"pid {r['pid']} ({r['application_name'] or 'no name'}, "
                f"{r['client'] or 'local'}, since {r['since']})"
                for r in rows
            )
            raise SetupLockTimeout(
                f"another setup of this schema held its lock for {wait}s "
                f"(SETUP_LOCK_WAIT_SECONDS): {named or 'its session has since ended'}"
            ) from waited
    finally:
        await holder.disconnect()


def _failure(table: str, exc: Exception) -> TableFailure:
    # dynamic-attr: ``__notes__`` is CPython's optional exception-note list — it exists only once add_note() has been called, and there is no non-reflective way to ask
    notes = getattr(exc, "__notes__", ())
    return TableFailure(
        table=table,
        error="\n".join((str(exc), *notes)),
        sqlstate=exc.sqlstate if isinstance(exc, DatabaseError) else "",
    )


async def setup_schema(
    models: Sequence[type[Model]], *, db: Database, drop: bool = False
) -> SchemaSetupReport:
    """Bring ``db``'s current schema to ``models``: what ``hyper setup`` does.

    Setups of one schema run one at a time (:func:`_setup_lock`). Raises
    :class:`SchemaSetupFailed` naming every table that could not be created
    (or dropped), after attempting the rest; :class:`SetupLockTimeout` when
    another setup held the schema past ``SETUP_LOCK_WAIT_SECONDS``. A repair
    that only an operator can decide raises ``SchemaRepairRefused``, and one
    that waited out its lock bound ``DdlLockTimeout``, as ``hyper setup``
    reports them.
    """
    async with _setup_lock(db):
        return await _setup_schema_locked(models, db=db, drop=drop)


async def _setup_schema_locked(
    models: Sequence[type[Model]], *, db: Database, drop: bool
) -> SchemaSetupReport:
    ordered = [m for m in _sort_by_dependencies(list(models)) if m._meta.table]

    # Every extension goes through create_extension, which installs it in the
    # search path's last schema, where every session of a shared database sees
    # it. pgvector and pg_trgm are best effort (an index needing them fails by
    # name if they are absent); a constraint's extension is not: the model's
    # DDL issues the same statement, and a table whose constraint cannot exist
    # must fail by name rather than be created without it.
    if any(m._meta.vector_columns for m in ordered) or any(
        idx.using in ("hnsw", "ivfflat") or any("vector" in op for op in idx.opclasses)
        for m in ordered
        for idx in m._meta.indexes
    ):
        with contextlib.suppress(DatabaseError, RuntimeError):
            await create_extension(db, "vector")
    if any(
        "trgm" in op for m in ordered for idx in m._meta.indexes for op in idx.opclasses
    ):
        with contextlib.suppress(DatabaseError, RuntimeError):
            await create_extension(db, "pg_trgm")
    constraint_extensions: list[str] = []
    for m in ordered:
        constraint_extensions.extend(
            e for e in model_required_extensions(m) if e not in constraint_extensions
        )
    for extension in constraint_extensions:
        await create_extension(db, extension)

    failures: list[TableFailure] = []
    if drop:
        # Every table is dropped before any is created, dependents first
        # (drop_order): dropping a referenced table while something still
        # writes a row that references it deadlocks with that writer.
        for model_cls in drop_order(ordered):
            logger.info("  Dropping {table}...", table=model_cls._meta.table)
            try:
                await drop_table_for_model(model_cls, db=db)
            except (DatabaseError, RuntimeError) as exc:
                failures.append(_failure(model_cls._meta.table, exc))
                logger.error(
                    "  {table} could not be dropped: {error}",
                    table=model_cls._meta.table,
                    error=failures[-1].error,
                )
    # The tables missing are created whole; those an older release created
    # are repaired to their models BEFORE their indexes and triggers are
    # asked for, since those may be over a column the repair adds
    # (provision_tables names the phases). A table whose drop failed is not
    # provisioned: it is already named.
    dropped_failed = {failure.table for failure in failures}
    refused = await provision_tables(
        db, [m for m in ordered if m._meta.table not in dropped_failed], keep_going=True
    )
    for refusal in refused:
        failures.append(_failure(refusal.table, refusal.error))
        logger.error(
            "  {table} FAILED: {error}", table=refusal.table, error=failures[-1].error
        )
    if failures:
        raise SchemaSetupFailed(tuple(failures), len(ordered))

    declared = model_schema_objects(ordered)
    if declared.functions or declared.trigger_tables or declared.views:
        await create_schema_objects(ordered, db=db)
    return SchemaSetupReport(
        tables=tuple(m._meta.table for m in ordered),
        functions=len(declared.functions),
        triggers=len(declared.triggers),
        views=len(declared.views),
    )


__all__ = [
    "SchemaSetupFailed",
    "SchemaSetupReport",
    "SetupLockTimeout",
    "TableFailure",
    "setup_schema",
]
