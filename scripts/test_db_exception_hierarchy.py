# hyper-test: db_isolated
"""The driver's typed error hierarchy is a REAL hierarchy.

``hyperdjango.db.pgzig_connection`` publishes the PEP 249 error classes the
whole codebase catches. Every specific class must be a subclass of the local
``DatabaseError``, or ``except DatabaseError`` — which is what framework code,
application code and the DB-API contract all write — catches nothing at all
while looking like it catches everything.

What is pinned here:

  1. The full subclass matrix: ``Error`` at the root, ``InterfaceError`` beside
     ``DatabaseError``, and every other class under ``DatabaseError``. Including
     the NEGATIVE edges, since a hierarchy that catches too much is the other
     failure (``OperationalError`` must not be an ``IntegrityError``, and
     ``InterfaceError`` must not be a ``DatabaseError``).
  2. The Django side holds: the backend's DB-API module
     (``hyperdjango.db.dbapi``, the wrapper's ``Database``) publishes these
     same classes, so Django's ``DatabaseErrorWrapper`` — which looks each of
     its own classes up BY NAME on that module — re-raises every driver error
     as the Django class it belongs to, with the driver error as its cause.
  3. The hierarchy is standalone: each class has exactly one base, its
     DB-API parent, and nothing outside this module (other than ``Exception``)
     appears in any MRO.
  4. The behaviour that motivates all of it: a real unique violation raised by
     the driver is caught by ``except DatabaseError``, and a real duplicate
     table by ``except DatabaseError`` too — while ``create_table_for_model``
     stays idempotent against a table that already exists.

Run: uv run hyper-test db_exception_hierarchy
"""

import asyncio
from dataclasses import dataclass
from types import ModuleType

import django
from django.conf import settings
from django.db import utils as django_db
from django.db.utils import DatabaseErrorWrapper

from hyperdjango.db import dbapi
from hyperdjango.db import pgzig_connection as pg
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

settings.configure(INSTALLED_APPS=[], DATABASES={})
django.setup()

DB_URL = isolated_database_url()
TABLE = "db_exception_hierarchy_probe"


def test_matrix() -> None:

    print("\n── Subclass matrix ──")
    under_database = (
        pg.OperationalError,
        pg.ProgrammingError,
        pg.IntegrityError,
        pg.InternalError,
        pg.NotSupportedError,
        pg.DataError,
        pg.DuplicateDatabase,
        pg.DuplicateTable,
        pg.InvalidParameterValue,
    )
    for cls in under_database:
        check(
            f"{cls.__name__} is a DatabaseError",
            issubclass(cls, pg.DatabaseError),
            str(cls.__mro__),
        )
        check(f"{cls.__name__} is an Error", issubclass(cls, pg.Error))

    check("DatabaseError is an Error", issubclass(pg.DatabaseError, pg.Error))
    check("InterfaceError is an Error", issubclass(pg.InterfaceError, pg.Error))
    check(
        "InterfaceError is NOT a DatabaseError",
        not issubclass(pg.InterfaceError, pg.DatabaseError),
    )
    check(
        "DuplicateTable is a ProgrammingError",
        issubclass(pg.DuplicateTable, pg.ProgrammingError),
    )
    check(
        "DuplicateDatabase is a ProgrammingError",
        issubclass(pg.DuplicateDatabase, pg.ProgrammingError),
    )
    check(
        "InvalidParameterValue is a DataError",
        issubclass(pg.InvalidParameterValue, pg.DataError),
    )

    print("\n── The hierarchy does not over-catch ──")
    disjoint = (
        (pg.OperationalError, pg.IntegrityError),
        (pg.IntegrityError, pg.ProgrammingError),
        (pg.DataError, pg.OperationalError),
        (pg.NotSupportedError, pg.InternalError),
        (pg.DatabaseError, pg.OperationalError),
    )
    for cls, other in disjoint:
        check(
            f"{cls.__name__} is not a {other.__name__}",
            not issubclass(cls, other),
        )


@dataclass(slots=True)
class _WrapperStandIn:
    """The two attributes Django's DatabaseErrorWrapper reads off a backend."""

    Database: ModuleType
    errors_occurred: bool = False


