"""The job engine's schema on a live database: install it, and say how it differs.

The schema is declared once, by the models (:mod:`hyperdjango.jobs.models`), and built
by the platform: :func:`install` is :func:`hyperdjango.schema_setup.setup_schema`
over :data:`~hyperdjango.jobs.models.MODELS` -- exactly what ``hyper setup --app
services.pyjobby.app:app`` does -- and nothing else. It creates what is
missing, repairs a table that is not its model's (what only an operator can
decide is refused by name), and brings every declared function, trigger and
view to its declaration. Running it again changes nothing.

:func:`status` reads what :func:`install` would change without changing
anything: the platform's own repair plans
(:meth:`hyperdjango.migrations.SchemaRepairer.plan_many`) and declared-object
drift (:func:`hyperdjango.schema_object_drift.schema_object_drift`), the same
comparisons ``hyper setup`` and ``hyper doctor`` make, so the three cannot
disagree. :func:`installed` is the cheap yes/no a readiness probe asks.

Everything here works in the CURRENT SCHEMA of the Database it is handed --
the schema ``search_path`` resolves unqualified names in -- so a database
holding several schemas (one per deployment, one per test file) is judged by
the schema this process actually uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, TypedDict

from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.models import model_schema_objects
from hyperdjango.urlsafe import redact_url_password

# Lazy: the client imports this module for SCHEMA_REMEDY alone, and an
# application that only enqueues never installs or inspects a schema.
lazy from hyperdjango.migrations import SchemaRepairer, TableRepairPlan
lazy from hyperdjango.schema_object_drift import SchemaObjectDrift, schema_object_drift
lazy from hyperdjango.schema_setup import SchemaSetupReport, setup_schema

from .db import jobs_database_url, open_database
from .models import MODELS

#: What every "the schema is not installed" message tells the operator to
#: run. One string, so every such message in the job engine names the same command.
SETUP_REMEDY: Final = (
    "run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup)"
)

#: What to do when the setup would refuse a change: rows that would not
#: convert, or would violate it, are the operator's to reconcile first.
REFUSED_REMEDY: Final = (
    "a change is refused: reconcile the rows it names by hand, then "
    "run: hyper jobs db setup"
)

#: The whole sentence a daemon or client prints when it meets a missing
#: object (:func:`is_schema_error`). Built from SETUP_REMEDY so the command is
#: still written once.
SCHEMA_REMEDY: Final = (
    f"The database schema is missing or out of date: {SETUP_REMEDY}, "
    f"then confirm with: hyper jobs doctor"
)

#: The SQLSTATEs PostgreSQL raises when the code addresses an object the
#: database does not have: undefined table, column, function and object, and
#: an invalid schema name. Every one of them means the same thing anywhere in
#: the job engine -- this database's schema is not the one the models declare -- and
#: none of them means the operator typed something wrong. Codes, not classes:
#: the platform driver raises one class per SQLSTATE CLASS (42 is
#: ProgrammingError, a syntax error as much as a missing table), so the code
#: is what says which.
SCHEMA_ERROR_SQLSTATES: Final[frozenset[str]] = frozenset(
    {"42P01", "42703", "42883", "42704", "3F000"}
)

_DECLARED = model_schema_objects(MODELS)

#: Every job engine table, in the order ``hyper setup`` creates them.
TABLES: Final[tuple[str, ...]] = tuple(model._meta.table for model in MODELS)

#: Every function the models declare, by name.
FUNCTIONS: Final[tuple[str, ...]] = tuple(f.name for f in _DECLARED.functions)

#: Every trigger the models declare, by name, in declaration order. Nothing
#: raises when one goes missing -- the platform just quietly stops recording
#: history or waking waiters -- so the doctor gives them a line of their own.
TRIGGERS: Final[tuple[str, ...]] = tuple(b.trigger.name for b in _DECLARED.triggers)

#: Whether every job engine table and every declared function exists in the
#: current schema: one catalog read, no drift probing.
_INSTALLED_SQL: Final = """
SELECT (SELECT count(*) FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = current_schema()
           AND c.relkind IN ('r', 'p')
           AND c.relname = ANY($1::text[])) = cardinality($1::text[])
   AND (SELECT count(DISTINCT p.proname) FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = current_schema()
           AND p.proname = ANY($2::text[])) = cardinality($2::text[])
