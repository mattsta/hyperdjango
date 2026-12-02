"""Shared machinery for the tests that exercise schema INSTALLATION itself.

Not a test module (pytest collects `test_*.py` only). It lives apart from
pyjobby_tests/conftest.py because everything here is about schemas the
per-file fixture cannot provide: the file's schema is rebuilt from the
models whenever they change, which is precisely the operation these tests
need to observe from the outside -- installing into a schema that is empty,
or damaging one on purpose.

Two things are shared, by the files that need them (test_schema.py,
test_cli_doctor.py, test_cli_errors.py, test_entry_points.py,
test_monitor.py, ops/test_doctor_schema.py):

* the catalog snapshot, so "the same schema" means the same thing
  everywhere it is asserted -- the platform's
  (``hyperdjango.testkit.catalog``), the one ``hyper setup`` is held to;
* a throwaway-SCHEMA factory, because damaging a schema cannot be done to the
  one every other test in the file is using.

A scratch install is a SCHEMA in the file's own database, not a database.
Every pyjobby statement resolves through the connection's search path and
every catalogue read pyjobby and the platform make is scoped to
``current_schema()`` (the install, its repair plans, the drift probes,
doctor), so a schema is a
complete, independent pyjobby install -- and it is the unit the test runner
already isolates files by. A test never CREATEs or DROPs a database: the
runner leases databases, and a test's own CREATE DATABASE would queue behind
the run's provisioning batch and force a checkpoint on DROP. The schemas are
dropped at teardown; one a killed test leaks is dropped with every other
schema when the runner next resets the leased database. What a schema does
not separate is what is database-wide by nature -- NOTIFY channels, advisory
locks outside ``locked_key``, ``pg_stat_activity`` -- and no installation
test depends on those.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from types import TracebackType

from hyperdjango.conf import search_path_url, split_search_path
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs import schema as pjschema
from hyperdjango.testkit.catalog import snapshot as catalog_snapshot

#: How long a teardown DROP SCHEMA waits for a lock before giving up on that
#: schema (it is then the runner's to drop at the next reset). Bounded so a
#: daemon a test failed to stop cannot hang the teardown.
_DROP_LOCK_TIMEOUT = "10s"


async def catalog(database: Database) -> tuple[str, ...]:
    """Every catalog object in the connection's current schema, comments
    included, as sorted comparable text with that schema's name taken out,
    so two installs in two schemas compare equal when their shapes are
    equal."""
    return (await catalog_snapshot(database)).lines


def schema_url(database_url: str, schema: str) -> str:
    """``database_url`` resolving in ``schema``: the schema replaces the first
    entry of the URL's search path (the file's own schema); the entries after
    it (``public``, where the run installs its extensions) are kept."""
    path = split_search_path(database_url).search_path
    rest = [entry for entry in path.split(",")[1:] if entry] if path else []
    return search_path_url(database_url, ",".join([schema, *rest]))


@dataclass(frozen=True, slots=True)
class ScratchSchema:
    """One throwaway pyjobby install: its schema and the URL that resolves in
    it (what a Database, a daemon's ``--database`` or a
    ``hyper jobs --database`` is given)."""

    schema: str
    url: str


@dataclass(slots=True)
class ScratchSchemas:
    """Factory for throwaway schemas in the file's database, all dropped
    together at teardown.

    Use it as an async context manager, or call :meth:`close` yourself::

        async with ScratchSchemas(database_url) as scratch:
            fresh = await scratch.create()               # installed
            empty = await scratch.create(install=False)  # no schema objects
            db = await scratch.open(fresh)               # disconnected at close
    """

    database_url: str
    prefix: str = "pj_scratch"
    _admin: Database | None = None
    _created: list[str] = field(default_factory=list)
    _opened: list[Database] = field(default_factory=list)

    async def _admin_database(self) -> Database:
        if self._admin is None:
            self._admin = await pjdb.open_database(
                self.database_url, min_size=1, max_size=2
            )
        return self._admin

    async def create(self, *, install: bool = True) -> ScratchSchema:
        """A new, empty schema; ``install`` builds the models' schema in it
        (what a new deployment gets)."""
        admin = await self._admin_database()
        name = f"{self.prefix}_{secrets.token_hex(6)}"
        await admin.execute(f'CREATE SCHEMA "{name}"')
        self._created.append(name)
        scratch = ScratchSchema(schema=name, url=schema_url(self.database_url, name))
        if install:
            installer = await pjdb.open_database(scratch.url, min_size=1, max_size=2)
            try:
                await pjschema.install(installer)
            finally:
                await installer.disconnect()
        return scratch

    async def open(self, scratch: ScratchSchema, *, max_size: int = 2) -> Database:
        """A connected Database resolving in ``scratch``; disconnected by
        :meth:`close` (disconnecting it earlier is fine)."""
        database = await pjdb.open_database(scratch.url, min_size=1, max_size=max_size)
        self._opened.append(database)
        return database

    async def close(self) -> None:
        """Disconnect every Database :meth:`open` handed out, then drop every
        schema :meth:`create` made."""
        for database in self._opened:
            await database.disconnect()
        self._opened.clear()
        if self._admin is None:
            return
        for name in self._created:
            # Best effort, bounded: a schema that cannot be dropped here is
            # dropped at the runner's next reset of this database, so a leak
            # must not fail a test that otherwise passed.
            try:
                async with self._admin.transaction():
                    await self._admin.execute(
                        f"SET LOCAL lock_timeout = '{_DROP_LOCK_TIMEOUT}'"
                    )
                    await self._admin.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
            except DatabaseError:
                continue
        self._created.clear()
        await self._admin.disconnect()
        self._admin = None

    async def __aenter__(self) -> ScratchSchemas:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
