"""Model doubles built from the REAL ``TableMeta``.

A test that needs a model-shaped object without a database used to hand-write
one: a nested ``class _meta_class`` with the handful of attributes the code
under test happened to read, and a ``class MockFieldMeta`` beside it. That is a
copy of a dataclass, and a copy of a dataclass drifts. When a new attribute is
added to :class:`~hyperdjango.models.TableMeta` — as ``custom_field_columns``
was, so that a column's SQL type and the form a value is stored in are one
decision — every real model gets it and every hand-written double does not.

What that costs is not a loud failure. The code that reads the new attribute is
usually a fast path guarded by a broad ``except``, so a double missing the
attribute raises ``AttributeError``, the guard swallows it, the fast path is
silently disqualified, and the test goes on passing while measuring the slow
path it was written to exercise.

:func:`table_meta` builds the real dataclass, so a new attribute reaches a
double the day it is added and a double can no longer be missing one.
:func:`model_double` wraps it in the minimum class shape a QuerySet or a
serializer needs. Neither is a substitute for a real ``Model`` — a test that
can define one should — but where a double is genuinely wanted, this is the
double.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from hyperdjango.models import (
    FieldMeta,
    TableMeta,
    _resolve_enum_coercers,
    _setup_from_record_fast_path,
)
from hyperdjango.query import model_key_splitter
from hyperdjango.validation.core import BaseModel


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    """One column of a model double, in the terms ``FieldMeta`` uses."""

    name: str
    annotation: type = str
    primary_key: bool = False
    auto: bool = False
    unique: bool = False
    index: bool = False
    editable: bool = True
    foreign_key: str | None = None
    on_delete: str | None = None
    has_db_default: bool = False

    def field_meta(self) -> FieldMeta:
        return FieldMeta(
            name=self.name,
            primary_key=self.primary_key,
            auto=self.auto,
            unique=self.unique,
            index=self.index,
            editable=self.editable,
            foreign_key=self.foreign_key,
            on_delete=self.on_delete,
            has_db_default=self.has_db_default,
        )


def table_meta(
    table: str,
    columns: Sequence[ColumnSpec],
    *,
    unlogged: bool = False,
    database: str | None = None,
    cache_ttl_seconds: int | None = None,
    permission_name: str | None = None,
) -> TableMeta:
    """A real ``TableMeta`` for ``table``, with ``columns`` as its fields.

    The primary key and the identity column are read off the column specs
    rather than passed separately, so a double cannot claim a ``pk_field`` that
    is not one of its columns. ``column_names`` and ``writable_columns`` are the
    dataclass's own memoized properties, derived from ``fields`` — a double can
    no longer list a column it does not have.
    """
    fields = {column.name: column.field_meta() for column in columns}
    primary = [column.name for column in columns if column.primary_key]
    identity = [column.name for column in columns if column.auto]
    if not primary:
        raise ValueError(f"model double for {table!r} declares no primary key")
    return TableMeta(
        table=table,
        pk_field=primary[0],
        auto_field=identity[0] if identity else None,
        fields=fields,
        unlogged=unlogged,
        database=database,
        cache_ttl_seconds=cache_ttl_seconds,
        permission_name=permission_name,
    )


def model_double(
    name: str,
    table: str,
    columns: Sequence[ColumnSpec],
    *,
    extra_attrs: Mapping[str, object] | None = None,
) -> type:
    """A class carrying a real ``TableMeta``, for code that takes a model class.

    Gives the double the things a model class is asked for besides its
    metadata: ``__annotations__`` (the column types), ``DoesNotExist``, an
    ``objects`` slot a test sets to its own queryset stand-in, and the field
    table and per-field validators the validation engine compiles from those
    annotations (``__dhi_fields__``, ``__dhi_validators__``, ``model_config``)
    and the enum table (``__dhi_enum_coercers__``), and the read and write
    plans a model's class statement derives from those and its metadata
    (``__dhi_stored_container_columns__``, the container readers and writers,
    the hydration fast-path flags) — the same steps a real model's class
    statement runs, so a serializer, a writer or a compiled statement that
    reads them sees what it would see on a real model. A step added to the
    class statement reaches the double by being added to one of those steps,
    not by each test patching the attribute it tripped over.
    """
    annotations = {column.name: column.annotation for column in columns}
    compiled = type(f"{name}Fields", (BaseModel,), {"__annotations__": annotations})
    namespace: dict[str, object] = {
        # Named as the class statement names a model's permissions: its class
        # name lowercased.
        "_meta": table_meta(table, columns, permission_name=name.lower()),
        "__annotations__": annotations,
        "__dhi_fields__": compiled.__dhi_fields__,
        "__dhi_field_names__": compiled.__dhi_field_names__,
        "__dhi_validators__": compiled.__dhi_validators__,
        "model_config": compiled.model_config,
        # The declared FieldInfo per column, which the class-statement steps
        # below read (a JSON column's declared db_default is judged from it).
        "model_fields": compiled.model_fields,
        # What the hydration plan below is decided from, as the validation
        # engine compiled it for these annotations.
        "__dhi_nested_field_specs__": compiled.__dhi_nested_field_specs__,
        "__dhi_has_custom_validators__": compiled.__dhi_has_custom_validators__,
        "__dhi_needs_post_init__": compiled.__dhi_needs_post_init__,
        "__dhi_fast_fields__": compiled.__dhi_fast_fields__,
        "__dhi_extra_mode_int__": compiled.__dhi_extra_mode_int__,
        "DoesNotExist": type(f"{name}DoesNotExist", (Exception,), {}),
        "objects": None,
    }
    if extra_attrs:
        namespace.update(extra_attrs)
    double = type(name, (), namespace)
    # How its filter keys are read: a model's class statement builds this
    # once into its meta, and every query the double compiles reads it.
    double._meta.key_splitter = model_key_splitter(double)
    # Which fields hold enums, resolved by the same step a model's class
    # statement runs: a column's SQL type is asked of it.
    _resolve_enum_coercers(double)
    # The read and write plans: which columns a writer translates on the way
    # to the wire, which a read coerces back, and whether hydration may skip
    # ``__init__`` — decided by the step every model class runs.
    _setup_from_record_fast_path(double)
    return double
