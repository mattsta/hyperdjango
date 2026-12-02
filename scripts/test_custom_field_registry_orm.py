"""A field registered for a Python type is that type's column, in the ORM too.

``register_field(SomeType, SomeField())`` is the framework's way of saying
"every column annotated ``SomeType`` is this kind of column". It said it to
nobody. ``_effective_custom_field`` — the function that reads the registry — was
called only by ``convert_to_db``/``convert_from_db`` and ``get_column_type``,
and the ORM consulted none of them: ``_field_to_sql_type`` tested
``field_info.custom_field is not None`` and gave up before the registry was
reached, and the mapping the write and hydration paths translate through was
built from the same explicit-only test. So a registered field changed neither
the column's SQL type nor the value stored in it. The registry was a dictionary
with a thread-safe lock around it and no consequence, while its documentation
said otherwise.

The fix gives both questions ONE answer. ``_custom_field_columns`` resolves each
column through ``_effective_custom_field`` — explicit ``create_field(...)``
first, then the field registered for the annotated type — onto
``_meta.custom_field_columns`` at class creation, and ``_field_to_sql_type``
reads that same mapping for the column's type. The type a column is created
with and the form a value is written into it are therefore one decision. Had
each consulted the registry on its own the two could disagree, which is the
failure mode worth preventing: an ``interval`` column that the write path fills
with integers.

The checks pin what a caller gets. The generated DDL names the registered
field's ``db_type()`` — for a column declared ``Field()`` and for one that is a
bare annotation with no declaration at all, since a registered default needs no
``FieldInfo`` to apply. A saved row's column, read with raw SQL, holds the
stored form; the attribute read back through the ORM holds the Python form; a
set-based ``update()`` stores the stored form too. An explicitly attached field
still wins over a registration for the same type. And because the resolution
happens once, at class creation, a model created while a registration stood
keeps it after the registration is removed, while a model created afterwards
does not — which is the right way round, since a registration taking effect
later would change what a column stores without changing the column.

With the registry unwired, the DDL says ``INTERVAL`` where the field says
``BIGINT``, the resolved mapping holds only the explicitly declared column, and
the saved column holds an interval where the field says a count of seconds.

# hyper-test: db_isolated
"""

import asyncio
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.database import get_db
from hyperdjango.fields import (
    CustomField,
    DurationField,
    create_field,
    register_field,
    unregister_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import check, finish, run_main

_TABLE = "probe_registry_default"


@dataclass(slots=True)
class SecondsField(CustomField):
    """A duration stored as a whole number of seconds in a ``BIGINT`` column.

    Deliberately NOT how ``DurationField`` stores one. A ``timedelta`` column
    the ORM knows nothing about becomes ``INTERVAL`` and round-trips through the
    driver unchanged, so every check below distinguishes "the registry was
    consulted" from "the annotation was enough" by what the COLUMN is and what
    it holds, rather than by what an attribute reads back as.
    """

    def db_type(self) -> str:
        return "BIGINT"

    def validate(self, value: object) -> object:
        if value is None or isinstance(value, timedelta):
            return value
        raise ValueError(f"expected a timedelta, got {type(value).__name__}")

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, timedelta):
            raise ValueError(f"expected a timedelta, got {type(value).__name__}")
        return int(value.total_seconds())

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return timedelta(seconds=int(value))


# Registered BEFORE the model below is defined, which is the contract: the
# resolution happens once, at class creation.
register_field(timedelta, SecondsField())


