#!/usr/bin/env python3
"""A model double carries the real TableMeta, so it cannot be missing one.

Tests that need a model-shaped object without a database used to hand-write one:
a nested ``class _meta_class`` carrying the handful of attributes the code under
test happened to read, and a ``MockFieldMeta`` beside it. That is a copy of a
dataclass, and a copy drifts. ``custom_field_columns`` was added to
``TableMeta`` so that a column's SQL type and the form a value is stored in are
one decision; every real model got it and every hand-written double did not.

The cost was not a failure. ``ModelSerializerMeta`` asks ``_field_to_sql_type``
for each column when it precomputes the native JSON SELECT plan, that function
reads ``_meta.custom_field_columns``, a double without it raised
``AttributeError``, and the broad ``except`` around the call treated the raise as
"this column has no resolvable SQL type" and set the whole plan to None. The
serializer silently fell back to the Python render path — so the REST suite went
on passing while measuring, for every double, the path it was not written to
test. Replacing the doubles with the real dataclass turned 143 previously
unreachable checks in scripts/test_rest.py back on.

This file asserts the three things that keep it from coming back: the factory
builds the real dataclass with every attribute the real one has, a serializer
over a double IS native-eligible, and the doubles in the two suites that had
hand-written ones carry a real ``TableMeta``. Reverting either suite's doubles
fails the last of those; reverting the factory to a hand-written stand-in fails
the middle one, which is also demonstrated directly here against a stand-in
missing exactly the one attribute.
"""

# hyper-test: unit

import dataclasses
import importlib
import sys
from pathlib import Path

from hyperdjango.models import FieldMeta, TableMeta, _field_to_sql_type
from hyperdjango.rest import ModelSerializer
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.tablemeta import ColumnSpec, model_double, table_meta

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

DOUBLE_COLUMNS = (
    ColumnSpec("id", int, primary_key=True, auto=True),
    ColumnSpec("name", str),
    ColumnSpec("email", str, unique=True),
    ColumnSpec("owner_id", int, foreign_key="td_owners"),
)


def test_factory_builds_the_real_dataclass() -> None:
    print("\n=== The factory builds the real TableMeta ===")
    meta = table_meta("td_things", DOUBLE_COLUMNS)
    check("it is a TableMeta", isinstance(meta, TableMeta), f"got {type(meta)!r}")

    missing = [
        f.name for f in dataclasses.fields(TableMeta) if not hasattr(meta, f.name)
    ]
    check(
        "it carries every attribute the dataclass declares",
        not missing,
        f"missing: {missing}",
    )

    check("the table name is the one given", meta.table == "td_things")
    check("the primary key is read off the columns", meta.pk_field == "id")
    check("the identity column is read off the columns", meta.auto_field == "id")
    check(
        "every column is a real FieldMeta",
        all(isinstance(f, FieldMeta) for f in meta.fields.values()),
        f"got {[type(f).__name__ for f in meta.fields.values()]}",
    )
    check(
        "column_names is derived from the columns",
        list(meta.column_names) == ["id", "name", "email", "owner_id"],
        f"got {list(meta.column_names)}",
    )
    check(
        "writable_columns excludes the identity column",
        list(meta.writable_columns) == ["name", "email", "owner_id"],
        f"got {list(meta.writable_columns)}",
    )
    check(
        "the foreign key reached the field metadata",
        meta.fields["owner_id"].foreign_key == "td_owners",
        f"got {meta.fields['owner_id'].foreign_key!r}",
    )
    check(
        "a double with no primary key is refused",
        _raises_value_error(lambda: table_meta("td_bad", (ColumnSpec("x", str),))),
    )


