"""The admin's optional features say "no" only for the errors that mean "no".

# hyper-test: unit

Run: uv run hyper-test admin_optional_probes_narrow

What was wrong
--------------
Every optional admin feature wrapped its database work in ``except Exception``:

* The FK / M2M label-column probes (changelist FK labels, inline FK labels, the
  edit-form FK select, the M2M widget) tried ``SELECT <candidate> FROM <table>``
  for each candidate and treated ANY failure as "this column does not exist".
  A connection blip during the first render therefore fell through every
  candidate to the ``id`` fallback — and three of the four sites then CACHED
  that answer for the life of the process, so every later render showed bare
  ids with the database perfectly healthy again.
* The dashboard's recent activity and an object's history read an outage as
  "no activity" / "no history" — telling an operator that nothing was ever
  changed.

What this proves
----------------
With a stand-in database raising the real PostgreSQL message and SQLSTATE for
each kind of failure (classified by the same ``_classify_pg_error`` the driver
uses, from the native ``DbError`` it raises): an
undefined column (and, for the text-label probe, a non-text column) moves the
probe to the next candidate and its answer is cached; an outage propagates and
nothing is cached, and the next render with the database back picks — and
caches — the right column; a candidate passed over for having no rows is used
for that render but not cached. (The admin no longer builds
search indexes itself — a model declares them in ``Meta.indexes``.) Recent activity
is empty for a table that has not been provisioned (and issues no DDL), and
raises on an outage; object history likewise.

Peak RSS: under 60 MB — no database; a stand-in answers every statement.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import DbError

from hyperdjango.admin import HyperAdmin, _object_history, _recent_activity
from hyperdjango.admin.probes import probe_label_column
from hyperdjango.app import HyperApp
from hyperdjango.db.pgzig_connection import DatabaseError, _classify_pg_error
from hyperdjango.testkit import check, finish, run_main

OUTAGE = "Database connection unavailable"
CANDIDATES = ("name", "username", "title")

type _Row = dict[str, str | int | None]


# The SQLSTATE PostgreSQL (or, for the outage, the driver) attaches to each
# message the stand-in raises, by the message's opening words.
_SQLSTATE_BY_PREFIX = (
    (OUTAGE, "08003"),
    ('relation "', "42P01"),
    ('column "', "42703"),
    ("invalid input syntax for type", "22P02"),
    ("functions in index expression", "42P17"),
    ("permission denied", "42501"),
)


def _pg(msg: str) -> DatabaseError:
    """The typed error the driver raises for this PostgreSQL message."""
    code = next(c for prefix, c in _SQLSTATE_BY_PREFIX if msg.startswith(prefix))
    native = DbError(msg)
    native.sqlstate = code
    native.constraint_name = ""
    native.server_message = msg
    return _classify_pg_error(native)


@dataclass(slots=True)
class _Db:
    """A stand-in database: one table whose columns and rows the test names.

    ``int_columns`` are columns whose ``!= ''`` comparison fails the way a
    non-text column does. ``fail_with`` makes every statement raise.
    """

    columns: frozenset[str]
    rows: list[_Row] = field(default_factory=list)
    int_columns: frozenset[str] = frozenset()
    fail_with: str | None = None
    fail_on: dict[str, str] = field(default_factory=dict)
    statements: list[str] = field(default_factory=list)

    def _check(self, sql: str) -> None:
        self.statements.append(sql)
        if self.fail_with is not None:
            raise _pg(self.fail_with)
        for fragment, msg in self.fail_on.items():
            if fragment in sql:
                raise _pg(msg)
        match = re.match(r"SELECT (\w+) FROM \w+", sql)
        if match is not None and match.group(1) not in self.columns:
            raise _pg(f'column "{match.group(1)}" does not exist')
        if match is not None and match.group(1) in self.int_columns and "!= ''" in sql:
            raise _pg('invalid input syntax for type integer: ""')

    async def query_one(self, sql: str) -> _Row | None:
        self._check(sql)
        return self.rows[0] if self.rows else None

    async def query(self, sql: str, *args: int | str) -> list[_Row]:
        self._check(sql)
        return self.rows

    async def query_val(self, sql: str) -> bool:
        self._check(sql)
        return True

    async def execute(self, sql: str, *args: int | str) -> int:
        self._check(sql)
        return 0


async def _raised(coro) -> BaseException | None:
    try:
        await coro
    except Exception as exc:  # noqa: BLE001 - the exception is the result
        return exc
    return None


async def test_label_probe() -> None:
    db = _Db(columns=frozenset({"id", "username"}), rows=[{"username": "ada"}])
    probe = await probe_label_column(
        db, "t", CANDIDATES, "id", require_row=True, require_text=False
    )
    check(
        "an undefined column moves the probe to the next candidate, cacheably",
        probe.column == "username" and probe.stable,
        repr(probe),
    )

    raised = await _raised(
        probe_label_column(
            _Db(columns=frozenset({"name"}), fail_with=OUTAGE),
            "t",
            CANDIDATES,
            "id",
            require_row=True,
            require_text=False,
        )
    )
    check(
        "an outage propagates instead of choosing the fallback",
        isinstance(raised, DatabaseError) and "unavailable" in str(raised),
        repr(raised),
    )

    raised = await _raised(
        probe_label_column(
            _Db(
                columns=frozenset({"name"}),
                fail_on={"FROM": 'relation "t" does not exist'},
            ),
            "t",
            CANDIDATES,
            "id",
            require_row=True,
            require_text=False,
        )
    )
    check(
        "a missing table is not read as a missing column",
        isinstance(raised, DatabaseError) and "relation" in str(raised),
        repr(raised),
    )

    probe = await probe_label_column(
        _Db(columns=frozenset({"id", "name"}), rows=[]),
        "t",
        CANDIDATES,
        "id",
        require_row=True,
        require_text=False,
    )
    check(
        "a candidate passed over for holding no rows falls back but is not cacheable",
        probe.column == "id" and not probe.stable,
        repr(probe),
    )

    db = _Db(
        columns=frozenset({"id", "name", "title"}),
        rows=[{"title": "x"}],
        int_columns=frozenset({"name"}),
    )
    probe = await probe_label_column(
        db, "t", CANDIDATES, "id", require_row=True, require_text=True
    )
    check(
        "a non-text column is passed over by the text-label probe, cacheably",
        probe.column == "title" and probe.stable,
        repr(probe),
    )

    raised = await _raised(
        probe_label_column(
            _Db(
                columns=frozenset({"name"}),
                fail_on={"name": 'invalid input syntax for type integer: ""'},
            ),
            "t",
            CANDIDATES,
            "id",
            require_row=True,
            require_text=False,
        )
    )
    check(
        "a type mismatch outside the text-label probe propagates",
        isinstance(raised, DatabaseError),
        repr(raised),
    )


@dataclass(slots=True)
class _FkField:
    name: str
    foreign_key: str
    default: str | None = None


@dataclass(slots=True)
class _Config:
    form_fields: list[_FkField]
    _fk_display_col_cache: dict[str, str] = field(default_factory=dict)


async def test_fk_select_cache() -> None:
    admin = HyperAdmin(HyperApp(title="probe"), prefix="/admin")
    config = _Config(form_fields=[_FkField(name="author_id", foreign_key="author")])

    admin._get_db = lambda: _Db(columns=frozenset({"id", "name"}), fail_with=OUTAGE)
    raised = await _raised(admin._resolve_fk_display_values(config, {}))
    check(
        "an outage during the edit-form FK probe propagates",
        isinstance(raised, DatabaseError),
        repr(raised),
    )
    check(
        "and caches no label column for the process",
        "author" not in config._fk_display_col_cache,
        repr(config._fk_display_col_cache),
    )

    admin._fk_display_values_cache.clear()
    admin._get_db = lambda: _Db(
        columns=frozenset({"id", "name"}), rows=[{"id": 1, "name": "Ada"}]
    )
    _cache, choices = await admin._resolve_fk_display_values(config, {})
    check(
        "with the database back the right column is chosen",
        choices.get("author") == [("1", "Ada #1")],
        repr(choices),
    )
    check(
        "and that schema answer is what is cached",
        config._fk_display_col_cache.get("author") == "name",
        repr(config._fk_display_col_cache),
    )

    empty = _Config(form_fields=[_FkField(name="author_id", foreign_key="author")])
    admin._fk_display_values_cache.clear()
    admin._get_db = lambda: _Db(columns=frozenset({"id", "name"}), rows=[])
    await admin._resolve_fk_display_values(empty, {})
    check(
        "an empty FK table's fallback is not cached as the table's label column",
        "author" not in empty._fk_display_col_cache,
        repr(empty._fk_display_col_cache),
    )


async def test_audit_reads() -> None:
    no_table = 'relation "hyper_activity_events" does not exist'
    db = _Db(columns=frozenset(), fail_on={"hyper_activity_events": no_table})
    rows = await _recent_activity(db)
    check("an unprovisioned audit table is an empty widget", rows == [], repr(rows))
    check(
        "the dashboard only reads: no DDL issued",
        not any(sql.lstrip().upper().startswith("CREATE") for sql in db.statements),
        repr(db.statements),
    )

    raised = await _raised(
        _recent_activity(
            _Db(columns=frozenset(), fail_on={"hyper_activity_events": OUTAGE})
        )
    )
    check(
        "an outage while reading the audit table propagates from the dashboard",
        isinstance(raised, DatabaseError),
        repr(raised),
    )

    rows = await _object_history(
        _Db(columns=frozenset(), fail_with=no_table), "book", 1
    )
    check("a missing audit table is an empty history", rows == [], repr(rows))
    raised = await _raised(
        _object_history(_Db(columns=frozenset(), fail_with=OUTAGE), "book", 1)
    )
    check(
        "an outage is not rendered as 'no history'",
        isinstance(raised, DatabaseError),
        repr(raised),
    )


async def run() -> None:
    await test_label_probe()
    await test_fk_select_cache()
    await test_audit_reads()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