class Lease(TimestampMixin, Model):
    """Three timedelta columns that differ only in how they were declared.

    ``ttl`` carries a plain ``Field()``, ``idle`` carries no declaration at all,
    and ``grace`` names its field explicitly. The first two are the registry's
    to decide; the third is not, and that is the whole of the precedence rule.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=32)
    ttl: timedelta = Field()
    idle: timedelta
    grace: timedelta = create_field(DurationField(), default=None)


# Removed immediately, so every check below runs with an EMPTY registry. What
# Lease does from here on is what it resolved at class creation, and nothing it
# looks up later.
unregister_field(timedelta)


class LaterLease(TimestampMixin, Model):
    """Declared after the registration was removed, so it gets the default."""

    class Meta:
        table = "probe_registry_default_later"

    id: int = Field(primary_key=True, auto=True)
    ttl: timedelta = Field()


def _column_ddl(model_cls, column: str) -> str:
    """The one line of the CREATE TABLE that declares ``column``."""
    create = generate_ddl_for_model(model_cls)[0]
    for line in create.replace("(", "(\n").split("\n"):
        stripped = line.strip().rstrip(",")
        if stripped.split(" ")[:1] == [column]:
            return stripped
    return f"<no line declares {column!r} in: {create}>"


def test_the_registered_field_decides_the_column() -> None:
    """The DDL a registry-only field produces, and which columns it claims."""
    ttl_line = _column_ddl(Lease, "ttl")
    check(
        "ddl.a Field() column of a registered type takes the registered type",
        "BIGINT" in ttl_line.upper(),
        ttl_line,
    )
    idle_line = _column_ddl(Lease, "idle")
    check(
        "ddl.a bare annotation of a registered type takes it too",
        "BIGINT" in idle_line.upper(),
        idle_line,
    )
    grace_line = _column_ddl(Lease, "grace")
    check(
        "ddl.an explicitly attached field still wins over the registration",
        "INTERVAL" in grace_line.upper(),
        grace_line,
    )
    check(
        "resolve.all three columns resolve to a translating field",
        set(Lease._meta.custom_field_columns) == {"ttl", "idle", "grace"},
        repr(sorted(Lease._meta.custom_field_columns)),
    )
    resolved = Lease._meta.custom_field_columns
    check(
        "resolve.the explicit column resolves to the field it names",
        isinstance(resolved.get("grace"), DurationField),
        repr(resolved.get("grace")),
    )
    check(
        "resolve.the registered columns resolve to the registered field",
        isinstance(resolved.get("ttl"), SecondsField)
        and isinstance(resolved.get("idle"), SecondsField),
        f"ttl={resolved.get('ttl')!r}, idle={resolved.get('idle')!r}",
    )


def test_the_registration_is_read_once() -> None:
    """A model created after the registration was removed takes the default."""
    check(
        "later.a model created afterwards claims no translated column",
        LaterLease._meta.custom_field_columns == {},
        repr(LaterLease._meta.custom_field_columns),
    )
    later_line = _column_ddl(LaterLease, "ttl")
    check(
        "later.and its column takes the annotation's own type",
        "INTERVAL" in later_line.upper(),
        later_line,
    )


async def _run_db() -> None:
    db = get_db()
    await create_table_for_model(Lease, db=db, drop=True)

    row = Lease(
        label="first",
        ttl=timedelta(hours=1),
        idle=timedelta(minutes=2),
        grace=timedelta(seconds=30),
    )
    await row.save()

    stored = await db.query_one(
        f"SELECT ttl, idle, grace FROM {_TABLE} WHERE id = $1", row.id
    )
    check("save.the row was written", stored is not None, "no row")
    if stored is None:
        return
    check(
        "save.the registered column holds the stored form, a count of seconds",
        stored["ttl"] == 3600,
        repr(stored["ttl"]),
    )
    check(
        "save.the bare-annotation column holds it too",
        stored["idle"] == 120,
        repr(stored["idle"]),
    )
    check(
        "save.the explicitly declared column holds an interval",
        stored["grace"] == timedelta(seconds=30),
        repr(stored["grace"]),
    )

    read = await Lease.objects.filter(id=row.id).first()
    check("read.the row hydrates", read is not None, "no instance")
    if read is None:
        return
    check(
        "read.the registered column comes back as its Python form",
        read.ttl == timedelta(hours=1),
        repr(read.ttl),
    )
    check(
        "read.the bare-annotation column comes back as its Python form",
        read.idle == timedelta(minutes=2),
        repr(read.idle),
    )

    await Lease.objects.filter(id=row.id).update(ttl=timedelta(minutes=5))
    after = await db.query_val(f"SELECT ttl FROM {_TABLE} WHERE id = $1", row.id)
    check(
        "update.a set-based write stores the registered field's form",
        after == 300,
        repr(after),
    )

    await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")


def main() -> bool:
    print("\n── the registry decides the column ──")
    test_the_registered_field_decides_the_column()
    test_the_registration_is_read_once()
    print("\n── and the value the column holds ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