def _raises_value_error(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def test_a_double_resolves_its_column_types() -> None:
    print("\n=== A double's columns resolve to SQL types ===")
    double = model_double("TdThing", "td_things", DOUBLE_COLUMNS)
    for column, expected in (("name", "TEXT"), ("email", "TEXT")):
        check(
            f"{column} resolves to {expected}",
            _field_to_sql_type(double, column) == expected,
            f"got {_field_to_sql_type(double, column)!r}",
        )
    check(
        "the custom-field mapping is present and empty",
        double._meta.custom_field_columns == {},
        f"got {double._meta.custom_field_columns!r}",
    )


def test_a_serializer_over_a_double_is_native_eligible() -> None:
    print("\n=== A serializer over a double keeps its native JSON plan ===")
    double = model_double("TdNative", "td_native", DOUBLE_COLUMNS)

    class TdSerializer(ModelSerializer):
        class Meta:
            model = double
            fields = "__all__"

    check(
        "the identity serializer is recognized as one",
        TdSerializer._is_identity_serializer,
    )
    check(
        "the native SELECT plan is computed, not silently disqualified",
        TdSerializer._native_select_columns is not None,
        "the plan is None — a column failed to resolve to a SQL type",
    )
    check(
        "and it names every column in order",
        TdSerializer._native_select_columns
        == [(name, name) for name in ("id", "name", "email", "owner_id")],
        f"got {TdSerializer._native_select_columns!r}",
    )

    # The failure mode itself: a stand-in missing exactly one attribute of the
    # dataclass. This is what every hand-written double was. It used to lose
    # the plan silently — no exception, no message, just the fast path gone —
    # because the metaclass wrapped the type lookup in a catch-all. That
    # catch-all is gone, so the missing attribute is now named where it is
    # missing and no serializer is produced at all.
    drifted = model_double("TdDrifted", "td_drifted", DOUBLE_COLUMNS)
    drifted._meta = _MetaWithoutCustomFieldColumns(
        table_meta("td_drifted", DOUBLE_COLUMNS)
    )

    reported = ""
    built = False
    try:

        class TdDriftedSerializer(ModelSerializer):
            class Meta:
                model = drifted
                fields = "__all__"

        built = True
        plan = TdDriftedSerializer._native_select_columns
    except AttributeError as exc:
        reported = str(exc)
        plan = None

    check(
        "a stand-in missing one attribute does not build a serializer",
        not built,
        f"it built one, with plan={plan!r} — the drift was swallowed",
    )
    check(
        "and the attribute it is missing is named",
        "custom_field_columns" in reported,
        f"reported={reported!r}",
    )


class _MetaWithoutCustomFieldColumns:
    """A TableMeta stand-in with one attribute removed, and nothing else wrong.

    Not a dataclass on purpose: it exists to reproduce the exact shape a
    hand-written double had — every attribute the code read the day it was
    written, and not the one added after.
    """

    def __init__(self, real: TableMeta) -> None:
        self.table = real.table
        self.pk_field = real.pk_field
        self.auto_field = real.auto_field
        self.fields = real.fields
        self.column_names = real.column_names
        self.writable_columns = real.writable_columns
        self.database = real.database
        self.cache_ttl_seconds = real.cache_ttl_seconds


def test_the_converted_suites_use_it() -> None:
    print("\n=== The suites that had hand-written doubles use the factory ===")
    for module_name, attribute in (
        ("test_rest", "MockUser"),
        ("test_where_node_fuzz", "MockModel"),
    ):
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            check(f"{module_name} imports", False, str(exc))
            continue
        double = getattr(
            module, attribute
        )  # dynamic-attr: the double's name is data here, one per suite
        meta = double._meta
        check(
            f"{module_name}.{attribute} carries a real TableMeta",
            isinstance(meta, TableMeta),
            f"got {type(meta).__name__} — a hand-written stand-in cannot gain a "
            "new attribute of the dataclass it copies",
        )
        check(
            f"{module_name}.{attribute} has the custom-field mapping",
            isinstance(meta, TableMeta) and meta.custom_field_columns == {},
            "the attribute a hand-written double was missing",
        )


def main() -> int:
    test_factory_builds_the_real_dataclass()
    test_a_double_resolves_its_column_types()
    test_a_serializer_over_a_double_is_native_eligible()
    test_the_converted_suites_use_it()
    return finish()


if __name__ == "__main__":
    run_main(main)