"""


def describe_db_target(target: str | None) -> str:
    """Name a database URL for an operator-facing message, password withheld.

    A failure message has to say WHICH database could not be reached -- an
    operator running four deployments cannot act on "connection refused" --
    and it must do that without printing the password the URL carries,
    whether as userinfo or as a libpq ``password=`` keyword (the platform's
    one masker, ``hyperdjango.urlsafe.redact_url_password``; splitting at the
    last ``@`` printed a keyword-form password whole).
    """
    if not target:
        return "the platform's database (none configured)"
    return redact_url_password(target)


def is_schema_error(e: BaseException) -> bool:
    """Whether ``e`` is a database error that means "this schema is missing
    an object the code addresses" (see :data:`SCHEMA_ERROR_SQLSTATES`)."""
    return isinstance(e, DatabaseError) and e.sqlstate in SCHEMA_ERROR_SQLSTATES


def schema_error_hint(e: BaseException) -> str | None:
    """``SCHEMA_REMEDY`` when ``e`` is a missing-object error, else None.

    So a caller can append the remedy to its own message without
    reimplementing the classification -- the retry loops in particular log
    the same line for a network blip and for a database that has no schema,
    and only the second one has an answer.
    """
    return SCHEMA_REMEDY if is_schema_error(e) else None


@dataclass(frozen=True, slots=True)
class TableDrift:
    """One job engine table that exists but is not its model's: every change the
    repair would make, one phrase each, and whether any of them is one only
    an operator can decide."""

    table: str
    changes: tuple[str, ...]
    refused: bool


class TableDriftJSON(TypedDict, closed=True):
    table: str
    changes: list[str]
    refused: bool


class SchemaStatusJSON(TypedDict, closed=True):
    complete: bool
    missing_tables: list[str]
    table_drift: list[TableDriftJSON]
    object_drift: list[str]


@dataclass(frozen=True, slots=True)
class SchemaStatus:
    """How the current schema differs from the models: what :func:`install`
    would change, found without changing anything."""

    #: Job engine tables the schema does not have at all.
    missing_tables: tuple[str, ...]
    #: Tables that exist but whose repair plan has drift or refusals.
    table_drift: tuple[TableDrift, ...]
    #: Declared functions, triggers and views not as declared (or missing).
    object_drift: tuple[SchemaObjectDrift, ...]

    @property
    def complete(self) -> bool:
        """The schema is exactly what the models declare."""
        return not (self.missing_tables or self.table_drift or self.object_drift)

    @property
    def absent(self) -> bool:
        """No job engine table exists: nothing was ever installed here."""
        return len(self.missing_tables) == len(TABLES)

    @property
    def refused(self) -> bool:
        """Some difference is one :func:`install` will not decide: rows that
        would not convert or would violate a change. An operator must."""
        return any(drift.refused for drift in self.table_drift)

    @property
    def remedy(self) -> str:
        """What to do about it: the setup command, unless a change is one it
        refuses -- prescribing a command that will refuse sends the operator
        around a loop."""
        return REFUSED_REMEDY if self.refused else SETUP_REMEDY

    @property
    def trigger_drift(self) -> tuple[SchemaObjectDrift, ...]:
        return tuple(d for d in self.object_drift if d.kind == "trigger")

    def problems(self, *, triggers: bool = True) -> tuple[str, ...]:
        """Every difference, one line each: missing tables, then each table's
        changes, then declared objects (triggers left out when asked, for the
        doctor, which reports them on a line of their own)."""
        return (
            *(f"table {table}: missing" for table in self.missing_tables),
            *(
                f"table {drift.table}: {change}"
                for drift in self.table_drift
                for change in drift.changes
            ),
            *(
                drift.describe()
                for drift in self.object_drift
                if triggers or drift.kind != "trigger"
            ),
        )

    def to_json(self) -> SchemaStatusJSON:
        return SchemaStatusJSON(
            complete=self.complete,
            missing_tables=list(self.missing_tables),
            table_drift=[
                TableDriftJSON(
                    table=drift.table,
                    changes=list(drift.changes),
                    refused=drift.refused,
                )
                for drift in self.table_drift
            ],
            object_drift=[drift.describe() for drift in self.object_drift],
        )


