"""What ``hyper setup`` would change in a schema's declared functions,
triggers and views, found without changing anything.

The doctor's ``database/schema_objects`` check reads it. Each object's own
guarded statement (``hyperdjango.schema_objects``) is run in a transaction
that is rolled back, and the object's catalog rows are asked whether that
transaction wrote them. It is the comparison setup makes, so the two cannot
disagree.
"""

from __future__ import annotations

from dataclasses import dataclass

from hyperdjango.database import get_db
from hyperdjango.db import DatabaseError
from hyperdjango.models import model_schema_objects, stale_application_triggers
from hyperdjango.sqlident import qi

#: SQLSTATE lock_not_available: a probe that waited its lock_timeout.
_LOCK_NOT_AVAILABLE = "55P03"

#: How long a drift probe waits for a lock before reporting it could not look.
_PROBE_LOCK_TIMEOUT = "2s"


@dataclass(frozen=True, slots=True)
class SchemaObjectDrift:
    """One declared function, trigger or view whose live object is not as
    declared (or an application trigger no longer declared), as the doctor
    reports it."""

    kind: str
    name: str
    detail: str

    def describe(self) -> str:
        return f"{self.kind} {self.name}: {self.detail}"


class _ProbeRolledBack(Exception):
    """Raised inside a drift probe's transaction to roll back what the probe
    did, carrying whether it changed the object."""

    def __init__(self, changed: bool) -> None:
        super().__init__("probe rolled back")
        self.changed = changed


#: Whether the current transaction wrote the catalog rows of one object: its
#: own row (pg_proc / pg_trigger / pg_class and pg_rewrite) or its comment.
_WRITTEN_FUNCTION = (
    "SELECT EXISTS (SELECT 1 FROM pg_proc p WHERE p.pronamespace = "
    "current_schema()::regnamespace AND p.proname = $1 "
    "AND p.xmin = pg_current_xact_id()::xid) "
    "OR EXISTS (SELECT 1 FROM pg_description d JOIN pg_proc p ON p.oid = d.objoid "
    "WHERE d.classoid = 'pg_proc'::regclass AND p.pronamespace = "
    "current_schema()::regnamespace AND p.proname = $1 "
    "AND d.xmin = pg_current_xact_id()::xid)"
)
_COUNT_FUNCTIONS = (
    "SELECT count(*) FROM pg_proc WHERE pronamespace = "
    "current_schema()::regnamespace AND proname = $1"
)
_WRITTEN_TRIGGER = (
    "SELECT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = to_regclass($1) "
    "AND t.tgname = $2 AND t.xmin = pg_current_xact_id()::xid) "
    "OR EXISTS (SELECT 1 FROM pg_description d JOIN pg_trigger t ON t.oid = d.objoid "
    "WHERE d.classoid = 'pg_trigger'::regclass AND t.tgrelid = to_regclass($1) "
    "AND t.tgname = $2 AND d.xmin = pg_current_xact_id()::xid)"
)
_WRITTEN_VIEW = (
    "SELECT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = to_regclass($1) "
    "AND c.xmin = pg_current_xact_id()::xid) "
    "OR EXISTS (SELECT 1 FROM pg_rewrite r WHERE r.ev_class = to_regclass($1) "
    "AND r.xmin = pg_current_xact_id()::xid) "
    "OR EXISTS (SELECT 1 FROM pg_description d WHERE d.objoid = to_regclass($1) "
    "AND d.classoid = 'pg_class'::regclass "
    "AND d.xmin = pg_current_xact_id()::xid)"
)


_EXISTS_FUNCTION = (
    "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = "
    "current_schema()::regnamespace AND proname = $1)"
)
_EXISTS_TRIGGER = (
    "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass($1) "
    "AND tgname = $2)"
)
_EXISTS_VIEW = "SELECT to_regclass($1) IS NOT NULL"


@dataclass(frozen=True, slots=True)
class _ProbeQueries:
    """How a probe asks about one kind of object: whether it exists, whether
    the probe's transaction wrote its catalog rows, and (functions) how many
    of the name there are, since a dropped past signature writes no row."""

    exists: str
    written: str
    count: str | None = None


_FUNCTION_PROBE = _ProbeQueries(_EXISTS_FUNCTION, _WRITTEN_FUNCTION, _COUNT_FUNCTIONS)
_TRIGGER_PROBE = _ProbeQueries(_EXISTS_TRIGGER, _WRITTEN_TRIGGER)
_VIEW_PROBE = _ProbeQueries(_EXISTS_VIEW, _WRITTEN_VIEW)


async def _probe(db, statement: str, queries: _ProbeQueries, *args: str) -> str | None:
    """Run ``statement`` in a transaction that is rolled back, and say what it
    would have done: None when it wrote none of the object's catalog rows,
    else ``missing`` or ``not as declared``. A probe that cannot get its lock
    in ``_PROBE_LOCK_TIMEOUT`` reports that rather than waiting."""
    if not await db.query_val(queries.exists, *args):
        return "missing"
    try:
        async with db.transaction():
            await db.execute(f"SET LOCAL lock_timeout = '{_PROBE_LOCK_TIMEOUT}'")
            before = (
                None
                if queries.count is None
                else await db.query_val(queries.count, *args)
            )
            await db.execute(statement)
            changed = bool(await db.query_val(queries.written, *args))
            if queries.count is not None:
                changed = changed or await db.query_val(queries.count, *args) != before
            raise _ProbeRolledBack(changed)
    except _ProbeRolledBack as outcome:
        return "not as declared" if outcome.changed else None
    except DatabaseError as exc:
        if exc.sqlstate == _LOCK_NOT_AVAILABLE:
            return f"not probed: a lock was not granted in {_PROBE_LOCK_TIMEOUT}"
        raise


async def schema_object_drift(models, *, db=None) -> tuple[SchemaObjectDrift, ...]:
    """Every declared function, trigger and view of ``models`` that is not as
    declared in the live schema, and every application trigger a table's
    model no longer declares: what ``hyper setup`` would change, found
    without changing it.

    Each object's own guarded statement is run inside a transaction that is
    rolled back, and the object's catalog rows are asked whether that
    transaction wrote them. It is the same comparison setup makes, so the
    two cannot disagree. A statement that would change an object takes its
    lock for the moment of the probe; one that cannot get it within
    ``_PROBE_LOCK_TIMEOUT`` is reported as not probed.
    """
    if db is None:
        db = get_db()
    declared = model_schema_objects(models)
    found: list[SchemaObjectDrift] = []
    for function in declared.functions:
        detail = await _probe(db, function.create_sql(), _FUNCTION_PROBE, function.name)
        if detail is not None:
            found.append(SchemaObjectDrift("function", function.identity(), detail))
    for table, name in await stale_application_triggers(db, declared):
        found.append(
            SchemaObjectDrift("trigger", f"{name} on {table}", "no longer declared")
        )
    for bound in declared.triggers:
        detail = await _probe(
            db,
            bound.create_sql(),
            _TRIGGER_PROBE,
            qi(bound.table),
            bound.trigger.name,
        )
        if detail is not None:
            found.append(
                SchemaObjectDrift(
                    "trigger", f"{bound.trigger.name} on {bound.table}", detail
                )
            )
    for view in declared.views:
        detail = await _probe(db, view.create_sql(), _VIEW_PROBE, qi(view.name))
        if detail is not None:
            found.append(SchemaObjectDrift("view", view.name, detail))
    return tuple(found)


__all__ = ["SchemaObjectDrift", "schema_object_drift"]