def test_django_side() -> None:
    print("\n── Django's DatabaseErrorWrapper maps every class by name ──")
    expected = (
        (pg.Error, django_db.Error),
        (pg.InterfaceError, django_db.InterfaceError),
        (pg.DatabaseError, django_db.DatabaseError),
        (pg.OperationalError, django_db.OperationalError),
        (pg.TransactionRollback, django_db.OperationalError),
        (pg.ProgrammingError, django_db.ProgrammingError),
        (pg.DuplicateTable, django_db.ProgrammingError),
        (pg.DuplicateDatabase, django_db.ProgrammingError),
        (pg.IntegrityError, django_db.IntegrityError),
        (pg.InternalError, django_db.InternalError),
        (pg.NotSupportedError, django_db.NotSupportedError),
        (pg.DataError, django_db.DataError),
        (pg.InvalidParameterValue, django_db.DataError),
    )
    for local, django_cls in expected:
        check(
            f"dbapi.{local.__name__} is the driver's class",
            dbapi.__dict__.get(local.__name__) is local,
        )
        stand_in = _WrapperStandIn(Database=dbapi)
        raised = local("boom", sqlstate="XX000")
        caught: BaseException | None = None
        try:
            with DatabaseErrorWrapper(stand_in):
                raise raised
        except django_db.Error as exc:
            caught = exc
        check(
            f"{local.__name__} re-raises as django.db.{django_cls.__name__}",
            type(caught) is django_cls,
            type(caught).__name__,
        )
        check(
            f"{local.__name__}: the driver error is the cause",
            caught is not None and caught.__cause__ is raised,
        )
        check(
            f"{local.__name__}: the cause keeps its SQLSTATE",
            caught is not None and caught.__cause__.sqlstate == "XX000",
        )
    check(
        "dbapi.Binary gives bytes the literal writer quotes as bytea",
        pg._pg_quote_literal(dbapi.Binary(memoryview(b"\x00\xff")))
        == "'\\x00ff'::bytea",
    )


def test_mro_shape() -> None:
    print("\n── Standalone: one base each, nothing foreign in any MRO ──")
    check("Error's only base is Exception", pg.Error.__bases__ == (Exception,))
    local_base = {
        pg.InterfaceError: pg.Error,
        pg.DatabaseError: pg.Error,
        pg.OperationalError: pg.DatabaseError,
        pg.ProgrammingError: pg.DatabaseError,
        pg.IntegrityError: pg.DatabaseError,
        pg.InternalError: pg.DatabaseError,
        pg.NotSupportedError: pg.DatabaseError,
        pg.DataError: pg.DatabaseError,
        pg.DuplicateTable: pg.ProgrammingError,
        pg.DuplicateDatabase: pg.ProgrammingError,
        pg.InvalidParameterValue: pg.DataError,
        pg.TransactionRollback: pg.OperationalError,
    }
    for cls, base in local_base.items():
        check(
            f"{cls.__name__}'s one base is {base.__name__}",
            cls.__bases__ == (base,),
            str(cls.__bases__),
        )
        foreign = [
            k
            for k in cls.__mro__
            if k.__module__ != pg.__name__
            and k not in (Exception, BaseException, object)
        ]
        check(f"{cls.__name__}'s MRO is the driver's own", not foreign, str(foreign))


async def run_db_tests() -> None:
    from hyperdjango.database import Database

    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        print("\n── A real driver error is caught by `except DatabaseError` ──")
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.execute(f"CREATE TABLE {TABLE} (id INT PRIMARY KEY)")
        await db.execute(f"INSERT INTO {TABLE} (id) VALUES (1)")

        caught: Exception | None = None
        try:
            await db.execute(f"INSERT INTO {TABLE} (id) VALUES (1)")
        except pg.DatabaseError as exc:
            caught = exc
        check(
            "a unique violation is caught by `except DatabaseError`",
            caught is not None,
            "the duplicate INSERT escaped the DatabaseError handler",
        )
        check(
            "and it is typed as an IntegrityError",
            isinstance(caught, pg.IntegrityError),
            type(caught).__name__,
        )

        caught = None
        try:
            await db.execute(f"CREATE TABLE {TABLE} (id INT PRIMARY KEY)")
        except pg.DatabaseError as exc:
            caught = exc
        check(
            "a duplicate table is caught by `except DatabaseError`",
            caught is not None,
            "the duplicate CREATE escaped the DatabaseError handler",
        )
        check(
            "and it is typed under ProgrammingError",
            isinstance(caught, pg.ProgrammingError),
            type(caught).__name__,
        )

        print("\n── create_table_for_model stays idempotent ──")
        from hyperdjango.models import Field, Model, create_table_for_model

        class Probe(Model):
            class Meta:
                table = TABLE + "_model"

            id: int = Field(primary_key=True, auto=True)
            name: str = Field(max_length=40, default="")

        await db.execute(f"DROP TABLE IF EXISTS {Probe._meta.table} CASCADE")
        await create_table_for_model(Probe, db=db)
        second: Exception | None = None
        try:
            await create_table_for_model(Probe, db=db)
        except Exception as exc:
            second = exc
        check(
            "creating the same table twice is a no-op",
            second is None,
            f"{type(second).__name__}: {second}",
        )
        await db.execute(f"DROP TABLE IF EXISTS {Probe._meta.table} CASCADE")
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()


def main() -> bool:
    test_matrix()
    test_django_side()
    test_mro_shape()
    asyncio.run(run_db_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