async def install(db: Database) -> SchemaSetupReport:
    """Bring the current schema to the models: what ``hyper setup`` does.

    Raises what :func:`~hyperdjango.schema_setup.setup_schema` raises:
    ``SchemaSetupFailed`` naming every table that could not be created,
    ``SchemaRepairRefused`` naming every change only an operator can decide.
    """
    return await setup_schema(MODELS, db=db)


def _changes(plan: TableRepairPlan) -> tuple[str, ...]:
    """Every change the repair would make to one table, one phrase each
    (``describe()`` names each missing index)."""
    return tuple(plan.describe())


async def status(db: Database) -> SchemaStatus:
    """How the current schema differs from the models, read-only."""
    plans = await SchemaRepairer.plan_many(db, list(MODELS))
    return SchemaStatus(
        missing_tables=tuple(plan.table for plan in plans if not plan.exists),
        table_drift=tuple(
            TableDrift(
                table=plan.table,
                changes=_changes(plan),
                refused=bool(plan.refusals),
            )
            for plan in plans
            if plan.exists and plan.has_drift
        ),
        object_drift=await schema_object_drift(MODELS, db=db),
    )


async def installed(db: Database) -> bool:
    """Every job engine table and every declared function exists in the current
    schema. One catalog query and no drift probing: the readiness question,
    asked on every probe. Whether the schema is exactly as declared is
    :func:`status`'s (and ``hyper jobs doctor``'s) to say."""
    return bool(await db.query_val(_INSTALLED_SQL, list(TABLES), list(FUNCTIONS)))


async def preflight_problem(url: str | None = None) -> str | None:
    """Connect once and check the schema is there. Returns the operator-facing
    problem, or None when the database is usable.

    THE STARTUP QUESTION EVERY DAEMON HAS TO ASK, asked in one place. ``hyper jobs worker``
    asks it before forking any worker, ``hyper jobs monitor`` before its sweep loop and
    ``hyper jobs scheduler`` before its poll loop, and all three fail the same way
    without it: against a database with no schema (or none reachable) the
    process comes up healthy and then fails the same operation forever, from
    inside a retry loop, while every health check sees a live daemon.

    So the daemon asks ONCE, at startup, where the answer can still be an exit
    code. The loops' own resilience is deliberately unchanged -- a database
    that goes away mid-run is transient and must be retried, not exited on.

    ``url`` is the database the daemon is about to run against; None is the
    jobs database (``db.jobs_database_url()``). ``describe_db_target`` names
    it in the message without printing the password it carries.
    """
    target = url if url is not None else jobs_database_url()
    described = describe_db_target(target)
    try:
        database = await open_database(target, min_size=1)
    # blind-except: the preflight's whole job is to turn ANY failure to reach the database (refused, unresolvable host, malformed URL, authentication) into the operator-facing problem string and an exit code, never a traceback.
    except Exception as e:
        hint = schema_error_hint(e)
        return f"Cannot connect to the database at {described}: {e}" + (
            f" {hint}" if hint else ""
        )
    try:
        if not await installed(database):
            return (
                f"The jobs schema is not installed in the database at "
                f"{described}: {SCHEMA_REMEDY}"
            )
    # blind-except: as above -- a database that connects but cannot answer is reported as the problem it is, never a traceback.
    except Exception as e:
        hint = schema_error_hint(e)
        return f"Cannot query the database at {described}: {e}" + (
            f" {hint}" if hint else ""
        )
    finally:
        await database.disconnect()
    return None


__all__ = [
    "FUNCTIONS",
    "REFUSED_REMEDY",
    "SCHEMA_ERROR_SQLSTATES",
    "SCHEMA_REMEDY",
    "SETUP_REMEDY",
    "TABLES",
    "TRIGGERS",
    "SchemaStatus",
    "SchemaStatusJSON",
    "TableDrift",
    "TableDriftJSON",
    "install",
    "installed",
    "is_schema_error",
    "preflight_problem",
    "schema_error_hint",
    "status",
]
