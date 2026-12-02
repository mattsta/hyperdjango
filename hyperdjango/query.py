"""
QuerySet — chainable query builder for Model.

Generates parameterized SQL and executes via the database layer.
No lazy evaluation — terminal methods (.all(), .get(), .first()) execute immediately.

No Django dependency.

Usage:
    users = await User.objects.filter(age__gte=18).order_by("-name").limit(10)
    user = await User.objects.get(id=1)
    await User.objects.create(name="Alice", email="alice@example.com")
    await User.objects.filter(id=1).update(name="Bob")
    await User.objects.filter(id=1).delete()

    # Relations:
    books = await Book.objects.select_related("author", "author__publisher").all()
    authors = await Author.objects.prefetch_related("books").all()

    # Aggregation:
    stats = await Book.objects.aggregate(total=Sum("price"), avg=Avg("price"))
    books = await Book.objects.annotate(num_orders=Count("id")).all()
"""

import contextlib
import datetime as _dt
import enum
import re
import threading
import types
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, get_args

from hyperdjango._hyperdjango_native import (
    _where_cache_key as _native_where_hash,
)
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.database import Effect, defer_effect, get_db
from hyperdjango.db.pgzig_connection import IntegrityError, is_unique_violation
from hyperdjango.expressions import (
    EXISTS_KEY,
    Aggregate,
    ColumnScope,
    Exists,
    Expression,
    NotExists,
    OuterRef,
    Q,
    Subquery,
    Value,
)
from hyperdjango.fields import (
    CustomField,
    apply_to_db,
    check_lookup_supported,
    lookup_value_to_db,
)
from hyperdjango.immortal import PinBudget, immortal, object_setattr, pin_class
from hyperdjango.immutable_columns import refuse_frozen_delete, refuse_frozen_write
from hyperdjango.lookups import (
    RETIRED_LOOKUPS,
    LookupKeyParts,
    _lookup_registry,
    _transform_registry,
    key_is_value_dependent,
    resolve_bind_params,
    resolve_exclude_node,
    resolve_lookup_node,
    split_lookup_key,
)
from hyperdjango.lookups import _get_registry_snapshots as _lookup_registry_snapshots
from hyperdjango.lookups import _qualify_column as _lookup_qualify_column
from hyperdjango.model_annotations import _annotation_is_nullable, declared_annotations
from hyperdjango.multi_db import get_connections
from hyperdjango.native._crypto import token_hex
from hyperdjango.postgres import SearchCondition
from hyperdjango.query_cache import (
    _active_transaction_db,
    cache_source_of,
    get_query_cache,
    invalidate_or_defer,
)
from hyperdjango.ranges import RangeCondition
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.validation.core import FieldInfo
from hyperdjango.validation.core.batch import validate_model_batch
from hyperdjango.validation.core.model import (
    owned_store,
    stored_container_value,
    validate_write,
)
from hyperdjango.validation.core.validator import ValidationErrors
from hyperdjango.where import (
    PASSTHROUGH_SUFFIXES,
    BindValue,
    WhereNode,
    materialize_lookup_value,
)
from hyperdjango.where import value_shape as _value_shape
from hyperdjango.write_authority import refuse_bulk_create, refuse_generic_write

if TYPE_CHECKING:
    from hyperdjango.guard.registry import PolicyRegistry
    from hyperdjango.storage import Storage

# ---------------------------------------------------------------------------
# Model registry — populated by ModelMeta.__new__ in models.py
# Maps table_name -> model_class for FK resolution
# ---------------------------------------------------------------------------
_model_registry: dict[str, type] = {}


# ---------------------------------------------------------------------------
# Deferred columns — only() / defer() narrowing
# ---------------------------------------------------------------------------


def refuse_naive_instant(model_name: str, column: str, value: object) -> None:
    """Refuse a naive datetime bound for a TIMESTAMPTZ column.

    A timestamptz column stores an instant. A naive datetime names none: the
    session reads it as UTC and it comes back aware, a different value from the
    one written (and, in any other session zone, a different instant). The
    caller attaches the zone it meant, or declares the column
    ``Field(db_type="TIMESTAMP")`` if it holds wall-clock times.
    """
    if isinstance(value, _dt.datetime) and value.tzinfo is None:
        raise ValueError(
            f"{model_name}.{column} is a TIMESTAMPTZ column and {value!r} is a "
            f"naive datetime: it names no instant and would read back as UTC. "
            f'Attach a tzinfo, or declare the column Field(db_type="TIMESTAMP").'
        )


class StaleObjectError(Exception):
    """A write aimed at a row that is no longer the row the caller read.

    Raised by ``Model.save()`` when the UPDATE of a loaded instance matched no
    row — the row was deleted (or its key changed) since it was read — and by
    ``VersionedMixin.save()`` when the version being edited is no longer the
    current one. The alternative is what happened before: the write "succeeded",
    changed nothing (or discarded another writer's edit), and ``post_save``
    announced a change that never landed. The caller re-reads and decides.
    """


class RowScopeWriteRefused(PermissionError):
    """A write that would move a row out of its scope, or land outside it.

    A model that declares a row-scope column (``TenantMixin``'s
    ``tenant_id``) owns that column: which scope a row belongs to is decided
    when the row is created and never by a later write. ``update()``,
    ``bulk_update()`` and ``bulk_create(update_conflicts=...)`` naming it, a
    ``save()`` of an instance whose value differs from the row it was read as,
    and a write aimed at a row of another scope are refused by name rather
    than silently narrowed to nothing or silently re-homed. A
    ``PermissionError``, so an HTTP handler that lets it escape answers 403.
    """


def refuse_scope_column(model: type, verb: str, columns: Iterable[str]) -> None:
    """Refuse a set-based write that names ``model``'s row-scope column.

    One attribute read for a model with no scope. ``update(tenant_id=other)``
    re-homed every matched row into another tenant; ``bulk_update`` of the
    column did the same row by row.
    """
    scope = model._meta.row_scope_column
    if scope is not None and scope in columns:
        raise RowScopeWriteRefused(
            f"{model.__name__}.objects.{verb}() cannot set {scope!r}: which "
            f"{scope} a row belongs to is fixed when the row is created"
        )


@dataclass(frozen=True, slots=True, init=False)
class BulkConflict:
    """What a ``bulk_create`` does with a row that meets an existing one.

    ``ignore``: ``ON CONFLICT [(target)] DO NOTHING`` — the row is skipped.
    Otherwise ``ON CONFLICT (target) DO UPDATE SET <col> = EXCLUDED.<col>`` for
    each of ``update`` (the managed ``updated_at`` included unless named); on a
    row-scoped (tenant) table the update also requires the existing row to be
    in the incoming row's scope (``scope``), so a conflict never writes into
    another tenant's row. Built and validated once per call by
    :func:`bulk_conflict`.
    """

    ignore: bool
    target: tuple[str, ...]
    update: tuple[str, ...] = ()
    scope: str | None = None

    def __init__(
        self,
        ignore: bool,
        target: tuple[str, ...],
        update: tuple[str, ...] = (),
        scope: str | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: a
        generated frozen constructor reads a closure cell per field, and one is
        built per ``bulk_create`` call that names a conflict option."""
        object_setattr(self, "ignore", ignore)
        object_setattr(self, "target", target)
        object_setattr(self, "update", update)
        object_setattr(self, "scope", scope)

    def clause(self, table: str) -> str:
        target = f" ({', '.join(qi(c) for c in self.target)})" if self.target else ""
        if self.ignore:
            return f" ON CONFLICT{target} DO NOTHING"
        sets = ", ".join(f"{qi(c)} = EXCLUDED.{qi(c)}" for c in self.update)
        sql = f" ON CONFLICT{target} DO UPDATE SET {sets}"
        if self.scope is not None:
            sql += f" WHERE {qi(table)}.{qi(self.scope)} = EXCLUDED.{qi(self.scope)}"
        return sql


def bulk_conflict(
    model: type,
    *,
    ignore_conflicts: bool,
    update_conflicts: bool,
    update_fields: Sequence[str] | None,
    unique_fields: Sequence[str] | None,
    stamped: tuple[str, ...],
) -> BulkConflict | None:
    """Validate ``bulk_create``'s conflict options into one :class:`BulkConflict`.

    Every name is checked against the model's columns before it can reach SQL.
    ``update_conflicts`` needs ``unique_fields`` (PostgreSQL's DO UPDATE needs a
    conflict target) and ``update_fields``; it may not update the key, the
    row-scope column or a column no INSERT would carry. ``stamped`` is what
    the managed-column stamp adds to a partial write of ``update_fields``
    (``updated_at``), so an upserted row says it changed.
    """
    meta = model._meta
    name = model.__name__
    if ignore_conflicts and update_conflicts:
        raise ValueError(
            f"{name}.objects.bulk_create(): ignore_conflicts and "
            f"update_conflicts are two answers to the same conflict; pass one"
        )
    columns = meta.column_names
    for label, names in (
        ("unique_fields", unique_fields),
        ("update_fields", update_fields),
    ):
        for col in names or ():
            if col not in columns:
                raise ValueError(
                    f"{name}.objects.bulk_create(): {label} names {col!r}, "
                    f"which is not a column of {name}"
                )
    if not update_conflicts:
        if update_fields:
            raise ValueError(
                f"{name}.objects.bulk_create(): update_fields applies only with "
                f"update_conflicts=True"
            )
        if not ignore_conflicts:
            if unique_fields:
                raise ValueError(
                    f"{name}.objects.bulk_create(): unique_fields names a "
                    f"conflict target, which only ignore_conflicts or "
                    f"update_conflicts use"
                )
            return None
        return BulkConflict(ignore=True, target=tuple(unique_fields or ()))
    if not unique_fields:
        raise ValueError(
            f"{name}.objects.bulk_create(update_conflicts=True) needs "
            f"unique_fields: the columns of the unique constraint a row "
            f"conflicts on"
        )
    if not update_fields:
        raise ValueError(
            f"{name}.objects.bulk_create(update_conflicts=True) needs "
            f"update_fields: the columns an existing row takes from the new one"
        )
    refuse_scope_column(model, "bulk_create(update_conflicts=True)", update_fields)
    refuse_frozen_write(model, "bulk_create(update_conflicts=True)", update_fields)
    keys = sorted(set(meta.pk_fields).intersection(update_fields))
    if keys:
        raise ValueError(
            f"{name}.objects.bulk_create(): update_fields names the key {keys}; "
            f"a conflict updates the existing row, it does not re-key it"
        )
    update = tuple(dict.fromkeys((*update_fields, *stamped)))
    return BulkConflict(
        ignore=False,
        target=tuple(unique_fields),
        update=update,
        scope=meta.row_scope_column,
    )


class DeferredFieldError(Exception):
    """Raised when a column that ``only()``/``defer()`` left unloaded is used.

    A narrowed query never fetches the column, so the instance has no value for
    it — the alternative to raising would be a silent wrong answer (a stale
    class-level default leaking into ``to_dict()``, a serializer, or a JSON
    response). Fetching it lazily on attribute access is not an option in an
    async ORM: attribute reads are synchronous and a database round-trip is not.
    The explicit recovery is ``await obj.refresh_from_db(fields=[...])`` or
    re-running the query without the narrowing.
    """


class RaceUnsafeLookupError(Exception):
    """A ``get_or_create``/``update_or_create`` whose lookup no unique key covers.

    Both verbs read, then insert when the read found nothing. Two callers that
    race through that window are told apart only by the database refusing the
    second insert — a unique violation, which the verbs catch and answer with
    the row the first caller made. When no primary key, unique column,
    ``Meta.unique_together`` tuple or unique index lies within the lookup
    fields, nothing refuses the second insert: both calls "create", and the
    table holds two rows the lookup was meant to keep to one. The call is
    refused instead, naming the model and the fields; the fix is a unique
    constraint over them (usually the real bug), or a transaction that locks
    what it reads with ``select_for_update``.
    """


class ListingTooLargeError(Exception):
    """A whole-listing read met more rows than the platform lets one read hold.

    Raised by :meth:`QuerySet.all_within` — the read an unpaginated listing
    (a REST list with ``pagination_class = None``, a ``ListView`` with
    ``per_page = 0``) makes. Answering with the first ``cap`` rows would hand
    the caller a list that looks complete and is not; reading every row would
    let the table's size decide how much memory one request takes. The
    listing is refused instead, naming the ceiling, and the fix is the
    server's: paginate the listing or narrow its queryset.
    """

    def __init__(self, what: str, cap: int) -> None:
        self.what = what
        self.cap = cap
        super().__init__(
            f"{what} matches more than {cap} rows, the most one read may return "
            f"(REQUEST_MAX_LIMIT); paginate it or narrow its queryset"
        )


@dataclass(frozen=True, slots=True, eq=False, init=False)
class DeferredColumn:
    """Placeholder stored in place of a column ``only()``/``defer()`` skipped.

    The constructor is written out because a frozen dataclass assigns through
    ``object.__setattr__`` and the generated one reaches that name through a
    CLOSURE CELL, once per field — one object every thread building a narrowed
    query shares. The pinned module-level binding is the same function reached
    by a read that costs nothing.

    Attribute reads on a model instance resolve through the instance ``__dict__``
    and then the class, and the class carries the field's declared default — so
    a deferred read cannot be made to raise without routing EVERY model attribute
    access through a Python-level ``__getattribute__``, which would tax the
    hottest path in the framework. Instead the unloaded column holds this object,
    whose every operation — truthiness, comparison, hashing, arithmetic,
    formatting, iteration, attribute access — raises ``DeferredFieldError``
    naming the column. The value therefore cannot be mistaken for data: it fails
    loudly at the first use rather than silently at the last.

    ``__repr__`` deliberately does NOT raise, so logging and debuggers can still
    render a deferred instance.
    """

    model_name: str
    field_name: str

    def __init__(self, model_name: str, field_name: str) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "model_name", model_name)
        object_setattr(self, "field_name", field_name)

    def _fail(self):
        raise DeferredFieldError(
            f"{self.model_name}.{self.field_name} was not loaded: the query "
            f"narrowed its columns with only()/defer(). Re-run the query "
            f"without the narrowing, or call "
            f"`await obj.refresh_from_db(fields=[{self.field_name!r}])`."
        )

    def __repr__(self) -> str:
        return f"<deferred {self.model_name}.{self.field_name}>"

    def __str__(self) -> str:
        self._fail()

    def __format__(self, spec: str) -> str:
        self._fail()

    def __bool__(self) -> bool:
        self._fail()

    def __hash__(self) -> int:
        self._fail()

    def __eq__(self, other: object) -> bool:
        self._fail()

    def __ne__(self, other: object) -> bool:
        self._fail()

    def __lt__(self, other: object) -> bool:
        self._fail()

    def __le__(self, other: object) -> bool:
        self._fail()

    def __gt__(self, other: object) -> bool:
        self._fail()

    def __ge__(self, other: object) -> bool:
        self._fail()

    def __len__(self) -> int:
        self._fail()

    def __iter__(self):
        self._fail()

    def __contains__(self, item: object) -> bool:
        self._fail()

    def __int__(self) -> int:
        self._fail()

    def __float__(self) -> float:
        self._fail()

    def __index__(self) -> int:
        self._fail()

    def __add__(self, other: object):
        self._fail()

    def __radd__(self, other: object):
        self._fail()

    def __getitem__(self, item: object):
        self._fail()

    def __call__(self, *args: object, **kwargs: object):
        self._fail()

    def __getattr__(self, name: str):
        # dynamic-attr: this hook exists precisely to intercept every attribute
        # name a caller might reach for on an unloaded column; the name is the
        # caller's, not one this class declares.
        self._fail()


@dataclass(frozen=True, slots=True, eq=False, init=False)
class DeferredSpec:
    """The columns one narrowed query leaves unloaded, plus their placeholders.

    Built once per query (not per row) by ``QuerySet._deferred_spec`` and passed
    to ``Model.from_partial_record`` for every hydrated row. Constructor written
    out: frozen, so the generated one reads a shared cell per field.
    """

    names: frozenset[str]
    placeholders: dict[str, DeferredColumn]

    def __init__(
        self, names: frozenset[str], placeholders: dict[str, DeferredColumn]
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "names", names)
        object_setattr(self, "placeholders", placeholders)


@dataclass(frozen=True, slots=True, init=False)
class ColumnNarrowing:
    """An ``only()``/``defer()`` name list split across a select_related tree.

    ``mode`` is ``"only"`` or ``"defer"``. ``per_path`` maps a select_related
    path to the names the caller listed for THAT table, with ``""`` standing for
    the base table; a joined path absent from the map was not named at all and
    keeps its full column list, because asking to follow a relation without
    saying which of its columns you want means you want the object.
    """

    mode: str
    per_path: dict[str, frozenset[str]]

    def __init__(self, mode: str, per_path: dict[str, frozenset[str]]) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, so the generated constructor read a shared cell per field.
        """
        object_setattr(self, "mode", mode)
        object_setattr(self, "per_path", per_path)


@dataclass(frozen=True, slots=True, init=False)
class JoinedNode:
    """One table a ``select_related()`` SELECT spans, resolved once per query.

    The SELECT column list and the row-hydration loop are both built from this
    one node list, so the columns the query emits and the columns hydration
    expects cannot drift apart — which is exactly what let ``only()`` and
    ``select_related()`` combine into a full row with no deferral recorded.

    ``field_path`` is ``""`` for the base table. ``row_keys`` are the keys the
    selected columns arrive under in a dict row (``path__column`` for a joined
    table, the bare column for the base one). ``alias``, when set, is the
    sibling attribute a ``join_related()`` mapping attaches the instance to
    instead of overwriting the FK column.
    """

    field_path: str
    model: type
    columns: tuple[str, ...]
    row_keys: tuple[str, ...]
    deferred: DeferredSpec | None
    alias: str | None
    parts: tuple[str, ...]

    def __init__(
        self,
        field_path: str,
        model: type,
        columns: tuple[str, ...],
        row_keys: tuple[str, ...],
        deferred: DeferredSpec | None,
        alias: str | None,
        parts: tuple[str, ...],
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Seven fields, and frozen — so the generated constructor read the same
        shared cell seven times per joined table per query.
        """
        object_setattr(self, "field_path", field_path)
        object_setattr(self, "model", model)
        object_setattr(self, "columns", columns)
        object_setattr(self, "row_keys", row_keys)
        object_setattr(self, "deferred", deferred)
        object_setattr(self, "alias", alias)
        object_setattr(self, "parts", parts)


def _build_deferred_spec(model: type, names: frozenset[str]) -> DeferredSpec | None:
    """Placeholder set for the columns a narrowed query left unloaded.

    Returns None for an empty name set so hydration keeps the full-record fast
    path instead of routing through ``from_partial_record`` for nothing.
    """
    if not names:
        return None
    model_name = model.__name__
    return DeferredSpec(
        names=names,
        placeholders={n: DeferredColumn(model_name, n) for n in names},
    )


def insert_returning_columns(meta, columns: tuple[str, ...]) -> tuple[str, ...]:
    """Columns an INSERT of ``columns`` must read back from the database.

    Every value the database generates for the new row: the SERIAL
    ``auto_field``, plus each ``Field(db_default=...)`` column the INSERT left
    out so PostgreSQL would apply its DEFAULT. Without the second group the
    instance keeps ``None`` for a column that is non-null in the table, and a
    handler returning ``obj.to_dict()`` straight after ``save()`` emits null for
    a value the database already assigned.

    Ordered by the model's own column order (``db_default_columns`` is a
    frozenset, whose iteration order would make the cached statement unstable)
    and deduplicated, since an ``auto_field`` can also be the primary key.

    Shared by the single-row ``Model._insert`` and ``QuerySet.bulk_create``, so
    a bulk-created instance is hydrated exactly like a saved one.
    """
    db_default_cols = meta.db_default_columns
    return_cols: list[str] = []
    if meta.auto_field:
        return_cols.append(meta.auto_field)
    seen = set(return_cols)
    for col in meta.column_names:
        if col in db_default_cols and col not in columns and col not in seen:
            return_cols.append(col)
            seen.add(col)
    return tuple(return_cols)


def file_returning_clause(meta) -> str:
    """`` RETURNING <file columns>`` for a DELETE of a table whose rows name
    stored files: the paths each deleted row held, read by the statement that
    deleted it, so the files removed are exactly the rows'."""
    return " RETURNING " + ", ".join(qi(c) for c in meta.file_columns)


async def _discard_unreferenced_file(
    storage: Storage, db, table: str, columns: tuple[str, ...], path: str
) -> None:
    """Delete one stored file that no row of ``table`` still names.

    Runs after the COMMIT of the delete that let it go. Two rows may name one
    file — an admin "save as new" copies the row, path and all — and the
    delete of one row must not take the other's file, so the file goes only
    when no remaining row names it. One already gone is what was asked for.
    """
    named = " OR ".join(f"{qi(c)} = $1" for c in columns)
    still_named = await db.query_val(
        f"SELECT EXISTS (SELECT 1 FROM {qi(table)} WHERE {named})",  # noqa: S608 — identifiers quoted
        path,
    )
    if still_named:
        return
    with contextlib.suppress(FileNotFoundError, OSError):
        await storage.delete(path)


def _discard_later(
    storage: Storage, db, table: str, columns: tuple[str, ...], path: str
) -> Effect:
    """The effect that discards ``path`` after COMMIT, its arguments bound now.

    Built inside the per-row, per-column loops below, so the values are taken
    as parameters here rather than captured from the loop's variables, which
    the next iteration rebinds before the effect runs.
    """

    async def discard() -> None:
        await _discard_unreferenced_file(storage, db, table, columns, path)

    return discard


async def discard_deleted_row_files(meta, rows, db) -> None:
    """Remove the stored files the deleted ``rows`` named, after COMMIT.

    ``rows`` are what ``file_returning_clause`` returned. Each non-empty path
    is handed to ``defer_effect``: inside a transaction it is deleted when the
    transaction commits and kept when it rolls back — the rollback restores
    the row that names it — and with none open it is deleted now.
    """
    storage = meta.file_storage
    columns = meta.file_columns
    table = meta.table
    for row in rows:
        for column in columns:
            path = row[column]
            if path:
                await defer_effect(
                    _discard_later(storage, db, table, columns, path), db
                )


#: The RETURNING aliases an UPDATE of a file column reads the row's before and
#: after through (PostgreSQL 18's ``RETURNING WITH (OLD AS ..., NEW AS ...)``).
_REPLACED_OLD = "hyper_old"
_REPLACED_NEW = "hyper_new"


def replaced_file_columns(meta, written: Iterable[str]) -> tuple[str, ...]:
    """The file columns among ``written`` — the ones an UPDATE may replace."""
    files = meta.file_columns
    if not files:
        return ()
    return tuple(column for column in files if column in written)


def _replaced_key(which: str, column: str) -> str:
    return f"__{which}_{column}"


def replaced_files_returning(
    columns: tuple[str, ...], returning: Sequence[str] = ()
) -> str:
    """`` RETURNING`` for an UPDATE that writes the file ``columns``.

    Each row comes back with the path each column held before the statement
    and the one it holds after, read by the statement that changed it, beside
    whatever ``returning`` asks for. :func:`discard_replaced_files` reads them.
    """
    parts = [qi(column) for column in returning]
    for column in columns:
        parts.append(
            f"{_REPLACED_OLD}.{qi(column)} AS {qi(_replaced_key(_REPLACED_OLD, column))}"
        )
        parts.append(
            f"{_REPLACED_NEW}.{qi(column)} AS {qi(_replaced_key(_REPLACED_NEW, column))}"
        )
    return (
        f" RETURNING WITH (OLD AS {_REPLACED_OLD}, NEW AS {_REPLACED_NEW}) "
        + ", ".join(parts)
    )


async def discard_replaced_files(
    meta, rows: list[dict[str, BindValue]], columns: tuple[str, ...], db
) -> list[dict[str, BindValue]]:
    """Remove the stored files an UPDATE replaced, after COMMIT.

    ``rows`` are what :func:`replaced_files_returning` returned. A column whose
    path changed let its old file go: it is handed to ``defer_effect`` exactly
    as a deleted row's file is — removed when the transaction commits, kept if
    it rolls back, and kept while any row of the table still names it (a copy
    made by "save as new", a versioned row's history). Returns the rows with
    the before/after columns taken out, as the caller's ``returning`` asked.
    """
    storage = meta.file_storage
    files = meta.file_columns
    table = meta.table
    helper = {
        _replaced_key(which, column)
        for column in columns
        for which in (_REPLACED_OLD, _REPLACED_NEW)
    }
    for row in rows:
        for column in columns:
            previous = row[_replaced_key(_REPLACED_OLD, column)]
            if previous and previous != row[_replaced_key(_REPLACED_NEW, column)]:
                await defer_effect(
                    _discard_later(storage, db, table, files, previous), db
                )
    return [{k: v for k, v in row.items() if k not in helper} for row in rows]


def _validate_alias_name(name: str, *, source: str) -> None:
    """Reject SQL-unsafe alias kwargs at construction.

    Used by annotate/aggregate/alias kwarg paths. Raises ValueError on any
    string containing SQL-control or ASCII/C1 control characters. Empty
    aliases are also rejected.
    """

    validate_identifier(name, kind="alias", source=source)


@dataclass(slots=True)
class CompiledQuery:
    """Typed debug view of a compiled ORM query (task #206).

    Returned by :meth:`QuerySet.to_sql`. Captures the exact SQL and
    parameter list the ORM would send to pg.zig — but without
    executing anything. Useful for:

    - Debugging unexpected `WHERE` compile behavior
    - Verifying `join_related` / `select_related` JOIN emission
    - Inspecting CTE prefix output (`with_cte`)
    - Understanding how `Exists` / `OuterRef` substitution resolved
    - Unit-testing query shape without needing a live DB
    - Copy-pasting the SQL into `psql` for `EXPLAIN ANALYZE`

    Use `str(compiled)` or `compiled.inlined()` to get a preview with
    parameter values substituted inline (for reading only — NEVER
    execute the inlined version, it's not safe against SQL injection
    if any value contains hostile content).
    """

    sql: str
    params: list[Any]
    kind: str  # "SELECT" | "COUNT" | "AGGREGATE" | "UPDATE" | "DELETE"

    def __repr__(self) -> str:
        return (
            f"CompiledQuery(kind={self.kind!r}, "
            f"params={len(self.params)}, sql={self.sql[:60]!r}...)"
        )

    def __str__(self) -> str:
        """Human-readable dump: SQL + numbered params on separate lines."""
        lines = [f"-- {self.kind} ({len(self.params)} params)", self.sql]
        if self.params:
            lines.append("-- params:")
            for i, p in enumerate(self.params, 1):
                lines.append(f"--   ${i} = {p!r}")
        return "\n".join(lines)

    def inlined(self) -> str:
        """Return the SQL with `$N` placeholders replaced by literal
        Python repr of each param.

        **DANGER — read-only preview only.** Do NOT execute the returned
        string; it uses Python `repr()` for values which is not a
        safe SQL literal encoding. Use this only for debugging to get
        a copy-paste-friendly view of what the query LOOKS like when
        hydrated with real values.
        """
        out = self.sql
        # Replace `$N` markers in reverse order so `$10` is substituted
        # before `$1` (otherwise `$1` would partially match `$10`).
        for i in range(len(self.params), 0, -1):
            val = self.params[i - 1]
            if val is None:
                literal = "NULL"
            elif isinstance(val, bool):
                literal = "TRUE" if val else "FALSE"
            elif isinstance(val, (int, float)):
                literal = str(val)
            elif isinstance(val, (list, tuple)):
                literal = repr(list(val))
            else:
                literal = repr(val)
            out = out.replace(f"${i}", literal)
        return out


@dataclass(slots=True)
class _CTEClause:
    """A single WITH clause to prepend to a compiled SELECT.

    Task #197. Raw-SQL body for recursive CTEs that can't be expressed
    via pure ORM constructs (the recursive UNION ALL + self-join is
    inherently raw). Parameter placeholders use `{idx}` — one `{idx}`
    per entry in `params`, substituted left-to-right with consecutive
    `$N` indices at compile time.
    """

    name: str
    body_sql: str
    params: list[Any]
    recursive: bool = False


def _declare_tables(
    carried: tuple[str, ...] | None,
    declared: tuple[str, ...] | list[str] | None,
    source: str,
) -> tuple[str, ...] | None:
    """Add the tables a raw SQL fragment declares it reads to ``carried``.

    None — the fragment declared nothing, or an earlier one did not — means
    the set of tables the queryset reads is unknown from here on.
    """
    if carried is None or declared is None:
        return None
    for table in declared:
        validate_identifier(table, kind="table", source=source)
    return (*carried, *declared) if declared else carried


def _walk_q_for_outerref(q_obj, make_sentinel):
    """Walk a Q tree and replace OuterRef values with raw SQL sentinels.

    Returns a new Q with all OuterRef values substituted. Used by
    `QuerySet._compile_exists_filter` to support OuterRef inside Q
    subexpressions on the inner queryset of an Exists/NotExists
    correlated subquery.
    """
    new_children = []
    for child in q_obj.children:
        if isinstance(child, Q):
            new_children.append(_walk_q_for_outerref(child, make_sentinel))
        else:
            # Q children are (key, value) tuples at the leaf level
            k, v = child
            if isinstance(v, OuterRef):
                new_children.append((k, make_sentinel(v.field)))
            else:
                new_children.append((k, v))
    new_q = Q()
    new_q.children = new_children
    new_q.connector = q_obj.connector
    new_q.negated = q_obj.negated
    return new_q


def _exists_is_cacheable(exists_expr) -> bool:
    """Whether an Exists filter can live in a compiled-SQL cache entry.

    It can when its inner query's own SELECT is one the cache reproduces from
    structure alone — the same test ``_build_select`` applies before it caches:
    no expression annotation and nothing that marked it ``_has_inline_rhs`` (an
    inline right-hand side, a CTE, an uncacheable Exists of its own). An inner
    query that fails it makes the OUTER query uncacheable, because the outer hit
    path would have to reproduce the inner compile it cannot.
    """
    inner = exists_expr.queryset
    if inner._has_inline_rhs:
        return False
    annotations = inner._annotations
    return not (
        annotations and any(isinstance(e, Expression) for e in annotations.values())
    )


def _inner_select_params(inner) -> list[BindValue]:
    """The parameters the inner query's cached SELECT binds, in ``$N`` order.

    Exactly the compiled-SQL hit path of ``_build_select``: the WHERE values,
    then LIMIT, then OFFSET. An ``OuterRef`` is still in the list, standing
    where the inner compile put its sentinel.
    """
    params = inner._collect_where_params()
    if inner._limit is not None:
        params.append(inner._limit)
    if inner._offset is not None:
        params.append(inner._offset)
    return params


def _exists_structural_key(exists_expr) -> tuple:
    """The part of a WHERE fingerprint an Exists/NotExists filter contributes.

    See ``QuerySet._exists_structural_key``.
    """
    return exists_expr.structural_key()


def _collect_exists_params(exists_expr, params: list[BindValue]) -> None:
    """Append an Exists filter's bind values as its compiled SQL numbers them.

    See ``QuerySet._append_exists_params``.
    """
    exists_expr.collect_params(params)


_model_registry_lock = threading.Lock()

# The native WHERE-fingerprint hash, bound once. An extension function is not
# deferred-refcounted the way a Python function is, so loading this name costs a
# reference count — and `_fast_where_key` loads it on the way to every compiled
# SELECT, hit or miss, which is the single hottest load in this module.
_native_where_hash = immortal(_native_where_hash)

# ---------------------------------------------------------------------------
# Compiled SQL cache — stores structural fingerprint → SQL template
# WhereNode tree architecture separates template from values, enabling:
# - Cache HIT: skip SQL string assembly, just collect bind values
# - Cache MISS: compile tree → SQL + params, store in cache
# Thread-safe: reads are lock-free (dict.get), writes use lock
# ---------------------------------------------------------------------------
#
# Every key is a STRING, and that is load-bearing rather than cosmetic: a
# dictionary whose keys are all strings is read through a specialised lookup
# that compares cached hashes and then identity, while a key of any other type
# takes the general path, which reference-counts what it compares. On the
# free-threaded interpreter that reference count is a write to a line every
# thread shares, so the same lookup that scales with threads when the key is
# text does not scale at all when it is a tuple. QuerySet._fast_cache_key
# builds the string; nothing else may put a key of another type in here.
#
# Bound the compiled-SQL caches. In a normal app the number of distinct query
# shapes is finite (one per ORM call site), but shapes that fold variable data
# into the fingerprint (dynamic filter combinations, cardinality-varying IN
# lists) can grow without limit. Each is a bounded map (FIFO,
# `hyperdjango.boundedmap`) held under `_compiled_cache_lock`, its one writer:
# past the bound the oldest shape gives way and is recompiled if it comes
# back, never a recompile storm of every shape at once. Readers take no lock;
# the hit is the map's C `get`, keyed by text as before.
_COMPILED_CACHE_MAX = 8192
_compiled_sql_cache: BoundedMap[str, str] = immortal(BoundedMap(_COMPILED_CACHE_MAX))
_compiled_count_cache: BoundedMap[str, str] = immortal(BoundedMap(_COMPILED_CACHE_MAX))
_compiled_cache_lock = immortal(threading.Lock())

#: Separator between the ORDER BY field names inside a compiled-SQL cache key.
#: A control character on purpose: ``order_by`` validates every field name
#: against the bare-identifier allowlist, so no name that reaches the key can
#: contain this and the join stays readable back apart.
_ORDER_SEP = "\x1f"

#: How many compiled-SQL ENTRIES — key and template together — may ever be
#: pinned in one process.
#:
#: A cache HIT hands back the stored template, and on the free-threaded
#: interpreter that hand-back is a reference count every request thread writes
#: to the same cache line. The template is exactly the kind of object pinning is
#: for — one string per distinct query shape, computed once, read for the life
#: of the process — EXCEPT that this cache is bounded and clears wholesale, and
#: an immortal object is never freed, so a pinned entry that a clear drops is
#: memory the process keeps.
#:
#: The KEY is pinned for the same reason and it is the larger half of the
#: effect. A lookup that does not hit the identity fast path reference-counts
#: the key the table STORES on the way to comparing it, so a shared table whose
#: stored keys are ordinary objects does not scale with threads whatever its
#: keys are made of: measured side by side against a machine control near 6x at
#: eight threads and 8x at twenty-four, the same read over the same table
#: returns 0.60x/0.46x with ordinary string keys and 5.42x/5.65x with pinned
#: ones — and 0.68x/0.60x against 5.89x/6.19x for tuple keys. (An integer key in
#: CPython's small-integer range scales without any help, because those are
#: immortal already; that is the exception that names the rule.)
#:
#: The bound is therefore stated rather than assumed. ``_compiled_pins``
#: only ever rises, so AT MOST this many entries are pinned over the life of the
#: process no matter how often the cache overflows and clears; past the ceiling,
#: entries are stored ordinary and are correct, just contended. The ceiling is
#: the cache's own capacity because a process whose live shape set fits the
#: cache — which is every application whose shapes come from program text rather
#: than from request data — pins each of its shapes exactly once and never
#: reaches it.
_COMPILED_PIN_MAX = _COMPILED_CACHE_MAX

#: Entries pinned so far. Taken only under ``_compiled_cache_lock``, read
#: under it and by :func:`compiled_cache_stats`.
_compiled_pins = immortal(PinBudget(_COMPILED_PIN_MAX))


@dataclass(frozen=True, slots=True)
class CompiledCacheStats:
    """What the compiled-SQL caches hold, for a ceiling check or a report.

    Read on demand. There is deliberately no per-lookup hit/miss counter: a
    counter incremented on the hit path would be a shared write on the very
    path this pinning exists to take shared writes off, which would cost more
    than the number is worth. Entry counts answer the question the ceiling
    needs — how many distinct query shapes a program reaches — and they are free
    to read.
    """

    select_entries: int
    count_entries: int
    pinned: int
    pin_ceiling: int
    capacity: int

    @property
    def pinning_is_open(self) -> bool:
        """Whether a new template would still be pinned."""
        return self.pinned < self.pin_ceiling


def compiled_cache_stats() -> CompiledCacheStats:
    """A snapshot of the compiled-SQL caches and the pin ceiling."""
    with _compiled_cache_lock:
        return CompiledCacheStats(
            select_entries=len(_compiled_sql_cache),
            count_entries=len(_compiled_count_cache),
            pinned=_compiled_pins.pinned,
            pin_ceiling=_compiled_pins.ceiling,
            capacity=_COMPILED_CACHE_MAX,
        )


def _store_compiled(cache: BoundedMap[str, str], key: str, sql: str) -> None:
    """Insert into a compiled-SQL cache under the lock; the map holds its bound.

    The key and the template are both pinned as they are stored, up to
    :data:`_COMPILED_PIN_MAX` entries, so neither the hit path's read of the
    template nor the lookup's comparison against the stored key is a contended
    reference count. Only a genuine insert pins and counts: re-storing a key the
    cache already holds re-stores the same SQL for the same structural
    fingerprint, and the pair already pinned for that key stands.

    The key pinned is the one that goes INTO the table — an insert keeps the key
    object it was given, and a later probe compares a freshly built equal string
    against it, so pinning the caller's object after the store would pin the
    wrong one.
    """
    with _compiled_cache_lock:
        if key not in cache and _compiled_pins.take():
            key = immortal(key)
            sql = immortal(sql)
        cache[key] = sql


def clear_compiled_cache() -> None:
    """Clear the compiled SQL cache. Useful for testing.

    The templates it held stay pinned — there is no un-pin — and
    ``_compiled_pins`` is not reset, which is what keeps the ceiling a
    statement about the process rather than about one cache generation.
    """
    with _compiled_cache_lock:
        _compiled_sql_cache.clear()
        _compiled_count_cache.clear()


# ---------------------------------------------------------------------------
# Result plans — what a cached SELECT's result key is built from
# ---------------------------------------------------------------------------
#
# A query-cache hit needs, besides the bind values and the table versions, two
# things that are fixed for one query SHAPE: the tables the result reads (the
# versions the key carries) and a name for the (model, result shape, SQL) the
# rows were built from. Working out the tables walks the filters, the ordering,
# the joins and the prefetches — 3 µs a hit on one thread, and 29 % of the
# machine's control at 24 threads, the largest single cost of a hit
# (``scripts/bench_query_cache_hit_bisect.py``, ``involved_tables``) — and
# naming the SQL took a digest of its text. Both are properties of the shape,
# so both are worked out once per shape and kept here.
#
# Keyed by result shape, then by the SQL text. On a hit the SQL is the pinned
# template the compiled-SQL cache handed back and the shape is the model's
# pinned ``cache_key_prefix``, so both lookups compare by identity; every
# stored key, inner table and plan is pinned (up to the ceiling, the
# compiled-SQL cache's discipline) so no lookup reference-counts a shared
# object. A plan's ``prefix`` carries a number this process never reuses, so a
# plan forgotten on overflow or on a model registration cannot be confused
# with the one that replaces it: the results stored under the old number are
# simply never asked for again.


@dataclass(frozen=True, slots=True)
class ResultPlan:
    """The fixed half of one query shape's result key.

    ``prefix`` is ``qr<number>`` and a unit separator, the number unique to one
    (model, result shape, SQL) in this process; ``tables`` is every table the
    result reads, in a fixed order, deduplicated.
    """

    prefix: str
    tables: tuple[str, ...]


pin_class(ResultPlan)

#: result shape → SQL text → plan.
_result_plans: dict[str, dict[str, ResultPlan]] = immortal({})
_result_plan_lock = immortal(threading.Lock())
#: Plans held at once, across every shape; past it the store clears.
_RESULT_PLAN_MAX = _COMPILED_CACHE_MAX
#: Plans (with their keys and tables) pinned over the life of the process.
_RESULT_PLAN_PIN_MAX = _COMPILED_CACHE_MAX


@dataclass(slots=True)
class _ResultPlanBook:
    """The plan store's counters, on an object so the module never rebinds a
    global after import. Written only under ``_result_plan_lock``."""

    pins: PinBudget
    #: Plans held now (reset when the store clears).
    entries: int = 0
    #: The last plan number handed out. Only rises.
    serial: int = 0


pin_class(_ResultPlanBook)
_result_book = immortal(_ResultPlanBook(immortal(PinBudget(_RESULT_PLAN_PIN_MAX))))


def _remember_result_plan(shape: str, sql: str, tables: list[str]) -> ResultPlan:
    """The plan for (shape, sql), made and stored if this is the first ask.

    ``tables`` is what ``QuerySet._get_involved_tables`` returned for a
    queryset of this shape and SQL; the plan keeps it as a tuple.
    """
    book = _result_book
    with _result_plan_lock:
        by_sql = _result_plans.get(shape)
        if by_sql is not None:
            plan = by_sql.get(sql)
            if plan is not None:
                return plan
        if book.entries >= _RESULT_PLAN_MAX:
            _result_plans.clear()
            book.entries = 0
            by_sql = None
        book.serial += 1
        plan = ResultPlan(f"qr{book.serial}\x1f", tuple(tables))
        if book.pins.take():
            shape = immortal(shape)
            sql = immortal(sql)
            for table in plan.tables:
                immortal(table)
            immortal(plan.tables)
            immortal(plan.prefix)
            immortal(plan)
            if by_sql is None:
                by_sql = immortal({})
        if by_sql is None:
            by_sql = {}
        _result_plans[shape] = by_sql
        by_sql[sql] = plan
        book.entries += 1
        return plan


def _forget_result_plans() -> None:
    """Drop every plan: the tables a shape reads may have changed.

    Called when a model registers, because a new model can change what a
    relation or a prefetch resolves to — the same reason the reverse-relation
    cache is cleared then.
    """
    with _result_plan_lock:
        _result_plans.clear()
        _result_book.entries = 0


# Per-model answer to "which columns can be NULL" (for exclude()/~Q() NULL
# demotion), read on the compile of every query that negates a condition.
#
# Keyed by the model's ``cache_key_prefix`` — a string unique to one model's
# metadata and pinned with it — and every stored answer is pinned on insert. The
# table is shared by every server thread, and a shared table is only as cheap to
# read as its stored keys and values are to reference-count: keyed by
# ``id(model)`` with ordinary values it measured ten to sixteen per cent of the
# machine's control at twenty-four threads, because the fresh big integer the
# probe builds compares against an ordinary stored integer and the frozenset
# handed back is a shared object every caller increfs. String keys take the
# dictionary's specialised path.
#
# Bounded: one entry per model class, and model classes live for the process
# already (the model registry never forgets one). The pin ceiling keeps that a
# stated bound rather than an assumption — past it answers are stored ordinary.
_nullable_cols_cache: dict[str, frozenset[str]] = immortal({})
_nullable_cols_lock = threading.Lock()
_NULLABLE_PIN_MAX = 4096
_nullable_pins = immortal(PinBudget(_NULLABLE_PIN_MAX))


def _compute_nullable_columns(model) -> frozenset[str]:
    """Column names of ``model`` that can be NULL in the database.

    Mirrors the DDL's NOT NULL inference (see models.generate_ddl): a non-PK,
    non-auto column is nullable when its type annotation permits None OR it has
    a ``default=None``. Used to decide whether a negated exclude()/~Q() leaf
    needs the ``OR col IS NULL`` demotion.

    The annotation reader is the leaf ``model_annotations`` rather than the
    model layer, which is built on this module. The answer is cached per model
    in ``_nullable_cols_cache``, so this runs once per model, not per filter.
    """
    meta = model._meta
    # The model layer's own reader answers what each column was annotated as,
    # so nullability here is decided by the same mapping the DDL was generated
    # from. Field objects still need their own MRO walk (subclass wins).
    annotations = declared_annotations(model)
    field_objs: dict = {}
    for klass in reversed(model.__mro__):
        for name, obj in klass.__dict__.items():
            if isinstance(obj, FieldInfo):
                field_objs[name] = obj

    nullable: set[str] = set()
    for col in meta.column_names:
        fmeta = meta.fields.get(col)
        if fmeta is None or fmeta.primary_key or fmeta.auto:
            continue
        if _annotation_is_nullable(annotations.get(col)):
            nullable.add(col)
            continue
        field_obj = field_objs.get(col)
        if field_obj is not None and field_obj.default is None:
            nullable.add(col)
    return frozenset(nullable)


def _model_nullable_columns(model) -> frozenset[str]:
    """Cached set of ``model``'s nullable DB column names."""
    key = model._meta.cache_key_prefix
    cached = _nullable_cols_cache.get(key)
    if cached is not None:
        return cached
    return _store_nullable_columns(key, _compute_nullable_columns(model))


def _store_nullable_columns(key: str, result: frozenset[str]) -> frozenset[str]:
    """Publish one model's nullable-column answer; pinned under the ceiling.

    Returns the answer the table holds, which is the one a racing thread may
    have published first — both computed the same set from the same class.
    """
    with _nullable_cols_lock:
        present = _nullable_cols_cache.get(key)
        if present is not None:
            return present
        if _nullable_pins.take():
            key = immortal(key)
            result = immortal(result)
        _nullable_cols_cache[key] = result
    return result


def _is_inline_filter_value(value) -> bool:
    """True if ``value`` is inlined into SQL rather than bound as a $N param.

    Covers an F()/expression RHS (rendered as a column reference) and a
    QuerySet/Subquery ``__in`` (rendered as a subselect). Such values make a
    query unsafe for the compiled-SQL fast cache, which re-collects params by
    structural shape and would mis-handle the object.
    """
    if isinstance(value, Expression):
        return True
    # QuerySet duck-type (avoids importing itself); Subquery is caught above.
    return hasattr(value, "_build_select")


def _q_has_inline_value(q) -> bool:
    """True if a Q tree forces the compiled-SQL slow path.

    That is: any leaf value is an inline (non-param) value, OR any leaf key uses
    a value-dependent lookup (vector distance/nearest) whose SQL a shape-keyed
    cache entry would misrepresent.
    """
    for child in q.children:
        if isinstance(child, Q):
            if _q_has_inline_value(child):
                return True
        elif child[0] == EXISTS_KEY:
            # An EXISTS leaf takes part in the cache exactly as a positional
            # Exists filter does: unless its inner query cannot.
            if not _exists_is_cacheable(child[1]):
                return True
        elif _is_inline_filter_value(child[1]) or key_is_value_dependent(child[0]):
            return True
    return False


@dataclass(frozen=True, slots=True, init=False)
class SpannedPK:
    """A ``pk`` alias reached across FK hops, resolved against the far model.

    ``prefix`` is the traversal that reaches the related model, spelled exactly
    as the caller wrote it (``("author",)`` for ``author__pk``) so the JOIN
    machinery and ``_qualify_column`` see the same path they always did.
    ``suffix`` is whatever lookup the caller appended after the alias
    (``("in",)`` for ``author__pk__in``). ``meta`` is the related model's meta,
    which is where the real primary-key column name lives.
    """

    prefix: tuple[str, ...]
    suffix: tuple[str, ...]
    meta: object

    def __init__(
        self, prefix: tuple[str, ...], suffix: tuple[str, ...], meta: object
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, and resolved once per ``pk``-spanning filter key.
        """
        object_setattr(self, "prefix", prefix)
        object_setattr(self, "suffix", suffix)
        object_setattr(self, "meta", meta)


def _spanned_pk(key: str, meta) -> SpannedPK | None:
    """Locate a ``pk`` alias that a relation-spanning key reaches.

    ``author__pk`` and ``author_id__pk__in`` address the PRIMARY KEY OF THE
    RELATED MODEL, so the column they stand for can only be read off that
    model's meta — the base model's has nothing to say about it. Each segment
    before the alias is resolved as an FK hop (accepting both the ``author`` and
    ``author_id`` spellings, like every other spanning path), and the walk stops
    at the first segment that is not a hop.

    Returns None when the key does not reach a ``pk`` alias: no ``pk`` segment,
    a ``pk`` in leading position (that is the single-hop alias, handled
    separately), an unresolvable hop, or a related model that declares a real
    column named ``pk`` — which owns the name, exactly as it does on the base
    model.
    """
    parts = key.split("__")
    current_meta = meta
    prefix: list[str] = []
    for i, part in enumerate(parts):
        if part == "pk" and i > 0:
            if "pk" in current_meta.column_names:
                return None
            return SpannedPK(
                prefix=tuple(prefix),
                suffix=tuple(parts[i + 1 :]),
                meta=current_meta,
            )
        fields = current_meta.fields
        field_meta = fields.get(part)
        if (field_meta is None or not field_meta.foreign_key) and (
            f"{part}_id" in fields
        ):
            field_meta = fields[f"{part}_id"]
        if field_meta is None or not field_meta.foreign_key:
            return None
        related = _get_model_by_table(field_meta.foreign_key)
        if related is None:
            return None
        prefix.append(part)
        current_meta = related._meta
    return None


def _is_pk_alias(key: str, meta) -> bool:
    """True if ``key`` addresses a primary key through the ``pk`` alias.

    Either directly on this model (``pk``, ``pk__gt``) or across FK hops
    (``author__pk``, ``author_id__pk__in``), in which case the alias belongs to
    the model at the far end of the traversal. A model that actually declares a
    column named ``pk`` owns the name — the alias never shadows a real column,
    at either end.
    """
    if key == "pk" or key.startswith("pk__"):
        return "pk" not in meta.column_names
    if "__pk" not in key:
        return False
    return _spanned_pk(key, meta) is not None


def _reject_unresolvable_pk_suffix(
    key: str, suffix: tuple[str, ...], prefix: str, pk_field: str
) -> None:
    """Refuse a ``pk__…`` suffix that cannot mean anything.

    ``pk`` stands for a COLUMN, so the only parts that may follow it are
    transforms and, in final position, a lookup — ``pk__in``, ``pk__gt``,
    ``author__pk__isnull``. Anything else is read by the lookup resolver as a
    further column name under the primary-key column, which cannot exist:
    ``author__pk__name`` was rewritten to ``author__id__name`` and handed on,
    where it became an obscure failure far from the filter that wrote it.
    Reject it here, naming the path and the part that has no meaning.
    """
    if not suffix:
        return
    lookups, transforms = _lookup_registry_snapshots()
    last = len(suffix) - 1
    for i, part in enumerate(suffix):
        if part in transforms or (i == last and part in lookups):
            continue
        raise ValueError(
            f"Cannot resolve {key!r}: {part!r} is neither a lookup nor a "
            f"transform. {prefix}pk stands for the column {pk_field!r}, so only "
            f"a lookup (e.g. {prefix}pk__in) or a transform may follow it."
        )


def _pk_alias_target(key: str, meta) -> SpannedPK:
    """The model a ``pk`` alias key addresses, the hops before it and the rest.

    ``pk__gt`` addresses ``meta``'s own primary key with nothing before it;
    ``author__pk__in`` addresses the author's, after the ``author`` hop. The
    caller has established that ``key`` is a pk alias (``_is_pk_alias``).
    """
    if key == "pk" or key.startswith("pk__"):
        return SpannedPK(prefix=(), suffix=tuple(key.split("__")[1:]), meta=meta)
    return _spanned_pk(key, meta)


def _pk_alias_column_key(key: str, meta) -> str:
    """``key`` with its ``pk`` alias replaced by the column it stands for.

    The reading of a key that names no value — a ``When`` condition, an
    ``F()`` a statement binds — where ``filter()`` rewrites the condition at
    its entry instead (``_resolve_pk_condition``). ``author__pk__gt`` is
    ``author__id__gt``. A composite primary key is no one column, so a key
    read as one column cannot stand for it; it is refused by name.
    """
    target = _pk_alias_target(key, meta)
    target_meta = target.meta
    prefix = f"{'__'.join(target.prefix)}__" if target.prefix else ""
    if target_meta.is_composite_pk:
        members = target_meta.pk_fields
        raise ValueError(
            f"{key!r} names the composite primary key ({', '.join(members)}), "
            f"which is not one column; name the member columns, e.g. "
            f"{prefix}{members[0]}=..., {prefix}{members[1]}=...."
        )
    _reject_unresolvable_pk_suffix(key, target.suffix, prefix, target_meta.pk_field)
    return "__".join((*target.prefix, target_meta.pk_field, *target.suffix))


def _resolve_pk_condition(key: str, value: BindValue, meta):
    """Resolve the ``pk`` alias in one condition against the real PK column.

    Returns the rewritten ``(key, value)`` pair for a single-column primary key.
    For a composite primary key ``pk=(a, b)`` becomes a Q AND-group over the
    member columns, which is the row-value comparison written out — PostgreSQL
    plans it against the same index. Any other composite form is rejected with
    a message naming the members, because there is no single column for the
    alias to stand for.

    A relation-spanning key resolves against the model at the far end of the
    traversal and keeps its prefix, so ``author__pk=1`` becomes ``author__id=1``
    and rides the FK-span machinery that key would have used anyway. The
    composite rules are identical there, applied to the far model's members.

    Whatever follows the alias must be a lookup or a transform, because ``pk``
    resolves to a column and nothing can be traversed past one.
    """
    target = _pk_alias_target(key, meta)
    target_meta = target.meta
    path = target.prefix
    suffix = target.suffix

    prefix = f"{'__'.join(path)}__" if path else ""

    if not target_meta.is_composite_pk:
        _reject_unresolvable_pk_suffix(key, suffix, prefix, target_meta.pk_field)
        return ("__".join((*path, target_meta.pk_field, *suffix)), value)

    members = target_meta.pk_fields
    if suffix:
        raise ValueError(
            f"{key!r} is not supported on the composite primary key "
            f"({', '.join(members)}). Filter the member columns directly, "
            f"e.g. filter({prefix}{members[0]}=..., {prefix}{members[1]}=...)."
        )
    if not isinstance(value, (tuple, list)) or len(value) != len(members):
        raise ValueError(
            f"{prefix}pk= on a composite primary key needs a {len(members)}-tuple "
            f"in ({', '.join(members)}) order, got {value!r}."
        )
    return Q(**{f"{prefix}{member}": v for member, v in zip(members, value)})


def _translate_custom_condition(
    key: str, value: BindValue, custom_cols: dict[str, CustomField]
) -> BindValue:
    """Put one filter value into the form its custom-field column stores.

    A column declared with ``create_field(...)`` holds the form its own field
    says it holds, and the WHERE clause is no exception: the database compares
    the bound value against what is IN the column, so a value that never went
    through the field's outbound translation is compared against a different
    encoding of itself. ``filter(email="A@EXAMPLE.COM")`` missed a row stored
    as ``A@example.com``; ``filter(duration=timedelta(hours=1))`` compared a
    Python object against an ``interval``; and the write path had done this
    translation since it was written, so the two halves of one column
    disagreed and neither of them raised.

    This runs at the ``filter()``/``exclude()``/``Q()`` entry — beside the
    ``pk`` resolution and the ``__in`` materialization, and for the same
    reason. The condition is stored translated, so the compiled-SQL cache key
    is computed from the same shape as before, the cache HIT path binds the
    already-translated value it finds in the stored condition, and the MISS
    path compiles from that same condition. Translating in either path alone
    would leave the other binding the untranslated form, and translating twice
    is not harmless: a field's outbound translation need not be idempotent.

    The lookup decides whether a value is translated at all, and the field
    decides whether the lookup may be asked of its column — both in
    ``fields.py``, which is where a field's stored form is defined.

    An inline right-hand side — an ``F()`` naming another column, a QuerySet
    compiled into a subselect — is SQL, not a value. It is left alone, exactly
    as ``update()`` leaves an expression alone: the columns it reads already
    hold the stored form.

    The column path is resolved against the filtered model only. A
    relation-spanning key (``author__email``) names a column of the model at
    the far end of the hop, whose translation is not this model's to apply.
    """
    parts = split_lookup_key(key)
    if len(parts.column_path) != 1:
        return value
    custom = custom_cols.get(parts.column_path[0])
    if custom is None:
        return value
    check_lookup_supported(
        custom, parts.column_path[0], parts.lookup, bool(parts.transforms)
    )
    if _is_inline_filter_value(value):
        return value
    return lookup_value_to_db(custom, parts.lookup, value)


@dataclass(frozen=True, slots=True, init=False)
class ReverseRelation:
    """A foreign key on another model, seen from the model it points at.

    ``Book.author_id → authors`` is, from ``Author``, the reverse relation
    ``name`` (``book``/``books``/``book_set``, or the FK's ``related_name``):
    ``model`` is ``Book``, ``fk_column`` is ``author_id`` and
    ``target_column`` is the ``Author`` column the key holds (its primary key
    unless the key names another column).
    """

    name: str
    model: type
    fk_column: str
    target_column: str

    def __init__(
        self, name: str, model: type, fk_column: str, target_column: str
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Built per reverse traversal and prefetch resolution; the generated
        frozen constructor reads a closure cell per construction (see
        ``LookupKeyParts``).
        """
        object_setattr(self, "name", name)
        object_setattr(self, "model", model)
        object_setattr(self, "fk_column", fk_column)
        object_setattr(self, "target_column", target_column)


pin_class(ReverseRelation)

# Found reverse relations, keyed by the parent model's cache-key prefix and the
# name asked for. Cleared whenever a model registers, because a new model can
# add a relation or make a name ambiguous. A name that resolves to nothing is
# not remembered: those come from mistakes, and from request data a REST filter
# passes through, and must not grow the table.
_reverse_relation_cache: dict[str, ReverseRelation] = {}


def _fk_target(foreign_key: str) -> tuple[str, str]:
    """``(table, column)`` of a foreign key declaration; column "" = the pk."""
    table, _, column = foreign_key.partition(".")
    return table, column


def _scan_reverse_relation(model: type, name: str) -> ReverseRelation | None:
    """Every registered foreign key that points at ``model`` under ``name``.

    A key is named by its ``related_name`` when it declares one, and otherwise
    by the default names of its model (``book``, ``books``, ``book_set`` for
    ``Book``) — Django's rule, so two keys from one model to this one are told
    apart by their related names. A model may also map names to related models
    in a ``_reverse_relations`` class attribute; the key is then that model's
    one key to this table (or the one whose related_name is ``name``). Two
    matches are ambiguous and refused by name rather than resolved by
    registration order.
    """
    parent_table = model._meta.table
    pk_field = model._meta.pk_field
    # dynamic-attr: optional class-level name → related model map a model may declare; absent on ordinary models
    declared = getattr(model, "_reverse_relations", None)
    if declared and name in declared:
        cls = declared[name]
        keys = [
            (fname, fmeta)
            for fname, fmeta in cls._meta.fields.items()
            if fmeta.foreign_key and _fk_target(fmeta.foreign_key)[0] == parent_table
        ]
        if len(keys) > 1:
            keys = [k for k in keys if k[1].related_name == name]
        if len(keys) == 1:
            fname, fmeta = keys[0]
            column = _fk_target(fmeta.foreign_key)[1]
            return ReverseRelation(name, cls, fname, column or pk_field)
        raise ValueError(
            f"{model.__name__}._reverse_relations maps {name!r} to "
            f"{cls.__name__}, which has {'no' if not keys else 'more than one'} "
            f"foreign key to {parent_table!r} under that name."
        )
    with _model_registry_lock:
        candidates = list(_model_registry.values())
    found: list[ReverseRelation] = []
    for cls in candidates:
        lower = cls.__name__.lower()
        named_by_default = name in (lower, f"{lower}s", f"{lower}_set")
        for fname, fmeta in cls._meta.fields.items():
            if not fmeta.foreign_key:
                continue
            table, column = _fk_target(fmeta.foreign_key)
            if table != parent_table:
                continue
            related_name = fmeta.related_name
            if related_name == name or (related_name is None and named_by_default):
                found.append(ReverseRelation(name, cls, fname, column or pk_field))
    if not found:
        return None
    if len(found) > 1:
        spelled = ", ".join(f"{r.model.__name__}.{r.fk_column}" for r in found)
        raise ValueError(
            f"{name!r} names more than one reverse relation of "
            f"{model.__name__} ({spelled}). Give each foreign key a distinct "
            f"related_name and use that name."
        )
    return found[0]


def reverse_relation(model: type, name: str) -> ReverseRelation | None:
    """The reverse relation ``name`` of ``model``, or None.

    The one authority for reverse relation names: a filter that traverses one
    (``Author.objects.filter(book__title=...)``) and ``prefetch_related`` both
    ask here, so a name means the same foreign key to each.
    """
    key = f"{model._meta.cache_key_prefix}\x1f{name}"
    found = _reverse_relation_cache.get(key)
    if found is not None:
        return found
    found = _scan_reverse_relation(model, name)
    if found is not None:
        with _model_registry_lock:
            _reverse_relation_cache[key] = found
    return found


def _key_column_parts(model: type, parts: list[str]) -> int:
    """How many leading parts of a filter key name its column, on ``model``.

    The first part always does. After a foreign key, the next part is a
    column of the related model — and so part of the column path, whatever
    else the word may mean — when that model declares it (as a field or as a
    foreign key's shorthand): the rule the JOIN builder and the key classifier
    apply, so ``author__year`` joins the author and reads its ``year`` column.
    Anything else after a foreign key is a lookup or transform on the key's
    own column (``author_id__in``).
    """
    fields = model._meta.fields
    fmeta = fields.get(parts[0])
    if fmeta is None or not fmeta.foreign_key:
        shorthand = fields.get(f"{parts[0]}_id")
        if shorthand is not None and shorthand.foreign_key:
            fmeta = shorthand
    count = 1
    last = len(parts)
    while count < last and fmeta is not None and fmeta.foreign_key:
        related = _get_model_by_table(fmeta.foreign_key)
        if related is None:
            break
        related_fields = related._meta.fields
        following = parts[count]
        nxt = related_fields.get(following)
        if nxt is None:
            nxt = related_fields.get(f"{following}_id")
            if nxt is None or not nxt.foreign_key:
                break
        count += 1
        fmeta = nxt
    return count


def _split_model_key(model: type, key: str) -> LookupKeyParts:
    """``split_lookup_key`` with the column parts ``model`` names counted.

    A ``pk`` alias is read as the primary-key column it stands for, on this
    model or across hops (``author__pk`` is ``author__id``) — the reading
    ``filter()`` gives it at its entry, so a ``When`` condition, which no entry
    rewrites, means the same column a filter would.
    """
    meta = model._meta
    if _is_pk_alias(key, meta):
        key = _pk_alias_column_key(key, meta)
    if "__" not in key:
        return split_lookup_key(key)
    return split_lookup_key(key, _key_column_parts(model, key.split("__")))


def model_key_splitter(model: type) -> types.FunctionType:
    """How the statements over ``model`` read a filter key (see
    ``lookups.split_lookup_key``): every resolver the query compiler calls is
    handed this, so a key means the same column in WHERE, HAVING, a Q, a
    When and an exclude().

    Built ONCE per model, where the class is made, and pinned there with its
    cells (``TableMeta.key_splitter``); a query reads that. Built per
    statement it stored a new reference to ``_split_model_key``, one shared
    function, and the base WHERE tree ran at 0.25x across twenty-four
    threads. A closure rather than a ``functools.partial``: on 3.15 a
    shared partial serialises its callers (``immortal.bind``)."""

    def split(key: str) -> LookupKeyParts:
        return _split_model_key(model, key)

    return split


def _model_column(
    model: type,
    col: str,
    *,
    table_alias: str | None,
    join_aliases: dict[str, str],
    annotation_aliases: frozenset[str],
) -> str:
    """The reference a column path an expression names has in one statement.

    ``lookups._qualify_column`` with the model's reading of a ``pk`` alias:
    ``F("pk")``, ``Count("pk")`` and ``F("author__pk")`` in an annotation or
    an aggregate name the primary-key column they stand for, as ``filter()``
    reads them. Rendered as written, ``pk`` was an undefined column. A
    composite primary key is no one column and is refused by name
    (``_pk_alias_column_key``). An annotation alias is its own name.
    """
    if col not in annotation_aliases and _is_pk_alias(col, model._meta):
        col = _pk_alias_column_key(col, model._meta)
    return _lookup_qualify_column(col, table_alias, join_aliases, annotation_aliases)


@dataclass(frozen=True, slots=True, init=False)
class ModelColumnScope(ColumnScope):
    """The scope an annotation or an aggregate over ``model`` binds in.

    ``column`` is ``_model_column`` over the fields this scope carries:
    ``column_table`` is the alias a column is qualified with (None renders it
    as written, the base table alone), which is not always ``table`` — a
    statement over the base table alone still compiles its ``When``
    conditions against ``table``. The statement builds no callable to carry
    them (docs/performance-ramp.md rule 18).
    """

    model: type
    column_table: str | None

    def __init__(
        self,
        table: str,
        join_aliases: dict[str, str],
        annotation_aliases: frozenset[str],
        split: Callable[[str], LookupKeyParts] | None,
        model: type,
        column_table: str | None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: a
        generated frozen constructor reads a closure cell per construction."""
        object_setattr(self, "table", table)
        object_setattr(self, "join_aliases", join_aliases)
        object_setattr(self, "annotation_aliases", annotation_aliases)
        object_setattr(self, "split", split)
        object_setattr(self, "model", model)
        object_setattr(self, "column_table", column_table)

    def column(self, path: str) -> str:
        return _model_column(
            self.model,
            path,
            table_alias=self.column_table,
            join_aliases=self.join_aliases,
            annotation_aliases=self.annotation_aliases,
        )


# Built by every statement that reads an aggregate or an annotation (rule 7).
pin_class(ModelColumnScope)


def _exists_compiler(queryset: QuerySet, outer_table: str) -> Callable[..., WhereNode]:
    """How a Q compiles a correlated EXISTS leaf against ``outer_table``.

    Built per statement that holds one, its arguments taken as parameters so
    nothing the caller rebinds later reaches it. A closure that calls the
    method, not a ``functools.partial`` of the bound method: on 3.15 the
    partial takes references on what it holds every call, and the bound
    method stored in it is one more on the shared function — 24 % of the
    control at twenty-four threads, the closure 107 %
    (docs/performance-ramp.md rule 18).
    """

    def compile_exists(exists: Exists, *, negate: bool) -> WhereNode:
        return queryset._compile_exists_filter(exists, outer_table, negate=negate)

    return compile_exists


def _is_m2m_descriptor(model: type, name: str) -> bool:
    """True if ``name`` is a ManyToManyField descriptor on ``model``."""
    # dynamic-attr: probing the model class for a relation attribute named by a runtime filter-key segment, to detect an M2M descriptor
    desc = getattr(model, name, None)
    # dynamic-attr: `_is_m2m` is a marker present only on ManyToManyField descriptors, absent on ordinary fields/attributes
    return desc is not None and getattr(desc, "_is_m2m", False)


# Every model's ``TableMeta.condition_keys`` that holds an answer, so a model
# registration can forget them all: a new model can add a reverse relation or
# make a reverse name ambiguous. Filter keys come from program text, so each
# table is small and stable; a key that fails to resolve raises and is never
# stored. Keys and answers are pinned as they are stored — filter() reads the
# table on every call that names such a key, on every thread — up to a
# process-wide ceiling. Each table is a bounded map (``new_condition_keys``,
# FIFO) written under ``_model_registry_lock``: past the bound the oldest key
# gives way and is resolved again if it comes back.
_condition_key_tables: list[BoundedMap[str, str]] = []
CONDITION_KEYS_PER_MODEL_MAX = 1024
_CONDITION_KEY_PIN_MAX = 8192
_condition_key_pins = immortal(PinBudget(_CONDITION_KEY_PIN_MAX))


def new_condition_keys() -> BoundedMap[str, str]:
    """A model's ``TableMeta.condition_keys``: bounded, oldest key first out."""
    return BoundedMap(CONDITION_KEYS_PER_MODEL_MAX)


def _store_condition_key(meta, key: str, answer: str) -> None:
    table = meta.condition_keys
    with _model_registry_lock:
        present = key in table
        if not table:
            _condition_key_tables.append(table)
        if not present and _condition_key_pins.take():
            key = immortal(key)
            answer = immortal(answer)
        table[key] = answer


def _unique_keys(meta) -> list[tuple[frozenset[str], bool]]:
    """Every column set this table holds unique, each with whether a NULL in it
    collides with a NULL: the primary key (never NULL, so it always collides),
    each ``unique=True`` column, each ``Meta.unique_together`` tuple or
    ``Unique`` (colliding when declared ``nulls_distinct=False``) and each
    unique column index with no predicate. A PARTIAL unique index constrains
    only the rows its predicate holds for, so it is not here: it covers a
    lookup only when the lookup pins the predicate
    (:func:`_partial_unique_keys`, :func:`_lookup_pins`)."""
    keys = [(frozenset(meta.pk_fields), True)]
    keys.extend(
        (frozenset((name,)), False) for name, f in meta.fields.items() if f.unique
    )
    keys.extend(
        (frozenset(t), tuple(t) in meta.nulls_not_distinct)
        for t in meta.unique_together
    )
    keys.extend(
        (frozenset(f.lstrip("-") for f in idx.fields), False)
        for idx in meta.indexes
        if idx.unique and idx.fields and not idx.expressions and idx.where is None
    )
    return keys


def _partial_unique_keys(meta) -> list[tuple[frozenset[str], str]]:
    """Every partial unique column index: its columns and its predicate."""
    return [
        (frozenset(f.lstrip("-") for f in idx.fields), idx.where)
        for idx in meta.indexes
        if idx.unique and idx.fields and not idx.expressions and idx.where is not None
    ]


#: One conjunct of a partial index's predicate this check can read: a column
#: (optionally quoted), then IS [NOT] NULL, = a literal, or IN a literal list.
_PREDICATE_TERM = immortal(
    re.compile(
        r'\s*(?P<not>NOT\s+)?"?(?P<col>[a-z_][a-z0-9_]*)"?\s*'
        r"(?:(?P<isnull>IS\s+(?P<isnot>NOT\s+)?NULL)"
        r"|=\s*(?P<eq>'(?:[^']|'')*'|-?\d+|TRUE|FALSE)"
        r"|IN\s*\((?P<inlist>[^()]*)\))?\s*\Z",
        re.IGNORECASE,
    )
)
_PREDICATE_AND = immortal(re.compile(r"\s+AND\s+", re.IGNORECASE))
_PREDICATE_LITERAL = immortal(
    re.compile(r"\s*('(?:[^']|'')*'|-?\d+|TRUE|FALSE)\s*\Z", re.IGNORECASE)
)


def _literal(text: str) -> bool | str | int:
    """A predicate literal as the Python value a lookup would hold."""
    upper = text.upper()
    if upper == "TRUE":
        return True
    if upper == "FALSE":
        return False
    if text.startswith("'"):
        return text[1:-1].replace("''", "'")
    return int(text)


def _pinned_equal(value: object, literal: bool | str | int) -> bool:
    """Whether a lookup value is the predicate's literal (an enum by its
    ``.value``; a bool never equals an int)."""
    if isinstance(value, enum.Enum):
        value = value.value
    if isinstance(value, bool) or isinstance(literal, bool):
        return type(value) is type(literal) and value == literal
    return value == literal


def _lookup_pins(meta, predicate: str, lookup: dict[str, object]) -> bool:
    """Whether every row a create from ``lookup`` writes satisfies the partial
    index predicate: each AND-ed term names a lookup column and the lookup's
    value makes it true. A term this cannot read (an OR, a function, a
    comparison other than = / IN / IS NULL) does not count as pinned."""
    values = {
        column: value
        for key, value in lookup.items()
        if (column := _lookup_column(meta, key)) is not None
    }
    for term in _PREDICATE_AND.split(predicate.strip().strip("()")):
        match = _PREDICATE_TERM.match(term)
        if match is None or match["col"] not in values:
            return False
        value = values[match["col"]]
        if match["isnull"]:
            holds = (value is not None) if match["isnot"] else (value is None)
        elif match["eq"] is not None:
            holds = value is not None and _pinned_equal(value, _literal(match["eq"]))
        elif match["inlist"] is not None:
            literals = [
                _PREDICATE_LITERAL.match(item) for item in match["inlist"].split(",")
            ]
            holds = (
                value is not None
                and all(literal is not None for literal in literals)
                and any(_pinned_equal(value, _literal(lit[1])) for lit in literals)
            )
        else:
            # A bare column (``is_current``) or ``NOT is_current``.
            holds = value is (match["not"] is None)
        if not holds:
            return False
    return True


def _lookup_column(meta, key: str) -> str | None:
    """The column an equality lookup key names, or None for anything else."""
    name = key.removesuffix("__exact")
    if name == "pk":
        pks = meta.pk_fields
        return pks[0] if len(pks) == 1 else None
    return name if name in meta.fields else None


def _require_race_safe_lookup(model: type, lookup: dict[str, object], verb: str):
    """Refuse a get-or-create lookup no unique key of the table covers.

    A lookup that passes ``None`` for a column writes a NULL there, and a
    UNIQUE whose NULLs are distinct (PostgreSQL's default) never refuses a row
    holding one: such a key covers the lookup only when it was declared
    ``Unique(..., nulls_distinct=False)``. Which columns are ``None`` is part
    of the remembered signature.

    Answered once per model and lookup shape and remembered on the table
    metadata, so the check on every later call is one join and one dict read.
    """
    meta = model._meta
    signature = ",".join(
        key if lookup[key] is not None else f"{key}=None" for key in sorted(lookup)
    )
    table = meta.race_safe_lookups
    if signature in table:
        return
    columns = {_lookup_column(meta, key) for key in lookup}
    nulls = {
        _lookup_column(meta, key) for key, value in lookup.items() if value is None
    }
    scope = meta.row_scope_column
    if scope is not None:
        # A scoped queryset filters by the scope and the insert is stamped with
        # it, so the scope column is part of the lookup the database sees.
        columns.add(scope)
    if None not in columns and any(
        key <= columns and (collides or not key & nulls)
        for key, collides in _unique_keys(meta)
    ):
        table[immortal(signature)] = True
        return
    # A partial unique index covers the lookup only when the lookup's values
    # make its predicate hold for the row the create writes — answered per
    # call (it depends on the values, not the shape), never remembered.
    if None not in columns and any(
        key <= columns and not key & nulls and _lookup_pins(meta, where, lookup)
        for key, where in _partial_unique_keys(meta)
    ):
        return
    null_note = (
        f" (a unique key holding the NULL of {sorted(nulls)} refuses nothing "
        f"unless it is declared Unique(..., nulls_distinct=False))"
        if nulls
        else ""
    )
    partial = [where for _, where in _partial_unique_keys(meta)]
    partial_note = (
        f" (a partial unique index covers only rows its predicate holds for — "
        f"{partial} — and the lookup's values do not pin it)"
        if partial
        else ""
    )
    raise RaceUnsafeLookupError(
        f"{model.__name__}.objects.{verb}() looked up by "
        f"{sorted(lookup)}, and no primary key, unique field, unique_together "
        f"or unique index of {model.__name__} lies within those fields{null_note}"
        f"{partial_note} — two concurrent calls would each create a row. Add a "
        f"unique constraint over the lookup fields, or read with "
        f"select_for_update() inside a transaction and create there."
    )


def _refuse_past_column(key: str, rest: list[str], model: type, column: str) -> None:
    """Refuse anything after a column that is not a transform or a lookup."""
    lookups = _lookup_registry.snapshot()
    xforms = _transform_registry.snapshot()
    last = len(rest) - 1
    for i, part in enumerate(rest):
        if part in xforms or (i == last and part in lookups):
            continue
        retired = RETIRED_LOOKUPS.get(part) if i == last else None
        if retired is not None:
            raise ValueError(
                f"Cannot resolve {key!r}: {part!r} is not a lookup; {retired}."
            )
        raise ValueError(
            f"Cannot resolve {key!r}: {part!r} follows the column {column!r} of "
            f"{model.__name__}, and it is neither a field reached through a "
            f"relation nor a lookup or transform."
        )


def _walk_condition_key(key: str, model: type) -> str:
    """Resolve a condition key hop by hop; refuse, by name, what does not exist.

    Returns "" when the key compiles as written, or the first hop of a path
    that crosses a reverse relation (which ``filter()`` rewrites into a
    correlated EXISTS). A part is a hop into the related model only when the
    part after it names something ON that model — a field, the shorthand of a
    foreign key, its pk alias or one of its reverse relations — the rule the
    JOIN builder applies; anything else after a column must be a transform or a
    lookup.
    """
    lookups = _lookup_registry.snapshot()
    xforms = _transform_registry.snapshot()
    parts = key.split("__")
    last = len(parts) - 1
    current = model
    first_hop = ""
    for i, part in enumerate(parts):
        meta = current._meta
        fields = meta.fields
        fmeta = fields.get(part)
        if fmeta is None:
            shorthand = fields.get(f"{part}_id")
            if shorthand is not None and shorthand.foreign_key:
                fmeta = shorthand
        if fmeta is None:
            if part == "pk" and "pk" not in meta.column_names:
                _refuse_past_column(key, parts[i + 1 :], current, meta.pk_field)
                return ""
            if part in lookups or part in xforms:
                raise ValueError(
                    f"Cannot resolve {key!r}: it names no column before the "
                    f"lookup {part!r}."
                )
            if reverse_relation(current, part) is not None:
                return first_hop or part
            if _is_m2m_descriptor(current, part):
                raise NotImplementedError(
                    f"Relation-spanning across the many-to-many field "
                    f"'{part}' (in filter {key!r}) is not supported. Query the "
                    f"related model directly, or use `field__in=<QuerySet>` "
                    f"against the target's PKs."
                )
            raise ValueError(
                f"Cannot resolve {key!r}: {part!r} is not a field, a foreign "
                f"key or a reverse relation of {current.__name__} (fields: "
                f"{', '.join(sorted(fields))})."
            )
        if i == 0:
            first_hop = fmeta.name
        elif i == last and part in lookups:
            # A column across a relation named like a lookup: the key splits
            # it as the column (fields first), but the compiled-SQL hit path
            # binds a key's value by its final word, which it would read as
            # that lookup. Spelled with its lookup, the two agree.
            raise ValueError(
                f"Cannot resolve {key!r}: {part!r} is a column of "
                f"{current.__name__} and also the name of a lookup. Write "
                f"{key + '__exact'!r} to compare the column, or "
                f"{'__'.join(parts[:i]) + '__pk__' + part!r} for the lookup on "
                f"the relation's key."
            )
        if fmeta.foreign_key and i < last:
            related = _get_model_by_table(fmeta.foreign_key)
            if related is None:
                raise ValueError(
                    f"Cannot resolve {key!r}: {current.__name__}.{fmeta.name} "
                    f"points at {fmeta.foreign_key!r}, which no registered model "
                    f"describes."
                )
            following = parts[i + 1]
            related_fields = related._meta.fields
            if (
                following in related_fields
                or f"{following}_id" in related_fields
                or following == "pk"
            ):
                current = related
                continue
            if following not in lookups and following not in xforms:
                if reverse_relation(related, following) is not None:
                    return first_hop
                raise ValueError(
                    f"Cannot resolve {key!r}: {following!r} is not a field, a "
                    f"foreign key or a reverse relation of {related.__name__}, "
                    f"nor a lookup or transform on {current.__name__}."
                    f"{fmeta.name} (fields of {related.__name__}: "
                    f"{', '.join(sorted(related_fields))})."
                )
        _refuse_past_column(key, parts[i + 1 :], current, fmeta.name)
        return ""
    return ""


def _classify_condition_key(
    key: str, model: type, annotations: dict[str, Expression | str]
) -> str:
    """What a filter()/exclude()/Q key means, decided when it is written.

    "" — it compiles as written: a column, a column with lookups/transforms, a
    forward foreign-key traversal, the pk alias, an annotation alias. Otherwise
    the first hop of a path that crosses a reverse relation, which the caller
    rewrites into a correlated EXISTS. A key that names nothing is refused
    here, by name, instead of reaching the database as an undefined column.

    Callers test ``key in meta.fields`` and ``meta.condition_keys`` first, so
    this runs once per distinct key of a model; its answer is remembered
    there. An annotation alias is answered without being remembered — it
    resolves only on a queryset that carries that annotation.
    """
    meta = model._meta
    fields = meta.fields
    if key in fields:
        return ""
    answer = meta.condition_keys.get(key)
    if answer is not None:
        return answer
    if annotations:
        sep = key.find("__")
        head = key[:sep] if sep > 0 else key
        if head not in fields and head in annotations:
            return ""
    answer = _walk_condition_key(key, model)
    _store_condition_key(meta, key, answer)
    return answer


def _refuse_rhs_columns(
    qs: QuerySet, values: list[BindValue], qs_args: tuple[Q | Exists, ...]
) -> None:
    """Resolve every column an F()/expression right-hand side names, now.

    ``filter(price__gt=F("author__min_price"))`` compiles the right-hand side
    against the same joins as the left, so its column must resolve on the
    model the same way: a column, a forward traversal (joined for it), or an
    annotation. A path across a reverse relation would need a join that
    multiplies the filtered rows, and a name that resolves to nothing would
    reach the database as an undefined column; both are refused here, by
    name, when the condition is written. Only a queryset holding an inline
    right-hand side calls this.
    """
    model = qs._model
    fields = model._meta.fields

    def check(value: BindValue) -> None:
        if not isinstance(value, Expression) or isinstance(value, Subquery):
            return
        for path in value.column_paths():
            if path in fields:
                continue
            if _classify_condition_key(path, model, qs._annotations):
                raise NotImplementedError(
                    f"F({path!r}) on the right of a condition crosses a reverse "
                    f"relation of {model.__name__}; each row would compare "
                    f"against many related rows. Compare inside an Exists over "
                    f"the related model, with OuterRef(...) for this row."
                )

    def walk(q: Q) -> None:
        for child in q.children:
            if isinstance(child, Q):
                walk(child)
            elif child[0] != EXISTS_KEY:
                check(child[1])

    for value in values:
        check(value)
    for arg in qs_args:
        if isinstance(arg, Q):
            walk(arg)


def _refuse_reverse_projection(qs: QuerySet, name: str, source: str) -> None:
    """Refuse an ordering or projection that crosses a reverse relation.

    ``order_by("book__title")`` or ``values("book__title")`` on an author
    reads a column of a many-valued relation: joined, every author would come
    back once per book (and the one with none once, as NULL), which no filter
    of the query asked for and count() would not agree with. It is refused
    when it is written, naming the path, rather than compiled into a column
    of the base table the database then rejects.

    Callers test the model's own columns first — the common case, one
    membership test — and ask here about anything else. A name whose head is a
    field (a forward traversal) is resolved by the key classifier, memoised per
    model; one whose head is neither a field nor an annotation is refused only
    if it names a reverse relation, because an annotation may be added after
    the ordering names it.
    """
    model = qs._model
    fields = model._meta.fields
    sep = name.find("__")
    head = name if sep < 0 else name[:sep]
    if head == "pk" or head in qs._annotations:
        return
    if head in fields or f"{head}_id" in fields:
        if sep < 0:
            return
        hop = _classify_condition_key(name, model, qs._annotations)
    else:
        hop = head if reverse_relation(model, head) is not None else ""
    if hop:
        raise NotImplementedError(
            f"{source}({name!r}) crosses the reverse relation {hop!r} of "
            f"{model.__name__}: each {model.__name__} row would repeat once per "
            f"related row. Filter across it with filter(), aggregate it in a "
            f"Subquery, or query the related model."
        )


def _refuse_outer_value(key: str, value: BindValue) -> None:
    """A condition across a relation compares against a value or a subselect.

    It becomes a correlated subquery over the related model, where an ``F()``
    would name the related table's column and an ``OuterRef`` would bind to
    the wrong scope; both are refused by name rather than compiled into a
    different question.
    """
    if isinstance(value, OuterRef) or (
        isinstance(value, Expression) and not isinstance(value, Subquery)
    ):
        raise TypeError(
            f"{key!r} crosses a reverse relation and compiles to a correlated "
            f"EXISTS over the related model; compare it with a value or a "
            f"QuerySet, not {type(value).__name__}. Write the Exists(...) with "
            f"OuterRef(...) yourself to compare against the outer row."
        )


def _and_q(leaves: list[tuple[str, BindValue]]) -> Q:
    q = Q()
    q.children = list(leaves)
    return q


def _traversal_exists(
    model: type, hop: str, leaves: list[tuple[str, BindValue]]
) -> list[Exists]:
    """Rewrite conditions that cross a reverse relation into correlated EXISTS.

    ``leaves`` all begin with ``hop``, and were written together — in one
    filter() call or one AND group — so they must hold for the SAME related
    row: ``Author.filter(book__title="x", book__year=2000)`` asks for an author
    with a book that is both. One EXISTS carries them all.

    ``hop`` a reverse relation: ``EXISTS (SELECT … FROM books WHERE
    books.author_id = authors.id AND …)`` over the related model's manager, so
    its own scoping — a tenant, soft deletion, a single-table type — decides
    which related rows count, exactly as a query on that model would. A bare
    ``book=5``/``book__in=[…]`` compares the related row's primary key, and
    ``book__isnull=True``/``False`` asks whether there is no related row / any.

    ``hop`` a forward foreign key whose path reaches a reverse relation further
    on (``publisher__book__title``): ``EXISTS (SELECT … FROM publishers WHERE
    publishers.id = authors.publisher_id AND <the rest>)``, the rest being
    rewritten by the related model's own filter(). A NULL foreign key matches
    no row, so ``exclude()`` keeps it.

    A semi-join never multiplies the outer rows, so no DISTINCT is needed and
    count(), update(), delete() and aggregate() see each row once.
    """
    for key, value in leaves:
        _refuse_outer_value(key, value)
    fmeta = model._meta.fields.get(hop)
    if fmeta is not None:
        related = _get_model_by_table(fmeta.foreign_key)
        _, column = _fk_target(fmeta.foreign_key)
        inner = QuerySet(related).filter(
            **{column or related._meta.pk_field: OuterRef(hop)}
        )
        rest = [(key.split("__", 1)[1], value) for key, value in leaves]
        return [Exists(inner.filter(_and_q(rest)))]
    rel = reverse_relation(model, hop)
    related_rows = rel.model.objects.filter(
        **{rel.fk_column: OuterRef(rel.target_column)}
    )
    lookups = _lookup_registry.snapshot()
    xforms = _transform_registry.snapshot()
    child_fields = rel.model._meta.fields
    results: list[Exists] = []
    conditions: list[tuple[str, BindValue]] = []
    for key, value in leaves:
        sep = key.find("__")
        rest = key[sep + 2 :] if sep > 0 else ""
        if rest == "isnull":
            if value is not True and value is not False:
                raise TypeError(f"{key!r} takes True or False, got {value!r}")
            results.append(NotExists(related_rows) if value else Exists(related_rows))
            continue
        head = rest.split("__", 1)[0]
        if not rest:
            rest = "pk"
        elif head not in child_fields and (head in lookups or head in xforms):
            rest = f"pk__{rest}"
        conditions.append((rest, value))
    if conditions:
        results.append(Exists(related_rows.filter(_and_q(conditions))))
    return results


def _normalize_conditions(
    kwargs: dict[str, BindValue], qs: QuerySet
) -> tuple[dict[str, BindValue], list[Q], list[Exists] | tuple[()]]:
    """Prepare filter()/exclude() keyword conditions for storage on a QuerySet.

    Four normalizations, each of which must happen exactly once and before the
    condition reaches the compiled-SQL cache key:

    - a key that names nothing on the model is refused by name, and a key that
      crosses a reverse relation is rewritten into a correlated EXISTS — see
      ``_classify_condition_key`` and ``_traversal_exists``;
    - the ``pk`` alias is resolved to the real primary-key column, so ``pk``
      can never reach SQL untranslated (there is no such column, and the
      database would reject the statement);
    - an ``__in``/``__range`` right-hand side is materialized — see
      ``where.materialize_lookup_value``;
    - a value compared against a custom-field column is put into the form that
      column stores — see ``_translate_custom_condition``. The models that
      declare such a column are few, and the ones that declare none pay a
      single truth test for the whole call.

    Returns the rewritten kwargs, any Q groups a composite ``pk=`` expanded
    into, and the EXISTS conditions reverse traversals became — all of which
    the caller folds into the same AND context. ``qs`` is the queryset the
    conditions are added to: its model, and its annotations for a key that
    names one (read only then — at the head of a chain they are the manager's
    shared mapping).
    """
    model = qs._model
    meta = model._meta
    fields = meta.fields
    custom_cols = meta.custom_field_columns
    plain: dict[str, BindValue] = {}
    expanded: list[Q] = []
    traversals: dict[str, list[tuple[str, BindValue]]] | None = None
    condition_keys = meta.condition_keys
    for key, value in kwargs.items():
        if key not in fields:
            hop = condition_keys.get(key)
            if hop is None:
                hop = _classify_condition_key(key, model, qs._annotations)
            if hop:
                if traversals is None:
                    traversals = {}
                traversals.setdefault(hop, []).append((key, value))
                continue
        if _is_pk_alias(key, meta):
            resolved = _resolve_pk_condition(key, value, meta)
            if isinstance(resolved, Q):
                expanded.append(resolved)
                continue
            key, value = resolved
        value = materialize_lookup_value(key, value)
        if custom_cols:
            value = _translate_custom_condition(key, value, custom_cols)
        plain[key] = value
    if traversals is None:
        return plain, expanded, ()
    exists = [
        e
        for hop, leaves in traversals.items()
        for e in _traversal_exists(model, hop, leaves)
    ]
    return plain, expanded, exists


def _range_where(
    condition: RangeCondition, meta, *, negate: bool
) -> tuple[str, list[BindValue]]:
    """A range condition as a raw WHERE fragment over ``meta``'s table.

    The range's columns must be the model's own; they are table-qualified so a
    joined table's column of the same name cannot be read instead. The
    expression is the one an exclusion constraint over the same range indexes,
    so the constraint's GiST index serves the query. ``negate`` for exclude().
    """
    for column in condition.span.columns:
        if column not in meta.fields:
            raise ValueError(
                f"range column {column!r} is not a column of {meta.table!r}"
            )
    template = condition.template(meta.table)
    if negate:
        template = f"NOT ({template})"
    return template, list(condition.values)


def _normalize_q(q: Q, qs: QuerySet) -> Q:
    """Return ``q`` with pk aliases resolved, __in/__range leaves materialized,
    custom-field values in the form their column stores, and every leaf that
    crosses a reverse relation rewritten into an ``(EXISTS_KEY, Exists)`` leaf.

    Leaves of one AND node that cross the same first hop become ONE EXISTS —
    they were written together, so one related row must satisfy them all (see
    ``_traversal_exists``); under OR/XOR each leaf is its own EXISTS. A leaf
    that names nothing on the model is refused by name.

    Rebuilds only the branches that actually changed, so the common case (a Q
    tree of scalars and lists over real column names) returns the caller's own
    object with no copying. A rebuilt node keeps the original connector and
    negation. ``qs`` is the queryset the Q is added to (see
    ``_normalize_conditions``).
    """
    model = qs._model
    meta = model._meta
    fields = meta.fields
    custom_cols = meta.custom_field_columns
    new_children: list[Q | tuple[str, BindValue]] = []
    changed = False
    grouped: dict[str, list[tuple[str, BindValue]]] | None = None
    for child in q.children:
        if isinstance(child, Q):
            new_child = _normalize_q(child, qs)
            if new_child is not child:
                changed = True
            new_children.append(new_child)
            continue
        key, value = child
        if key != EXISTS_KEY and key not in fields:
            hop = meta.condition_keys.get(key)
            if hop is None:
                hop = _classify_condition_key(key, model, qs._annotations)
            if hop:
                changed = True
                if q.connector == "AND":
                    if grouped is None:
                        grouped = {}
                    grouped.setdefault(hop, []).append((key, value))
                else:
                    new_children.extend(
                        (EXISTS_KEY, e)
                        for e in _traversal_exists(model, hop, [(key, value)])
                    )
                continue
        if _is_pk_alias(key, meta):
            resolved = _resolve_pk_condition(key, value, meta)
            changed = True
            if isinstance(resolved, Q):
                new_children.append(resolved)
                continue
            key, value = resolved
        new_value = materialize_lookup_value(key, value)
        if custom_cols:
            new_value = _translate_custom_condition(key, new_value, custom_cols)
        if new_value is not value or key != child[0]:
            changed = True
            new_children.append((key, new_value))
        else:
            new_children.append(child)
    if grouped is not None:
        for hop, leaves in grouped.items():
            new_children.extend(
                (EXISTS_KEY, e) for e in _traversal_exists(model, hop, leaves)
            )
    if not changed:
        return q
    clone = Q(_connector=q.connector, _negated=q.negated)
    clone.children = new_children
    return clone


def _condition_read_tables(key: str, value: BindValue, tables: list[str]) -> bool:
    """Add the tables a stored condition's subqueries read; False = unknown.

    A condition reads a table beyond its own when its value is a query: an
    ``Exists`` (a positional one, or a condition across a reverse relation),
    a QuerySet or ``Subquery`` on the right of an ``__in``, an expression that
    embeds one — and a Q holds any of those as leaves.
    """
    if key == "__q__" and isinstance(value, Q):
        for child in value.children:
            if isinstance(child, Q):
                if not _condition_read_tables("__q__", child, tables):
                    return False
            elif not _condition_read_tables(child[0], child[1], tables):
                return False
        return True
    if isinstance(value, Expression):
        found = value.read_tables()
    elif isinstance(value, QuerySet):
        found = value._get_involved_tables()
    else:
        return True
    if found is None:
        return False
    tables.extend(found)
    return True


def _q_has_exists(q: Q) -> bool:
    """True if a (normalized) Q tree holds an EXISTS leaf anywhere."""
    for child in q.children:
        if isinstance(child, Q):
            if _q_has_exists(child):
                return True
        elif child[0] == EXISTS_KEY:
            return True
    return False


def _register_model(table_name: str, model_class: type):
    """Register a model class by its table name.

    A new model can add a reverse relation to an existing one, or make a
    reverse name ambiguous, so what was resolved against the old set of models
    is forgotten.
    """
    with _model_registry_lock:
        _model_registry[table_name] = model_class
        _reverse_relation_cache.clear()
        _forget_result_plans()
        for table in _condition_key_tables:
            table.clear()
        _condition_key_tables.clear()


def _get_model_by_table(table_name: str) -> type | None:
    """Look up a model class by table name.

    Handles both "table" and "table.column" FK formats —
    strips the .column suffix if present before lookup.
    """
    # Strip .column suffix: "hn_users.id" → "hn_users"
    if "." in table_name:
        table_name = table_name.split(".", 1)[0]
    with _model_registry_lock:
        return _model_registry.get(table_name)


#: "This field was not given" for :meth:`QuerySet._clone`. ``None`` cannot say
#: it: clearing an ordering, a limit or a ``values()`` selection all pass None
#: as a real value, so a sentinel that could itself be a value would silently
#: carry the old one forward. ONE instance, pinned — it is read seventeen times
#: per clone and a clone happens at every step of every chain, so leaving it an
#: ordinary object would put a contended reference count in front of each read.
_KEEP: object = immortal(object())


# ---------------------------------------------------------------------------
# QuerySet
# ---------------------------------------------------------------------------
class QuerySet:
    """Chainable query builder that generates SQL for a Model."""

    # True only on the queryset class a model's Meta.write_authority writes
    # through (hyperdjango.write_authority.authority_objects); the set-based
    # verbs of every other queryset refuse such a model.
    _authority_writes = False

    # True on a queryset widened past its model's row scope — the tenant
    # queryset's ``unscoped()`` sets it per instance. The insert verbs pass it
    # to ``Model._scope_insert``: a row created with no tenant context is
    # accepted only through that explicit verb. Every other queryset is scoped.
    _unscoped = False

    def __init__(
        self,
        model_class,
        filters=None,
        excludes=None,
        ordering=None,
        limit_val=None,
        offset_val=None,
        distinct_val=False,
        values_fields=None,
        flat=False,
        values_as_dict=True,
        cache_ttl=None,
        select_related_fields=None,
        prefetch_related_fields=None,
        annotations=None,
        group_by_fields=None,
        using_db=None,
        join_related_aliases=None,
    ):
        self._model = model_class
        self._filters = filters or []
        self._excludes = excludes or []
        self._ordering = tuple(ordering) if ordering else ()
        self._limit = limit_val
        self._offset = offset_val
        self._distinct = distinct_val
        self._values_fields = values_fields
        self._flat = flat
        # True for values() (rows → dicts), False for values_list() (rows → tuples).
        self._values_as_dict = values_as_dict
        self._cache_ttl = cache_ttl
        # Relations
        self._select_related = select_related_fields or []
        self._prefetch_related = prefetch_related_fields or []
        # join_related: FK field name → alias attribute name. Entries
        # here also appear in _select_related (so the SQL JOIN
        # machinery picks them up), but _populate_select_related
        # attaches the related instance on the alias attribute and
        # leaves the FK column value (the int) untouched — unlike
        # plain select_related which REPLACES the FK value with the
        # related instance. Designed for tight-coupling cases like
        # hyperticket where FK columns are read as ints downstream by
        # many handlers.
        self._join_related_aliases: dict[str, str] = join_related_aliases or {}
        # Annotations
        self._annotations = annotations or {}  # alias -> Expression
        self._group_by = group_by_fields  # None = auto, list = explicit
        # The ordering and LIMIT-presence half of the compiled-SQL cache key,
        # rendered on the first compile and reused by every later one. Both are
        # fixed for the life of this instance, so a queryset executed more than
        # once renders them once. See _fast_cache_key.
        self._shape_key_cache: str | None = None
        # Multi-database
        self._using = using_db  # Database alias or Database instance
        # Row locking
        self._for_update: str = ""
        # Raw WHERE fragments (for OR conditions, search, etc.)
        self._raw_wheres: list[tuple[str, list[BindValue]]] = []
        # The tables every where_raw() fragment and with_cte() body reads, as
        # the caller declared them; None once one of them declared nothing.
        # The query-result cache versions its key by these (a fragment that
        # reads a table the key does not name serves stale rows after a write
        # to it), and refuses to cache when they are unknown.
        self._raw_tables: tuple[str, ...] | None = ()
        # Fast-path flag: True if any Q objects in filters/excludes
        self._has_q = False
        # Fast-path flag: True if any __exists__ (Exists/NotExists) sentinel is
        # present in filters/excludes. Tracked incrementally (like _has_q) so
        # _fast_where_key knows, with one bool read, that the native WHERE hash
        # cannot fingerprint this query (it sees an Exists as one scalar value,
        # not as the subquery it compiles to). Monotonic: filter()/exclude()
        # only ever ADD entries, so OR-accumulating the flag stays accurate.
        self._has_exists = False
        # True if any filter/exclude is unsafe for the compiled-SQL fast cache
        # (which re-collects params / keys on structural shape only). Three
        # causes:
        #   1. an inlined RHS — F()/expression or a QuerySet/Subquery `__in` —
        #      that embeds per-call SQL/params rather than a positional param;
        #   2. a value-dependent lookup (pgvector distance/nearest) whose emitted
        #      SQL varies with the value (placeholder count / distance operator);
        #   3. an Exists/NotExists whose inner query is itself uncacheable
        #      (see _exists_is_cacheable).
        # Either way the shape-keyed cache entry can't be reused, so we force the
        # slow (full-compile) path. Set incrementally in filter()/exclude().
        self._has_inline_rhs = False
        # Column selection (only/defer)
        self._only: list[str] | None = None
        self._defer: list[str] | None = None
        # CTE prefixes (task #197) — each is a dataclass describing a
        # `WITH [RECURSIVE] name AS (body_sql)` clause to prepend to the
        # compiled SELECT. The body_sql is raw SQL with `{idx}`
        # placeholders (matching where_raw convention) that are
        # substituted with consecutive `$N` indices at compile time.
        # Multiple `.with_cte()` calls accumulate in declaration order.
        self._ctes: list[_CTEClause] = []

    def _clone(
        self,
        *,
        filters=_KEEP,
        excludes=_KEEP,
        ordering=_KEEP,
        limit_val=_KEEP,
        offset_val=_KEEP,
        distinct_val=_KEEP,
        values_fields=_KEEP,
        flat=_KEEP,
        values_as_dict=_KEEP,
        cache_ttl=_KEEP,
        select_related_fields=_KEEP,
        prefetch_related_fields=_KEEP,
        annotations=_KEEP,
        group_by_fields=_KEEP,
        using_db=_KEEP,
        join_related_aliases=_KEEP,
        ctes=_KEEP,
    ):
        """Return a copy carrying every field forward, with the named ones changed.

        Every chainable method in the ORM ends here, so a request runs this once
        per step of every chain it builds. The seventeen fields are spelled as
        keyword-only PARAMETERS defaulting to :data:`_KEEP` rather than collected
        into a ``**kwargs`` dictionary and read back with ``.get`` — same call
        sites, same meaning, but no dictionary is built and no method is called
        to read one, and the constructor is reached positionally so the call
        carries no keyword-name tuple either. That is the difference between
        1,653 and 500 nanoseconds per clone across twenty-four threads.

        ``_KEEP`` is one pinned sentinel rather than ``None`` because ``None`` is
        a legitimate value for most of these fields — clearing an ordering, a
        limit, a values() selection — and a sentinel that could be a value
        cannot say "not given".

        A subclass that overrides this (the soft-delete, versioned and tenant
        querysets) still forwards ``**kwargs``; its keywords bind to these
        parameters by name exactly as they did.
        """
        qs = type(self)(
            self._model,
            self._filters if filters is _KEEP else filters,
            self._excludes if excludes is _KEEP else excludes,
            self._ordering if ordering is _KEEP else ordering,
            self._limit if limit_val is _KEEP else limit_val,
            self._offset if offset_val is _KEEP else offset_val,
            self._distinct if distinct_val is _KEEP else distinct_val,
            self._values_fields if values_fields is _KEEP else values_fields,
            self._flat if flat is _KEEP else flat,
            self._values_as_dict if values_as_dict is _KEEP else values_as_dict,
            self._cache_ttl if cache_ttl is _KEEP else cache_ttl,
            self._select_related
            if select_related_fields is _KEEP
            else select_related_fields,
            self._prefetch_related
            if prefetch_related_fields is _KEEP
            else prefetch_related_fields,
            self._annotations if annotations is _KEEP else annotations,
            self._group_by if group_by_fields is _KEEP else group_by_fields,
            self._using if using_db is _KEEP else using_db,
            self._join_related_aliases
            if join_related_aliases is _KEEP
            else join_related_aliases,
        )
        # Propagate state not in __init__ params
        qs._for_update = self._for_update
        qs._raw_wheres = self._raw_wheres
        qs._raw_tables = self._raw_tables
        qs._only = self._only
        qs._defer = self._defer
        qs._has_q = self._has_q
        qs._has_exists = self._has_exists
        qs._has_inline_rhs = self._has_inline_rhs
        qs._ctes = self._ctes if ctes is _KEEP else ctes
        return qs

    # --- Chainable methods ---

    def filter(self, *args, **kwargs):
        """Add WHERE conditions (AND).

        Accepts keyword arguments for simple filters and/or Q objects
        for complex OR/AND/NOT compositions:

            qs.filter(name="alice")                          # Simple
            qs.filter(Q(name="alice") | Q(name="bob"))       # OR via Q
            qs.filter(Q(a=1) | Q(b=2), c=3)                 # Q + kwargs
        """
        meta = self._model._meta
        kwargs, pk_groups, traversals = _normalize_conditions(kwargs, self)
        # A chain starts at Model.objects, whose condition list is empty and is
        # shared by every thread in the process. Copying a shared container
        # takes that container's LOCK, and unlike an ordinary read that is not
        # something pinning fixes: the copy measured twelve per cent of the
        # machine's control at twenty-four threads against sixty-nine for the
        # same copy of a list the thread owns. There is nothing to copy when the
        # list is empty, which is the case at the head of every chain, and
        # asking is half the cost of copying even on one thread.
        carried = self._filters
        new_filters = list(carried) if carried else []
        has_q = self._has_q
        has_exists = self._has_exists
        ranges: list[tuple[str, list[BindValue]]] = []
        inline_q = False
        for arg in args:
            if isinstance(arg, Q):
                normalized = _normalize_q(arg, self)
                if normalized is not arg and _q_has_exists(normalized):
                    has_exists = True
                inline_q = inline_q or _q_has_inline_value(normalized)
                new_filters.append(("__q__", normalized))
                has_q = True
            elif isinstance(arg, (Exists, NotExists)):
                # Store Exists/NotExists as a sentinel filter entry.
                # Resolved at _build_where_tree() time where the outer
                # table name is known (needed for OuterRef substitution).
                new_filters.append((EXISTS_KEY, arg))
                has_exists = True
            elif isinstance(arg, RangeCondition):
                ranges.append(_range_where(arg, meta, negate=False))
            elif isinstance(arg, SearchCondition):
                ranges.append((arg.template(meta.table), list(arg.values)))
            else:
                raise TypeError(
                    f"Positional arguments to filter() must be Q, Exists, range "
                    f"or search conditions, got {type(arg).__name__}"
                )
        for group in pk_groups:
            # A composite pk= expanded into an AND-group over its members.
            new_filters.append(("__q__", group))
            has_q = True
        new_filters.extend(kwargs.items())
        if traversals:
            # Conditions across a reverse relation, rewritten into EXISTS.
            new_filters.extend((EXISTS_KEY, e) for e in traversals)
            has_exists = True
        qs = self._clone(filters=new_filters)
        qs._has_q = has_q
        qs._has_exists = has_exists
        if ranges:
            qs._raw_wheres = [*self._raw_wheres, *ranges]
        if not qs._has_inline_rhs:
            qs._has_inline_rhs = (
                any(_is_inline_filter_value(v) for v in kwargs.values())
                or any(key_is_value_dependent(k) for k in kwargs)
                or inline_q
                or any(_q_has_inline_value(g) for g in pk_groups)
                or (
                    has_exists
                    and any(
                        isinstance(a, Exists) and not _exists_is_cacheable(a)
                        for a in args
                    )
                )
                or (
                    bool(traversals)
                    and any(not _exists_is_cacheable(e) for e in traversals)
                )
            )
        if qs._has_inline_rhs:
            _refuse_rhs_columns(qs, list(kwargs.values()), args)
        return qs

    def exclude(self, *args, **kwargs):
        """Add NOT WHERE conditions.

        Accepts keyword arguments and/or Q / Exists instances:

            qs.exclude(is_deleted=True)
            qs.exclude(Q(status="draft") | Q(status="archived"))
            qs.exclude(Exists(ChildQS.filter(parent_id=OuterRef("id"))))
        """
        meta = self._model._meta
        kwargs, pk_groups, traversals = _normalize_conditions(kwargs, self)
        # Empty at the head of a chain and shared by every thread there, so it
        # is not copied — see filter().
        carried = self._excludes
        new_excludes = list(carried) if carried else []
        has_q = self._has_q
        has_exists = self._has_exists
        ranges: list[tuple[str, list[BindValue]]] = []
        inline_q = False
        for arg in args:
            if isinstance(arg, Q):
                normalized = _normalize_q(arg, self)
                if normalized is not arg and _q_has_exists(normalized):
                    has_exists = True
                inline_q = inline_q or _q_has_inline_value(normalized)
                new_excludes.append(("__q__", normalized))
                has_q = True
            elif isinstance(arg, (Exists, NotExists)):
                # Store the Exists as a NEGATED marker — same sentinel
                # key as filter() but the where-tree builder will flip
                # to `NOT EXISTS (...)`.
                new_excludes.append((EXISTS_KEY, arg))
                has_exists = True
            elif isinstance(arg, RangeCondition):
                ranges.append(_range_where(arg, meta, negate=True))
            elif isinstance(arg, SearchCondition):
                ranges.append((f"NOT ({arg.template(meta.table)})", list(arg.values)))
            else:
                raise TypeError(
                    f"Positional arguments to exclude() must be Q, Exists, range "
                    f"or search conditions, got {type(arg).__name__}"
                )
        # Group all kwargs of a SINGLE exclude() call into ONE negated AND-group
        # so `exclude(a=1, b=2)` compiles to `NOT(a=1 AND b=2)` — not the buggy
        # `NOT(a) AND NOT(b)`. Reuses the ~Q(**kwargs) path (see _build_where_tree
        # and Q.to_node), which also applies the correct NULL demotion. A
        # condition across a reverse relation joins the same group as its
        # EXISTS, so `exclude(book__title="x")` keeps the authors with no such
        # book — `NOT EXISTS (...)`.
        if kwargs or pk_groups or traversals:
            group = Q(*pk_groups, **kwargs)
            if traversals:
                group.children.extend((EXISTS_KEY, e) for e in traversals)
                has_exists = True
            new_excludes.append(("__q__", group))
            has_q = True
        qs = self._clone(excludes=new_excludes)
        qs._has_q = has_q
        qs._has_exists = has_exists
        if ranges:
            qs._raw_wheres = [*self._raw_wheres, *ranges]
        if not qs._has_inline_rhs:
            qs._has_inline_rhs = (
                any(_is_inline_filter_value(v) for v in kwargs.values())
                or any(key_is_value_dependent(k) for k in kwargs)
                or any(_q_has_inline_value(g) for g in pk_groups)
                or inline_q
                or (
                    has_exists
                    and any(
                        isinstance(a, Exists) and not _exists_is_cacheable(a)
                        for a in args
                    )
                )
                or (
                    bool(traversals)
                    and any(not _exists_is_cacheable(e) for e in traversals)
                )
            )
        if qs._has_inline_rhs:
            _refuse_rhs_columns(qs, list(kwargs.values()), args)
        return qs

    def where_raw(
        self,
        sql_template: str,
        *params: BindValue,
        tables: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Add a raw SQL WHERE fragment with parameterized values.

        The sql_template uses {idx} placeholders that are replaced with
        consecutive $N parameter indices. Each {idx} consumes the next
        parameter from *params in order (1:1 mapping).

        This is primarily used for conditions that can't be expressed
        through the standard filter() API:

            # Two placeholders, two params:
            qs.where_raw("score > {idx} AND score < {idx}", 10, 100, tables=())
            # → "score > $1 AND score < $2" with params [10, 100]

            # Single param for ILIKE OR:
            qs.where_raw("(title ILIKE {idx} OR content ILIKE {idx})",
                         "%search%", "%search%", tables=())
            # → "(title ILIKE $1 OR content ILIKE $2)" with params ["%search%", "%search%"]

        Args:
            sql_template: SQL fragment with {idx} placeholders
            *params: Parameter values, one per {idx} placeholder in order
            tables: The tables the fragment reads OTHER than this model's
                own — ``()`` for a fragment over this table's columns only.
                The query-result cache (``.cache()``, ``Meta.cache_ttl_seconds``)
                versions its key by every table a query reads, and it cannot
                see into raw SQL; a queryset holding a fragment that declares
                nothing is not result-cached at all, because a write to a
                table the fragment reads would not change the key and the
                cached rows would be served stale for the whole TTL.
        """
        qs = self._clone()
        carried = self._raw_wheres
        qs._raw_wheres = (
            [*carried, (sql_template, list(params))]
            if carried
            else [(sql_template, list(params))]
        )
        qs._raw_tables = _declare_tables(self._raw_tables, tables, "where_raw")
        return qs

    def search(
        self, text: str, *, mode: str = "plain", rank: str | None = "rank"
    ) -> QuerySet:
        """The rows whose ``Meta.search`` document matches ``text``.

        The match is the spec's own vector, so the GIN index ``hyper setup``
        created for it serves the query; ``rank`` (``None`` for none) names a
        score annotation to order by — ``.order_by("-rank", "-id")``.
        ``mode`` is how ``text`` is read: ``"plain"`` (every word),
        ``"websearch"`` (quotes, ``or``, ``-word``), ``"phrase"``, or
        ``"raw"`` (tsquery syntax). A spec with a trigram part also matches,
        in plain mode, a row whose trigram column holds a word similar to
        ``text``, and the score adds that similarity to ``ts_rank`` (see
        ``SearchSpec``).
        """
        spec = self._model._meta.search
        if spec is None:
            raise TypeError(
                f"{self._model.__name__} declares no Meta.search = SearchSpec(...)"
            )
        qs = self.filter(spec.matches(text, mode))
        if rank is not None:
            qs = qs.annotate(**{rank: spec.score(text, mode)})
        return qs

    def with_cte(
        self,
        name: str,
        body_sql: str,
        *params: BindValue,
        recursive: bool = False,
        tables: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Prepend a Common Table Expression to the compiled SELECT.

        Accepts the CTE body as raw SQL with `{idx}` placeholders (the
        same convention as :meth:`where_raw`). This is intentionally a
        raw-SQL escape hatch — recursive CTEs with self-joining anchor +
        recursive branches cannot be cleanly expressed via pure ORM
        constructs, so we don't try.

        The CTE body is compiled into the outer query as::

            WITH [RECURSIVE] <name> AS (<body_sql>) <outer SELECT>

        All downstream `.filter()`, `.order_by()`, `.limit()` etc.
        chains work normally and can reference the CTE by name via
        :meth:`where_raw` for the WHERE clause or by aliasing a join
        target. Multiple ``.with_cte()`` calls accumulate in declaration
        order (comma-separated in the emitted ``WITH`` clause) and any
        recursive CTE promotes the whole clause to ``WITH RECURSIVE``.

        Example — recursive RBAC role tree walk. Note the ``tenant_id``
        predicate on the seed: roles are scoped, so a walk that seeds from
        every membership row hands one organization's roles to another. For
        real permission resolution call
        :class:`~hyperdjango.auth.permissions.PermissionChecker`, which owns
        this walk; the query below is here to show the CTE mechanics::

            qs = (
                Permission.objects
                .with_cte(
                    "role_tree",
                    "SELECT group_id AS id FROM hyper_user_groups "
                    "WHERE user_id = {idx} AND tenant_id IS NULL "
                    "UNION ALL "
                    "SELECT g.parent_id FROM hyper_groups g "
                    "JOIN role_tree rt ON g.id = rt.id "
                    "WHERE g.parent_id IS NOT NULL",
                    user_id,
                    recursive=True,
                    tables=("hyper_user_groups", "hyper_groups"),
                )
                .where_raw(
                    "id IN (SELECT p.id FROM hyper_permissions p "
                    "JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
                    "WHERE gp.group_id IN (SELECT id FROM role_tree))",
                    tables=("hyper_permissions", "hyper_group_permissions"),
                )
            )

        Args:
            name: CTE name — valid SQL identifier.
            body_sql: Raw SQL body (contents of the ``AS (...)``). Use
                ``{idx}`` placeholders for parameterized values.
            *params: Parameter values, one per ``{idx}`` placeholder.
            recursive: If True, the entire ``WITH`` clause is emitted
                as ``WITH RECURSIVE`` — required for CTEs that
                self-reference in a ``UNION ALL`` branch.
            tables: Every table the body reads, this model's own included
                if it reads it. The query-result cache versions its key by
                every table a query reads and cannot see into the raw body;
                a queryset holding a CTE that declares nothing is not
                result-cached, because a write to a table the body reads
                would not change the key.

        Returns:
            A cloned QuerySet with the CTE prepended to its compile path.
        """
        # The CTE name is interpolated RAW into `WITH <name> AS (...)` — validate
        # it as a SQL identifier (same gate as annotate/order_by aliases). The
        # body_sql stays the intentional raw-SQL escape hatch (documented above).
        _validate_alias_name(name, source="with_cte")
        clause = _CTEClause(
            name=name,
            body_sql=body_sql,
            params=list(params),
            recursive=recursive,
        )
        qs = self._clone()
        carried = self._ctes
        qs._ctes = [*carried, clause] if carried else [clause]
        qs._raw_tables = _declare_tables(self._raw_tables, tables, "with_cte")
        # A WITH prefix binds values no compiled-SQL hit path collects, so the
        # queryset leaves the fast cache for every statement kind — recorded on
        # the one flag each builder already reads, not re-derived per compile.
        qs._has_inline_rhs = True
        return qs

    def guard_filter(
        self,
        user: dict[str, object] | object,
        action: str,
        *,
        registry: PolicyRegistry,
        resource_name: str | None = None,
    ) -> QuerySet:
        """Apply HyperGuard policy as a SQL WHERE filter.

        Generates SQL conditions from a compiled .guard policy and injects
        them into this QuerySet. This ensures listing pages enforce the same
        permission rules as single-object @guard checks — automatically.

        Args:
            user: User dict (from request.user). User fields referenced
                  in the policy are inlined as parameters.
            action: The policy action to filter for (e.g., "read", "write_post").
            registry: PolicyRegistry instance with loaded .guard policies.
            resource_name: Policy resource name to look up. Defaults to the
                           model class name. Use this when the policy resource
                           name differs from the Python class name.

        Returns:
            New QuerySet with policy-generated WHERE clause applied.

        Usage:
            posts = await Post.objects.guard_filter(
                request.user, "read", registry=registry
            ).order_by("-created_at").limit(20).all()
        """
        # The ORM imports nothing from the guard layer: guard sits above it
        # (guard → auth → models → query), so the SQL is asked of the
        # registry the caller hands in, which owns the generator.
        if resource_name is None:
            resource_name = self._model.__name__

        # SessionUser/User/AnonymousUser all support .get() for dict-like access;
        # the generator only calls user_fields.get(field_name).
        fragment = registry.where_clause(
            resource_name, action, user_fields=user, table_name=self._model._meta.table
        )
        # No policy for this resource = deny all (empty queryset)
        if fragment is None or fragment.is_empty or fragment.sql == "FALSE":
            return self.where_raw("FALSE", tables=())

        return self.where_raw(fragment.sql, *fragment.params, tables=())

    def order_by(self, *fields):
        """Set ORDER BY. Prefix with '-' for DESC. Stored as tuple (hashable for cache key)."""
        # order_by field names are interpolated into the SQL identifier position
        # (``_qualify_column`` → ``ORDER BY <col>``) — NOT bound as params. Reject
        # any SQL-unsafe characters so raw user input (``order_by(request.GET[...])``)
        # can't smuggle in a payload. Mirrors the annotate/aggregate alias gate.
        # A column of the model — nearly every ordering — is one membership
        # test: a declared field name is a Python identifier, so it needs no
        # identifier check either. Anything else is validated and resolved
        # when written (see _refuse_reverse_projection).
        columns = self._model._meta.fields
        for f in fields:
            if isinstance(f, str):
                name = f.removeprefix("-")
                if name in columns:
                    continue
            else:
                if isinstance(f, Expression):
                    raise TypeError(
                        f"order_by() takes column and annotation names, got "
                        f"{type(f).__name__}; annotate the expression and order "
                        f"by its alias: annotate(score={type(f).__name__}(...))"
                        f'.order_by("score")'
                    )
                name = f
            _validate_alias_name(name, source="order_by")
            _refuse_reverse_projection(self, name, "order_by")
        return self._clone(ordering=fields)

    def is_totally_ordered(self, ordering: tuple[str, ...] | list[str]) -> bool:
        """Report whether ``ordering`` alone places every row at a unique position.

        Keyset (cursor) paging walks a table by comparing the boundary row's sort
        key against the next page's candidates. That is only sound when no two
        rows can carry the same sort key: with ties, a strict comparison skips
        the entire tie group and a non-strict one repeats it. Callers use this to
        decide whether an ordering needs a uniqueness tiebreaker appended.

        An ordering is total when the columns it names contain a key that is both
        unique and never NULL — PostgreSQL's UNIQUE admits many NULLs, so a
        nullable unique column still ties:

        * every primary-key column is named (single- or multi-column PK), or
        * one named column is ``unique=True`` and NOT NULL, or
        * every member of one ``Meta.unique_together`` tuple is named and NOT NULL, or
        * every column of one ``Index(unique=True)`` in ``Meta.indexes`` with no
          ``where`` predicate and no expression is named and NOT NULL.

        Direction prefixes (``-name``) are ignored. A token that is not a plain
        column of this model — an annotation alias, an FK-spanning path — cannot
        contribute uniqueness on this table and is skipped, so an ordering made
        only of such tokens reports False.
        """
        meta = self._model._meta
        columns = meta.fields
        # Field specs carry the resolved annotation + declared default, which is
        # exactly what the DDL layer reads to decide NOT NULL. Reading them here
        # keeps "is this column nullable?" answered from one source of truth
        # instead of a second, drifting copy.
        specs = self._model.__dhi_fields__
        named = {t.removeprefix("-") for t in ordering}
        present = named & columns.keys()
        if not present:
            return False

        def _not_null(name: str) -> bool:
            if columns[name].primary_key:
                # PRIMARY KEY implies NOT NULL; the DDL omits the redundant clause.
                return True
            spec = specs.get(name)
            if spec is None:
                return False
            return (
                type(None) not in get_args(spec["annotation"])
                and spec["default"] is not None
            )

        if set(meta.pk_fields) <= present:
            return True
        for name in present:
            if columns[name].unique and _not_null(name):
                return True
        for unique_tuple in meta.unique_together:
            members = set(unique_tuple)
            if members <= present and all(_not_null(n) for n in members):
                return True
        for index in meta.indexes:
            # A unique index over plain columns, with no predicate, is a key
            # of the whole table like a UNIQUE constraint.
            if not index.unique or index.where is not None or index.expressions:
                continue
            members = {name.lstrip("-") for name in index.fields}
            if members and members <= present and all(_not_null(n) for n in members):
                return True
        return False

    def limit(self, n):
        """Set LIMIT."""
        return self._clone(limit_val=n)

    def offset(self, n):
        """Set OFFSET."""
        return self._clone(offset_val=n)

    def cache(self, ttl=60):
        """Cache query results for ttl seconds."""
        return self._clone(cache_ttl=ttl)

    def distinct(self):
        """Add DISTINCT to the query."""
        return self._clone(distinct_val=True)

    def values(self, *fields):
        """Return dicts instead of model instances.

        The dicts hold what the COLUMNS hold. A column declared with
        ``create_field(...)`` is not translated back by its field here, because
        this path deliberately returns rows and not objects: it is what a
        caller reaches for to see the stored form, to feed a CSV export or an
        aggregate, and there is no instance for the value to belong to. A
        ciphertext column therefore yields its ciphertext. Hydrate through
        ``all()``/``first()``/``only()`` when the Python form is wanted.
        """
        # values() field names are interpolated into the SELECT identifier
        # position (``_qualify_column``) — validate like order_by so raw user
        # input can't inject SQL.
        columns = self._model._meta.fields
        for f in fields:
            if isinstance(f, str) and f in columns:
                continue
            _validate_alias_name(f, source="values")
            _refuse_reverse_projection(self, f, "values")
        return self._clone(
            values_fields=list(fields) if fields else None, values_as_dict=True
        )

    def values_list(self, *fields, flat=False):
        """Return tuples instead of model instances.

        With ``flat=True`` and a single field, yields the bare scalar values.
        Otherwise yields a tuple per row with the values in field order.

        Like ``values()``, the tuples hold what the COLUMNS hold: a column
        declared with ``create_field(...)`` is returned in its stored form, not
        translated back by its field.
        """
        if flat and len(fields) != 1:
            raise TypeError(
                f"values_list(flat=True) requires exactly one field, got {len(fields)}"
            )
        # Field names are interpolated into the SELECT identifier position —
        # validate like values()/order_by against SQL injection.
        columns = self._model._meta.fields
        for f in fields:
            if isinstance(f, str) and f in columns:
                continue
            _validate_alias_name(f, source="values_list")
            _refuse_reverse_projection(self, f, "values_list")
        return self._clone(
            values_fields=list(fields) if fields else None,
            flat=flat,
            values_as_dict=False,
        )

    def select_related(self, *fields):
        """Eagerly load FK relations via LEFT JOIN.

        Usage:
            books = await Book.objects.select_related("author").all()
            # book.author is a full Author instance (no extra query)

            # Nested:
            books = await Book.objects.select_related("author__publisher").all()
            # book.author.publisher is loaded too

        Semantics: after fetch, `book.author_id` is REPLACED with the
        full Author instance. Downstream code that needs the FK
        integer must read `book.author_id.id` or switch to
        ``join_related`` (see below) which preserves the int column.
        """
        carried = self._select_related
        new_fields = [*carried, *fields] if carried else list(fields)
        return self._clone(select_related_fields=new_fields)

    def join_related(self, **aliases: str):
        """Eagerly load FK relations via LEFT JOIN and attach them to
        *new* attribute names, leaving the original FK integer columns
        untouched.

        Unlike `select_related`, this is non-destructive: the FK column
        (e.g. `state_id`) stays an integer, and the related instance
        is attached on the alias attribute name you specify:

            ticket = await (
                Ticket.objects.join_related(
                    state="state_id",
                    priority="priority_id",
                    assignee="assignee_id",
                )
                .filter(id=ticket_id)
                .first()
            )
            # ticket.state_id is still an int (47)
            # ticket.state is the TicketStateConfig instance (or None)

        Use this when downstream code (equality checks, filter
        kwargs, Activity log entries, etc.) depends on the FK
        column being an int. Plain `select_related` is the right
        default for fresh code.

        Args:
            **aliases: kwargs of form `attr_name="fk_field_name"`
                mapping attach-point attributes to FK column names.

        Returns:
            A cloned QuerySet with the JOIN + alias tracking set.
        """
        if not aliases:
            return self
        # Reverse kwargs to (fk_field → alias) since that's how the
        # row hydration needs to look it up.
        carried_map = self._join_related_aliases
        new_map = dict(carried_map) if carried_map else {}
        for alias, fk_field in aliases.items():
            new_map[fk_field] = alias
        # Piggyback on the existing select_related SQL JOIN machinery
        # by registering each FK field as select_related — the
        # `_join_related_aliases` map is consulted at populate time
        # to decide whether to replace or attach-as-sibling.
        carried_sr = self._select_related
        new_select_related = list(carried_sr) if carried_sr else []
        for fk_field in aliases.values():
            if fk_field not in new_select_related:
                new_select_related.append(fk_field)
        return self._clone(
            select_related_fields=new_select_related,
            join_related_aliases=new_map,
        )

    def prefetch_related(self, *fields):
        """Load related objects in separate batch queries.

        Works for reverse FK and M2M relations.

        Usage:
            authors = await Author.objects.prefetch_related("books").all()
            # author.books is a list of Book instances (1 extra query total)
        """
        carried = self._prefetch_related
        new_fields = [*carried, *fields] if carried else list(fields)
        return self._clone(prefetch_related_fields=new_fields)

    def using(self, db):
        """Select which database to use for this query.

        Args:
            db: Database alias string (e.g., "replica") or Database instance.

        Usage:
            users = await User.objects.using("replica").filter(active=True).all()
        """
        return self._clone(using_db=db)

    def only(self, *fields: str):
        """Load only the specified columns from the database.

        Generates `SELECT col1, col2 FROM ...` instead of `SELECT * FROM ...`.
        Reduces data transfer for wide tables when only a few columns are needed.
        Every unlisted column is left unloaded and raises ``DeferredFieldError``
        on use rather than reading as its declared default.

        Under ``select_related()`` a name may address a joined table by
        prefixing it with that relation's path. A joined table nobody names
        keeps its full column list — following a relation without saying which
        of its columns you want means you want the object.

        Usage:
            users = await User.objects.only("id", "name").all()
            books = await (
                Book.objects.select_related("author_id")
                .only("title", "author_id__name")
                .all()
            )
        """
        qs = self._clone()
        qs._only = list(fields)
        qs._defer = None
        return qs

    def defer(self, *fields: str):
        """Exclude the specified columns from the SELECT.

        Loads all columns EXCEPT the deferred ones. Useful for skipping
        large text/blob columns that aren't needed. A deferred column raises
        ``DeferredFieldError`` on use rather than reading as its declared
        default.

        Under ``select_related()`` a name may address a joined table by
        prefixing it with that relation's path, so a wide related column can be
        skipped without narrowing anything else.

        Usage:
            posts = await Post.objects.defer("body", "raw_html").all()
            posts = await (
                Post.objects.select_related("author_id")
                .defer("body", "author_id__bio")
                .all()
            )
        """
        qs = self._clone()
        qs._defer = list(fields)
        qs._only = None
        return qs

    def annotate(self, **kwargs):
        """Add computed columns to the result.

        Usage:
            from hyperdjango.expressions import Count, Sum

            books = await Book.objects.annotate(num_orders=Count("id")).all()
            # book.num_orders is available on each instance

            # With GROUP BY (automatic when aggregate used):
            authors = await Author.objects.values("name").annotate(book_count=Count("id")).all()
        """
        model_columns = frozenset(self._model._meta.column_names)
        for alias in kwargs:
            _validate_alias_name(alias, source="annotate")
            # An annotation alias equal to a real column name emits both the
            # column and `AS <alias>` in the SELECT; the row dict keeps ONE key
            # (the annotation wins), silently CLOBBERING the real column value.
            # Refuse at build time rather than return a wrong value at runtime.
            if alias in model_columns:
                raise ValueError(
                    f"The annotation '{alias}' conflicts with a field on the "
                    f"model {self._model.__name__}."
                )
        carried = self._annotations
        new_annotations = dict(carried) if carried else {}
        new_annotations.update(kwargs)
        # Every column an annotation names must resolve on this model — a
        # column, a forward traversal (joined for the projection) or another
        # annotation. A path across a reverse relation would need a join that
        # multiplies the rows being annotated, so it is refused by name, as is
        # a name that resolves to nothing.
        for alias, expr in kwargs.items():
            if not isinstance(expr, Expression):
                continue
            for path in expr.column_paths():
                if path in model_columns:
                    continue
                if _classify_condition_key(path, self._model, new_annotations):
                    raise NotImplementedError(
                        f"annotate({alias}=...) names {path!r}, which crosses a "
                        f"reverse relation; aggregate the related model in a "
                        f"Subquery, or filter across it with filter()."
                    )

        # Auto-detect GROUP BY when aggregates are present AND values() was used
        # (without values(), aggregates are per-row computed columns — no GROUP BY needed)
        group_by = self._group_by
        has_agg = any(
            isinstance(v, Expression) and v.contains_aggregate
            for v in new_annotations.values()
        )
        if has_agg and group_by is None and self._values_fields:
            group_by = True  # Sentinel: auto-group by values() fields

        return self._clone(annotations=new_annotations, group_by_fields=group_by)

    # --- Terminal methods (execute the query) ---

    def _rows_to_results(self, rows) -> list:
        """Convert raw result rows into what this queryset promised to return.

        values_list(flat=True) → scalars, values_list() → tuples, values() →
        dicts, select_related() → joined instances, otherwise model instances.
        Shared by all() and aiterator() so a streamed row is shaped exactly like
        a fetched one.
        """
        if self._values_fields and self._flat:
            return [_row_val(row, 0) for row in rows]
        if self._values_fields:
            # The values() fields in their order, then every annotation they
            # did not name — once each: an annotation values() names is
            # already one of its fields.
            fields = list(self._values_fields)
            annotations = self._annotations
            if annotations:
                named = set(fields)
                fields.extend(a for a in annotations if a not in named)
            if not self._values_as_dict:
                # values_list(*fields) (non-flat) → tuples in field order.
                return [_row_to_tuple(row, fields) for row in rows]
            return [_row_to_dict(row, fields) for row in rows]
        if self._select_related:
            return self._populate_select_related(rows)
        return self._populate_results(rows)

    async def all(self):
        """Execute and return all matching rows."""
        sql, params = self._build_select()

        # Resolve cache TTL: explicit .cache() > Meta.cache_ttl_seconds > None
        cache_ttl = self._cache_ttl
        if cache_ttl is None:
            # _meta is a TableMeta dataclass with a declared ``cache_ttl_seconds`` field.
            cache_ttl = self._model._meta.cache_ttl_seconds

        # The database this read goes to: it names the result (the same SQL on
        # two databases is two answers) and whose table versions key it.
        db = self._get_db()

        # Check cache
        qc = get_query_cache()
        cache_key = None
        if cache_ttl is not None and cache_ttl is not False:
            # Versioned by every table the result reads, in the database it is
            # read from, and named by its model, shape, SQL and database; None
            # when the tables or the database cannot be known (then the result
            # is not cached — a miss is always correct).
            plan = self._result_plan(sql)
            if plan is not None:
                source = cache_source_of(db)
                if source is not None:
                    cache_key = await qc.make_result_key(
                        plan.prefix, plan.tables, params, source
                    )

            if cache_key is not None:
                cached = await qc.get(cache_key)
                if cached is not None:
                    return cached

        rows = await db.query(sql, *params)

        result = self._rows_to_results(rows)

        # Prefetch related objects (separate queries)
        if self._prefetch_related and result:
            await self._execute_prefetch(result)

        # Store in cache — unless this connection is inside a transaction.
        #
        # A read issued inside a transaction sees that transaction's own
        # uncommitted rows, and nobody else can see them. Storing that answer
        # under the current version key publishes it: the writer's un-committed
        # edit becomes what every other caller reads for the rest of the TTL,
        # and if the transaction rolls back it becomes the value of rows that
        # never existed. Version-based invalidation cannot take it back either,
        # because the write that would bump the version is itself deferred to
        # COMMIT (so a concurrent reader cannot re-fill the NEW key with the OLD
        # rows) — so the key this entry landed on is still the key the next
        # lookup builds.
        #
        # The LOOKUP is deliberately left alone. A hit inside a transaction
        # returns committed rows, which is a stale read at worst and is what a
        # cache is for. Only the store is skipped, and only here: the query has
        # just come back from the database, so this is one in_transaction() read
        # behind a round trip and it never runs on the hit path, which returned
        # above.
        if cache_key is not None and _active_transaction_db(db) is None:
            await qc.set(cache_key, result, cache_ttl)

        return result

    async def result_cache_key(self) -> str | None:
        """The key :meth:`all` stores and finds this queryset's result under.

        None when the result is never cached because the tables it reads
        cannot be known (see :meth:`_get_involved_tables`), its bind values
        are past the key bound, or the database it reads cannot be named (see
        ``query_cache.cache_source_of``). The key names the database the queryset reads
        (``using()``, ``Meta.database``, the router, else the default) and
        depends on that database's current table versions,
        so it is the key for NOW: a write to any table the result reads moves it.
        For warming a result by hand: ``get_query_cache().warm(key, rows)``.
        """
        sql, params = self._build_select()
        plan = self._result_plan(sql)
        if plan is None:
            return None
        source = cache_source_of(self._get_db())
        if source is None:
            return None
        return await get_query_cache().make_result_key(
            plan.prefix, plan.tables, params, source
        )

    def _result_shape(self) -> str | None:
        """What, besides the SQL, decides the rows a result hands back.

        The model (two models over one table — a proxy and its base — run the
        same SQL and build different objects), the ``values``/``values_list``/
        ``flat`` mode (the same SELECT returned as dicts, tuples or scalars),
        the ``join_related`` aliases (the same JOIN attached under different
        names), the prefetches (hydrated into the result, never in the SQL)
        and the tables raw fragments declared. The common queryset has none of
        the last four, and its shape is the model's pinned prefix itself. None
        when a raw fragment declared no tables: such a result is never cached.
        """
        prefix = self._model._meta.cache_key_prefix
        raw_tables = self._raw_tables
        if raw_tables is None:
            return None
        values_fields = self._values_fields
        prefetch = self._prefetch_related
        aliases = self._join_related_aliases
        if not values_fields and not prefetch and not aliases and not raw_tables:
            return prefix
        # Mirrors _rows_to_results: flat wins over values_as_dict.
        if not values_fields:
            mode = "m"
        elif self._flat:
            mode = "f"
        elif self._values_as_dict:
            mode = "d"
        else:
            mode = "t"
        return (
            f"{prefix}\x1f{mode}\x1f{tuple(sorted(aliases.items()))!r}"
            f"\x1f{tuple(prefetch)!r}\x1f{tuple(raw_tables)!r}"
        )

    def _result_plan(self, sql: str) -> ResultPlan | None:
        """This queryset's result plan for ``sql``; None: the result is not cached.

        A queryset whose read tables follow from its model, its SQL and its
        shape alone finds its plan with two lookups and nothing else. One that
        holds a subquery (an ``Exists``, a queryset or expression on the right
        of a condition) or an annotation reads tables its SQL does not decide —
        a raw fragment inside it declares them — so its tables are worked out
        every time and become part of the shape its plan is found under.
        """
        shape = self._result_shape()
        if shape is None:
            return None
        structural = not (self._has_exists or self._has_inline_rhs or self._annotations)
        if structural:
            by_sql = _result_plans.get(shape)
            if by_sql is not None:
                plan = by_sql.get(sql)
                if plan is not None:
                    return plan
        tables = self._get_involved_tables()
        if tables is None:
            return None
        if not structural:
            shape = f"{shape}\x1e{tuple(tables)!r}"
            by_sql = _result_plans.get(shape)
            if by_sql is not None:
                plan = by_sql.get(sql)
                if plan is not None:
                    return plan
        return _remember_result_plan(shape, sql, tables)

    def _get_involved_tables(self) -> list[str] | None:
        """Every table whose rows this query's cached result depends on.

        The query-result cache keys a result by the version of each table
        named here, and a write to a table bumps its version, so a table the
        query READS but this list omits is a table whose writes leave the
        cached answer standing, stale, for the whole TTL. The list is
        therefore every table the compiled statement reads:

        * the base table;
        * every table a forward foreign-key traversal joins — in a filter, an
          ordering, a values() projection — and every select_related target;
        * the inner tables of every ``Exists``/``NotExists`` filter (a
          condition across a reverse relation is one), and of every
          ``field__in=<QuerySet>``/``Subquery`` value, recursively, wherever
          they sit — a keyword condition, a Q leaf, an exclude;
        * the tables an annotation's subquery reads;
        * the tables each ``where_raw()`` fragment and ``with_cte()`` body
          declared (``tables=``);
        * every prefetch_related / M2M target, junction included — ``all()``
          caches the fully hydrated result, children and all.

        Returns ``None`` when any of them cannot be known — raw SQL that
        declared no tables, a prefetch that resolves to nothing — and the
        caller then does not cache: a miss is always correct, a result keyed
        by an incomplete table set is not.
        """
        tables = [self._model._meta.table]
        # A filter or an ordering that traverses a foreign key reads the
        # related table as surely as select_related does: `filter(author__name=
        # "x")` answers differently once that author is renamed, so the
        # author table versions the key too.
        fk_paths = self._get_fk_filter_paths(include_order_by=True)
        if self._select_related or fk_paths:
            _, join_aliases = self._resolve_joins(extra_paths=fk_paths)
            for field_path in join_aliases:
                # Walk the FK chain to find the target table
                current_model = self._model
                for part in field_path.split("__"):
                    fields = current_model._meta.fields
                    field_meta = fields.get(part)
                    if not field_meta or not field_meta.foreign_key:
                        # FK shorthand: "author" names the "author_id" column.
                        field_meta = fields.get(f"{part}_id")
                    if field_meta and field_meta.foreign_key:
                        tables.append(field_meta.foreign_key.partition(".")[0])
                        related_model = _get_model_by_table(field_meta.foreign_key)
                        if related_model:
                            current_model = related_model
        raw_tables = self._raw_tables
        if raw_tables is None:
            return None
        if raw_tables:
            tables.extend(raw_tables)
        if self._has_exists or self._has_inline_rhs:
            # A subquery sits in a condition: an Exists, or a QuerySet on the
            # right of an ``__in``. Only then is there anything to walk.
            for key, value in self._filters:
                if not _condition_read_tables(key, value, tables):
                    return None
            for key, value in self._excludes:
                if not _condition_read_tables(key, value, tables):
                    return None
        annotations = self._annotations
        if annotations:
            for expr in annotations.values():
                if isinstance(expr, Expression):
                    found = expr.read_tables()
                    if found is None:
                        return None
                    tables.extend(found)
        # prefetch_related / M2M targets are hydrated INTO the cached result, so
        # their tables must version the key too: a child insert bumps that
        # table's version → key changes → cache miss → fresh re-fetch.
        for field_path in self._prefetch_related:
            resolved = self._resolve_prefetch_tables(field_path)
            if resolved is None:
                return None  # unresolvable → caller skips the cache (fail-safe)
            tables.extend(resolved)
        # One table read two ways (a two-hop path through the one-hop path's
        # table, a subquery over the base table) versions the key once.
        return list(dict.fromkeys(tables)) if len(tables) > 1 else tables

    def _resolve_prefetch_tables(self, field_path: str) -> list[str] | None:
        """Tables whose rows are hydrated into a single prefetch_related result.

        Mirrors ``_execute_prefetch``'s single-level resolution: an M2M field
        contributes its junction AND target tables; a reverse-FK field
        contributes the related model's table. Returns ``None`` if the field
        can't be resolved to a concrete table (caller then skips caching).
        """
        field_name = field_path.split("__")[0]
        # Probe the model for the relation attribute named by the runtime
        # prefetch path segment (to detect an M2M descriptor).
        # dynamic-attr: field_name is a runtime prefetch path segment, not a known attribute
        desc = getattr(self._model, field_name, None)
        # dynamic-attr: `_is_m2m` marks a ManyToManyField descriptor
        if desc is not None and getattr(desc, "_is_m2m", False):
            resolved: list[str] = []
            if desc._junction_table:
                resolved.append(desc._junction_table)
            try:
                desc._ensure_target()
            except ValueError:
                return None
            if desc._target_model is not None:
                resolved.append(desc._target_model._meta.table)
            return resolved or None
        rel = reverse_relation(self._model, field_name)
        if rel is None:
            return None
        return [rel.model._meta.table]

    async def first(self):
        """Execute and return the first matching row, or None."""
        qs = self.limit(1)
        results = await qs.all()
        return results[0] if results else None

    async def last(self):
        """Execute and return the last matching row, or None."""
        if self._ordering:
            reversed_ordering = []
            for f in self._ordering:
                if f.startswith("-"):
                    reversed_ordering.append(f[1:])
                else:
                    reversed_ordering.append(f"-{f}")
        else:
            # For composite PKs, order by all PK fields
            pks = self._model._meta.pk_fields
            reversed_ordering = [f"-{pk}" for pk in pks]
        qs = self._clone(ordering=reversed_ordering).limit(1)
        results = await qs.all()
        return results[0] if results else None

    async def get(self, **kwargs):
        """Get a single row matching the filters.

        Raises DoesNotExist if no row found, MultipleObjectsReturned if more than one.
        """
        qs = self.filter(**kwargs) if kwargs else self
        qs = qs.limit(2)  # Only need to know if 0, 1, or 2+
        results = await qs.all()
        if not results:
            raise self._model.DoesNotExist(
                f"{self._model.__name__} matching query does not exist."
            )
        if len(results) > 1:
            raise self._model.MultipleObjectsReturned(
                f"get() returned more than one {self._model.__name__}."
            )
        return results[0]

    async def count(self):
        """Return the count of matching rows.

        A slice (``qs[offset:limit]``) narrows the counted set, matching
        Django: ``count()`` on a sliced queryset returns the size of the slice,
        not the whole table. COUNT(*) itself ignores LIMIT/OFFSET, so clamp the
        raw total by the slice bounds here.
        """
        sql, params = self._build_count()
        db = self._get_db()
        total = await db.query_val(sql, *params)
        if self._offset is not None:
            total = max(0, total - self._offset)
        if self._limit is not None:
            total = min(total, self._limit)
        return total

    def within(self, cap: int) -> QuerySet | None:
        """This queryset limited to ``cap`` rows, or None when it already is.

        A queryset whose own slice is at or under ``cap`` needs no cap; any
        other is limited to ``cap`` (a larger slice included). Pair a capped
        read with :meth:`holds_more_than` to tell a complete answer from a cut
        one — :meth:`all_within` is that pair for a hydrated read.
        """
        if cap < 1:
            raise ValueError(f"a read ceiling must be at least 1, got {cap}")
        if self._limit is not None and self._limit <= cap:
            return None
        return self.limit(cap)

    async def holds_more_than(self, n: int) -> bool:
        """True when this queryset matches a row past its first ``n``.

        One ``SELECT 1 … OFFSET n LIMIT 1``: the database stops at the first
        row it finds there rather than counting the rest.
        """
        return await self.offset((self._offset or 0) + n).exists()

    async def all_within(self, cap: int, *, what: str) -> list:
        """Every matching row, or :class:`ListingTooLargeError` past ``cap``.

        The read an unpaginated listing makes. It asks for ``cap + 1`` rows:
        ``cap`` or fewer come back as the complete answer, one more means the
        listing is larger than one read may hold and is refused by name —
        never cut short, which would pass a partial list off as the whole one.
        """
        capped = self.within(cap)
        if capped is None:
            return await self.all()
        rows = await self.limit(cap + 1).all()
        if len(rows) > cap:
            raise ListingTooLargeError(what, cap)
        return rows

    async def exists(self):
        """Return True if any matching rows exist.

        Uses SELECT 1 ... LIMIT 1 for early termination instead of COUNT(*).
        """
        qs = self.limit(1)
        # Emit `SELECT 1 FROM ...` directly (cached under its own key) rather
        # than compiling the full column list and splicing it out with two
        # whole-string .upper() copies.
        sql, params = qs._build_select(columns_override="1")
        db = self._get_db()
        result = await db.query_val(sql, *params)
        return result is not None

    async def latest(self, field_name: str | None = None):
        """Return the latest object by the given field (or pk by default).

        Raises DoesNotExist if the QuerySet is empty.
        """
        order_field = field_name or self._model._meta.pk_field
        qs = self.order_by(f"-{order_field}").limit(1)
        result = await qs.first()
        if result is None:
            raise self._model.DoesNotExist(
                f"{self._model.__name__} matching query has no results"
            )
        return result

    async def earliest(self, field_name: str | None = None):
        """Return the earliest object by the given field (or pk by default).

        Raises DoesNotExist if the QuerySet is empty.
        """
        order_field = field_name or self._model._meta.pk_field
        qs = self.order_by(order_field).limit(1)
        result = await qs.first()
        if result is None:
            raise self._model.DoesNotExist(
                f"{self._model.__name__} matching query has no results"
            )
        return result

    async def analyze(self) -> None:
        """Refresh PostgreSQL's planner statistics for this model's table.

        ``ANALYZE`` on the table, on this queryset's (write) database — after a
        bulk load, so the next plans are made from the rows that are there
        rather than from an empty table's statistics (an HNSW or GIN index a
        plan would otherwise skip). Table-level: it reads the whole table,
        whatever this queryset's filters narrow.
        """
        await self._get_db(for_write=True).execute(
            f"ANALYZE {qi(self._model._meta.table)}"
        )

    async def explain(self, analyze: bool = False) -> str:
        """Return the query execution plan as a string.

        Args:
            analyze: If True, actually execute the query and show real timings.
        """
        sql, params = self._build_select()
        prefix = "EXPLAIN ANALYZE" if analyze else "EXPLAIN"
        explain_sql = f"{prefix} {sql}"
        db = self._get_db()
        rows = await db.query(explain_sql, *params)
        # PostgreSQL returns plan as rows with a single column
        lines: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                lines.append(next(iter(row.values())))
            else:
                lines.append(str(row[0]) if row else "")
        return "\n".join(lines)

    def to_sql(
        self,
        kind: str = "select",
        update_values: dict[str, Any] | None = None,
        update_returning: list[str] | None = None,
        aggregates: dict[str, Expression] | None = None,
    ) -> CompiledQuery:
        """Return the compiled SQL + params WITHOUT executing the query.

        Synchronous, read-only, no DB access. The primary debug
        chainable for understanding what SQL the ORM is generating.

        Usage:
            qs = Forum.objects.filter(is_public=True).select_related("owner_id")
            print(qs.to_sql())              # SELECT view
            print(qs.to_sql().inlined())    # SQL with $N substituted to repr

            # UPDATE preview:
            print(qs.to_sql(kind="update", update_values={"is_active": False}))

            # DELETE preview:
            print(qs.to_sql(kind="delete"))

            # COUNT and aggregate() previews:
            print(qs.to_sql(kind="count"))
            print(qs.to_sql(kind="aggregate", aggregates={"n": Count("id")}))

        Args:
            kind: "select" (default), "count", "aggregate", "update", or
                "delete". Update requires `update_values`, aggregate
                requires `aggregates`.
            update_values: Required when ``kind="update"`` — the
                ``{column: value}`` dict that would be passed to
                ``.update()``. The preview is the statement ``update()``
                sends: the values are checked as the write checks them (a
                value the write refuses is refused here) and the managed
                ``updated_at`` stamp joins the SET as a bound parameter.
            update_returning: Optional list of columns to include in
                the ``RETURNING`` clause when previewing an update.
            aggregates: Required when ``kind="aggregate"`` — the
                ``{alias: Aggregate}`` mapping ``.aggregate()`` would take.

        Returns:
            CompiledQuery dataclass with `.sql`, `.params`, and `.kind`.
            `str(result)` gives a human-readable dump; `result.inlined()`
            substitutes `$N` placeholders with Python `repr()` of each
            param (read-only — never execute the inlined version).

        Raises:
            ValueError: when ``kind="update"`` is used without
                ``update_values``, ``kind="aggregate"`` without
                ``aggregates``, or with an unknown ``kind``.
        """
        if kind == "select":
            sql, params = self._build_select()
            return CompiledQuery(sql=sql, params=list(params), kind="SELECT")
        if kind == "count":
            sql, params = self._build_count()
            return CompiledQuery(sql=sql, params=list(params), kind="COUNT")
        if kind == "aggregate":
            if not aggregates:
                raise ValueError("to_sql(kind='aggregate') requires aggregates=")
            sql, params, _ = self._build_aggregate(aggregates)
            return CompiledQuery(sql=sql, params=list(params), kind="AGGREGATE")
        if kind == "update":
            if update_values is None:
                raise ValueError("to_sql(kind='update') requires update_values=")
            # The statement update() would send, compiled by the same method:
            # the checked values (write refusals, field validation, the
            # managed updated_at stamp bound as a parameter) and the same
            # compiled-SQL cache entry.
            sql, params, _ = self._update_statement(update_values, update_returning)
            return CompiledQuery(sql=sql, params=list(params), kind="UPDATE")
        if kind == "delete":
            sql, params = self._build_delete()
            return CompiledQuery(sql=sql, params=list(params), kind="DELETE")
        raise ValueError(
            f"to_sql(kind={kind!r}) — kind must be 'select', 'count', "
            f"'aggregate', 'update', or 'delete'"
        )

    def select_for_update(self, nowait: bool = False, skip_locked: bool = False):
        """Lock selected rows for the duration of the transaction.

        Must be used inside a transaction context (db.transaction()).

        Args:
            nowait: If True, raise error instead of waiting for lock.
            skip_locked: If True, skip already-locked rows.
        """
        suffix = " FOR UPDATE"
        if nowait:
            suffix += " NOWAIT"
        elif skip_locked:
            suffix += " SKIP LOCKED"
        qs = self._clone()
        qs._for_update = suffix
        return qs

    async def create(self, **kwargs):
        """Create and return a new model instance."""
        instance = self._model(**kwargs)
        if self._unscoped:
            # Created through the explicit cross-scope verb: the insert may
            # name its own tenant with no tenant context active.
            owned_store(self._model)(instance, "_scope_operator", True)
        # Carry this queryset's .using() binding into save() so create() writes
        # to the SAME connection the queryset reads from (was dropped before —
        # instance.save() fell back to the global default).
        await instance.save(_using=self._using)
        # save() fires signals which trigger cache invalidation automatically
        return instance

    async def bulk_create(
        self,
        instances,
        *,
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Sequence[str] | None = None,
        unique_fields: Sequence[str] | None = None,
    ):
        """Create multiple model instances in a single INSERT.

        Every row is stamped by the same ``Model._stamp_managed_columns`` and
        prepared by the same ``Model._prepare_insert_values`` that ``save()``
        uses, so a bulk-created row is byte-identical to one created by a
        ``.save()`` loop: ``TimestampMixin``'s ``created_at``/``updated_at``
        carry the clock rather than NULL, enums go to the wire as their
        ``.value``, vector columns get pgvector's bracket literal, and a
        ``db_default`` column with no value is omitted so the database applies
        its DEFAULT rather than being handed an explicit NULL that overrides it.

        Because a multi-row VALUES list needs one uniform column tuple,
        instances are grouped by the column subset they resolved to — one group
        in practice, more only when some rows supply a db_default column and
        others leave it to the database — and each group is inserted with one
        statement. Every database-generated value is read back onto its
        instance, and each instance is marked as loaded so a later ``save()``
        UPDATEs the row it just created instead of INSERTing a duplicate.

        ``batch_size`` caps the rows per statement. When the call runs more
        than one statement they run in one transaction (or the caller's), so a
        failure leaves none of the batch.

        Conflicts with existing rows (a unique constraint or index):

        - ``ignore_conflicts=True`` — ``ON CONFLICT [(unique_fields)] DO
          NOTHING``: a row that meets an existing one is skipped. With
          ``unique_fields`` the instances whose rows were inserted are read
          back and marked persisted, matched by those columns; without it the
          database does not say which rows it skipped, so no instance is.
        - ``update_conflicts=True`` with ``unique_fields`` (the constraint's
          columns) and ``update_fields`` — ``ON CONFLICT (unique_fields) DO
          UPDATE SET <field> = EXCLUDED.<field>``, plus the managed
          ``updated_at``. Every instance is read back as the row now stands,
          inserted or updated, and marked persisted. On a tenant model the
          existing row must be in the incoming row's tenant; a conflict with
          another tenant's row is refused and nothing of the call is written.

        The key and a tenant model's ``tenant_id`` cannot be update_fields.
        """
        conflict = bulk_conflict(
            self._model,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
            stamped=(
                instances[0]._stamp_partial_update(frozenset(update_fields))
                if update_conflicts and instances and update_fields
                else ()
            ),
        )
        if batch_size is not None and (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or batch_size < 1
        ):
            raise ValueError(
                f"bulk_create: batch_size must be a positive int, got {batch_size!r}"
            )
        if not instances:
            return []
        meta = self._model._meta
        if meta.write_authority is not None and not self._authority_writes:
            refuse_bulk_create(self._model, instances)
        db = self._get_db(for_write=True)

        # Preserve first-seen group order so the emitted statements are stable.
        groups: dict[tuple[str, ...], list] = {}
        # Every row is scoped (stamped with the active tenant, or refused)
        # before any is prepared, so a refusal writes nothing.
        operator = self._unscoped
        for inst in instances:
            inst._scope_insert(operator)
        for inst in instances:
            # save() stamps the ORM-managed columns on its way to the INSERT;
            # this path never reaches save(), so it stamps them itself. A no-op
            # on a model without TimestampMixin.
            inst._stamp_managed_columns()
            columns, values = inst._prepare_insert_values(meta)
            bucket = groups.get(columns)
            if bucket is None:
                groups[columns] = [(inst, values)]
            else:
                bucket.append((inst, values))

        chunks: list[tuple[tuple[str, ...], list]] = []
        for columns, bucket in groups.items():
            if conflict is not None:
                missing = [c for c in conflict.target if c not in columns]
                if missing:
                    raise ValueError(
                        f"bulk_create: unique_fields {missing} are not written by "
                        f"the INSERT of these rows, so no conflict on them is "
                        f"possible"
                    )
            step = len(bucket) if batch_size is None or not columns else batch_size
            for start in range(0, len(bucket), step):
                chunks.append((columns, bucket[start : start + step]))
        statements = sum(len(b) if not c else 1 for c, b in chunks)
        # One statement is atomic on its own. Several — batch_size, groups that
        # differ in their columns, all-default rows — or an upsert whose tenant
        # check can refuse after the statement ran, are one transaction.
        atomic = statements > 1 or (conflict is not None and conflict.scope is not None)
        tx = (
            db.transaction()
            if atomic and not db.in_transaction()
            else contextlib.nullcontext()
        )
        written: list = []
        async with tx:
            for columns, bucket in chunks:
                written.extend(
                    await self._bulk_insert_group(db, meta, columns, bucket, conflict)
                )

        # Marking the rows as persisted is this method's own bookkeeping and
        # not anything a caller assigned, so it reaches a model that refuses a
        # caller's assignments. Every instance belongs to this queryset's
        # model, so the route is decided once for the whole list.
        mark_loaded = owned_store(self._model)
        for inst in written:
            # A bulk-created row exists in the database, so the instance must
            # report as persisted — save() branches on this flag alone, and
            # without it a follow-up save() re-INSERTs the row. A row an
            # ignore_conflicts insert skipped is not this instance's row and
            # is left unmarked.
            mark_loaded(inst, "_loaded_from_db", True)

        # Raw INSERT bypasses Model.save()/signals, so nothing invalidates the
        # query cache for this table — cached .all()/.filter() results would go
        # stale. Take the same door save() takes, naming the connection the
        # rows went through: inside a transaction the bump waits for COMMIT,
        # otherwise it happens now. Inherited by bulk_create_validated, which
        # funnels through here.
        await invalidate_or_defer(get_query_cache(), meta.table, db=db)
        return instances

    async def _bulk_insert_group(
        self, db, meta, columns, bucket, conflict: BulkConflict | None = None
    ) -> list:
        """INSERT one group of instances sharing the same column subset.

        Returns the instances whose rows the statement wrote (inserted, or
        updated by an upsert) — every one of them unless ``ignore_conflicts``
        skipped some.
        """
        on_conflict = "" if conflict is None else conflict.clause(meta.table)
        if conflict is not None and not conflict.ignore:
            # An upsert may have updated an existing row, so what the instance
            # now stands for is the whole row as it stands, read back.
            return_cols = meta.column_names
        elif conflict is not None and conflict.target:
            return_cols = tuple(
                dict.fromkeys(insert_returning_columns(meta, columns) + conflict.target)
            )
        else:
            return_cols = insert_returning_columns(meta, columns)
        returning = (
            f" RETURNING {', '.join(qi(c) for c in return_cols)}" if return_cols else ""
        )

        if not columns:
            # Every column is supplied by a DB default. A multi-row VALUES list
            # cannot express that, so emit one all-defaults INSERT per row.
            sql = f"INSERT INTO {qi(meta.table)} DEFAULT VALUES{on_conflict}{returning}"
            inserted: list = []
            for inst, _ in bucket:
                if return_cols:
                    row = await db.query_one(sql)
                    if row is not None:
                        inst._apply_returned_row(row, return_cols)
                        inserted.append(inst)
                elif await db.execute(sql):
                    inserted.append(inst)
            return inserted

        vector_cols = meta.vector_columns
        params: list[BindValue] = []
        value_rows: list[str] = []
        for _, values in bucket:
            placeholders: list[str] = []
            for col, value in zip(columns, values):
                params.append(value)
                placeholders.append(
                    f"${len(params)}::vector"
                    if col in vector_cols
                    else f"${len(params)}"
                )
            value_rows.append(f"({', '.join(placeholders)})")

        col_names = ", ".join(qi(c) for c in columns)
        sql = (
            f"INSERT INTO {qi(meta.table)} ({col_names}) "
            f"VALUES {', '.join(value_rows)}{on_conflict}{returning}"
        )

        # Each row's written values are what a later save() of that instance
        # compares against, exactly as a single save()'s INSERT records them.
        mark = owned_store(self._model)
        if conflict is not None and conflict.ignore:
            if not conflict.target:
                # The database does not say which rows DO NOTHING skipped, so
                # no instance can be told it is the row that was written.
                await db.execute(sql, *params)
                return []
            rows = await db.query(sql, *params)
            positions = [columns.index(c) for c in conflict.target]
            by_key: dict[tuple[BindValue, ...], tuple[object, list[BindValue]]] = {}
            for inst, values in bucket:
                by_key.setdefault(tuple(values[p] for p in positions), (inst, values))
            inserted = []
            for row in rows:
                inst, values = by_key[tuple(row[c] for c in conflict.target)]
                inst._apply_returned_row(row, return_cols)
                written = dict(zip(columns, values))
                for col in return_cols:
                    written[col] = row[col]
                mark(inst, "_hyper_loaded", written)
                inserted.append(inst)
            return inserted

        if not return_cols:
            await db.execute(sql, *params)
            for inst, values in bucket:
                mark(inst, "_hyper_loaded", dict(zip(columns, values)))
            return [inst for inst, _ in bucket]

        rows = await db.query(sql, *params)
        if conflict is not None and len(rows) != len(bucket):
            # Only the scope condition can make an upsert write fewer rows than
            # it was handed: a conflicting row belongs to another tenant. The
            # caller's transaction rolls back every row of the call.
            raise RowScopeWriteRefused(
                f"{self._model.__name__}.objects.bulk_create(update_conflicts="
                f"True): {len(bucket) - len(rows)} row(s) conflict with a row of "
                f"another {conflict.scope}; nothing was written"
            )
        for (inst, values), row in zip(bucket, rows):
            inst._apply_returned_row(row, return_cols)
            if conflict is not None:
                mark(inst, "_hyper_loaded", dict(row))
                continue
            written = dict(zip(columns, values))
            for col in return_cols:
                written[col] = row[col]
            mark(inst, "_hyper_loaded", written)
        return [inst for inst, _ in bucket]

    async def bulk_create_validated(
        self, data: list[dict[str, object]], *, raise_on_error: bool = True
    ) -> list:
        """Validate a batch of dicts and create instances in a single INSERT.

        Validation happens ONCE, in the SIMD batch validator: a single native
        call checks required fields, declared types and compiled constraints
        for the whole list. The accepted rows are then hydrated by
        ``Model.from_validated_data``, which fills defaults, drops extra keys
        and coerces enums WITHOUT re-running the per-field validators — running
        them a second time through ``__init__`` is what made this method slower
        than it advertised.

        The real multiple is **1.7x**, not the "5-10x" this docstring used to
        claim, and it is a CONSTRUCTION multiple — end to end it is diluted by
        the INSERT, which every shape shares. Measured by
        ``scripts/bench_bulk_create.py`` on a five-column model (auto pk, str,
        enum, int ``db_default``, expression ``db_default``) carrying
        ``TimestampMixin``, 2000 and 5000 rows: 1.74 µs/row for batch +
        ``__init__`` against 1.01 µs/row for batch + ``from_validated_data``.
        The batch pass itself costs 0.04 µs/row, which is why the old shape was
        indistinguishable from a plain ``__init__`` loop: it paid for SIMD
        validation and then threw the result away. State the model shape when
        re-measuring — which fields are native-eligible decides the answer.

        A model that ``__init__`` still has real work for — custom validators,
        a ``model_post_init`` hook, a nested model field, a field alias, or a
        non-ignore ``extra`` mode — falls back to full construction, because
        for those the batch pass genuinely is not the whole check.

        Enum values are the one thing a compiled spec cannot check (it sees the
        underlying scalar), so an unmappable enum surfaces here as a row error
        and honours ``raise_on_error`` like any other, instead of escaping the
        batch as an unhandled validation exception.

        Args:
            data: List of dicts to validate and insert.
            raise_on_error: If True, raise ValueError on first invalid row.
                If False, skip invalid rows and return only valid instances.

        Returns:
            List of created model instances (only valid rows if raise_on_error=False).
        """
        if not data:
            return []

        model = self._model
        # Batch validate all rows at once (SIMD-accelerated)
        errors = validate_model_batch(data, model)
        construct = (
            model.from_validated_data if model.__dhi_bulk_construct_fast__ else None
        )

        instances = []
        for i, err in enumerate(errors):
            if err is None:
                row = data[i]
                try:
                    instances.append(construct(row) if construct else model(**row))
                    continue
                except ValidationErrors as exc:
                    err = [(e.field, e.message) for e in exc.errors]
            if raise_on_error:
                raise ValueError(f"Validation error in row {i}: {err}")

        if not instances:
            return []
        return await self.bulk_create(instances)

    async def get_or_create(self, defaults: dict[str, object] | None = None, **kwargs):
        """Get an existing object or create a new one atomically.

        Looks up an object by **kwargs. If found, returns (instance, False).
        If not found, creates one using **kwargs + defaults, returns (instance, True).

        Args:
            defaults: Field values to use only when creating (not for lookup).
            **kwargs: Lookup parameters for finding existing object.

        Returns:
            Tuple of (instance, created) where created is True if new.

        Raises ``RaceUnsafeLookupError`` when no unique key of the table lies
        within the lookup fields: only a unique violation tells two racing
        creates apart, and without one both succeed.
        """
        _require_race_safe_lookup(self._model, kwargs, "get_or_create")
        try:
            instance = await self.filter(**kwargs).get()
            return instance, False
        except self._model.DoesNotExist:
            pass
        # Not found on the first read. Create inside a savepoint so a concurrent
        # caller that inserted the same row between our get() and create() turns
        # into a catchable unique violation (rolled back to the savepoint, leaving
        # any enclosing transaction intact) instead of a duplicate row or a
        # poisoned outer transaction. On that race, retry the get. (Django's
        # _create_object_from_params pattern.)
        #
        # Both dispatch paths now classify at the native boundary, so the
        # violation always arrives as a typed IntegrityError (unique, FK, etc.).
        # Catch that one type and narrow to the unique-constraint case with
        # is_unique_violation — a non-unique IntegrityError re-raises unchanged.
        create_kwargs = dict(kwargs)
        if defaults:
            create_kwargs.update(defaults)
        db = self._get_db(for_write=True)
        try:
            async with db.transaction():
                instance = await self.create(**create_kwargs)
            return instance, True
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            try:
                instance = await self.filter(**kwargs).get()
                return instance, False
            except self._model.DoesNotExist:
                # A unique violation whose row we still can't read (e.g. a
                # different constraint matched the substrings) — re-raise the
                # original error rather than masking it.
                pass
            raise

    async def update_or_create(
        self, defaults: dict[str, object] | None = None, **kwargs
    ):
        """Update an existing object or create a new one atomically.

        Looks up by **kwargs. If found, updates with defaults and saves.
        If not found, creates using **kwargs + defaults.

        Args:
            defaults: Field values to set on the object (update or create).
            **kwargs: Lookup parameters for finding existing object.

        Returns:
            Tuple of (instance, created) where created is True if new.

        The update half reads the row ``FOR UPDATE`` and writes back only the
        ``defaults`` columns, inside one transaction. Read-then-save without the
        lock let two callers interleave — each read the row, each wrote its
        whole copy back — so one caller's defaults, and any other writer's
        change to a column neither of them named, were silently discarded.

        The create half is refused, as for :meth:`get_or_create`, when no
        unique key of the table lies within the lookup fields.
        """
        _require_race_safe_lookup(self._model, kwargs, "update_or_create")
        db = self._get_db(for_write=True)
        # The locking read goes to the connection the write goes to: a router
        # that sends reads to a replica would otherwise take no lock at all.
        locked = self.using(db).select_for_update()

        async def _update_existing():
            async with db.transaction():
                try:
                    instance = await locked.filter(**kwargs).get()
                except self._model.DoesNotExist:
                    return None
                if defaults:
                    for key, value in defaults.items():
                        # dynamic-attr: applying caller-supplied ``defaults`` field names onto a user model instance
                        setattr(instance, key, value)
                    # A loaded instance writes only the columns that changed
                    # since it was read — here, the defaults that differ.
                    await instance.save(_using=db)
                return instance

        instance = await _update_existing()
        if instance is not None:
            return instance, False
        # Not found on the first read — create inside a savepoint so a concurrent
        # insert of the same row surfaces as a catchable unique violation (rolled
        # back to the savepoint) rather than a duplicate row / poisoned outer
        # transaction. On that race, re-read and apply the defaults update. Both
        # dispatch paths classify at the native boundary, so the violation always
        # arrives as a typed IntegrityError; narrow it to the unique-constraint
        # case with is_unique_violation and re-raise any other IntegrityError.
        create_kwargs = dict(kwargs)
        if defaults:
            create_kwargs.update(defaults)
        try:
            async with db.transaction():
                instance = await self.create(**create_kwargs)
            return instance, True
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            instance = await _update_existing()
            if instance is not None:
                return instance, False
            # A unique violation whose row we still can't read — re-raise the
            # original error rather than masking it.
            raise

    async def bulk_update(self, instances: list[object], fields: list[str]):
        """Update specific fields on multiple instances in batch.

        Uses a single UPDATE with CASE/WHEN for efficiency.
        Does NOT call save() or emit signals.

        The ORM-managed columns move with the write. This takes model
        INSTANCES and is the bulk form of "mutate these objects, then persist
        the change", so it is measured against a ``.save()`` loop over the same
        objects rather than against a set-based UPDATE — and on that reading a
        row whose fields changed while ``updated_at`` did not is a row that
        lies to everything reading the column: incremental sync, cache keys,
        "what moved since" queries, conditional responses. ``created_at`` is
        untouched, because the row was created once and this is not that
        moment. ``Model._stamp_partial_update`` owns which columns those are,
        the same way ``_stamp_managed_columns`` owns it for the insert paths,
        so a model with no managed columns pays one dispatch and the SET clause
        stays exactly as wide as the caller wrote it.

        Two ways to keep a timestamp still: name ``updated_at`` in ``fields``
        and the stamp stands down in favour of the value on the instance, or
        use ``update(**values)``, which is set-based, takes no instances, and
        writes nothing beyond what it is handed.

        Args:
            instances: List of model instances with updated field values.
            fields: List of field names to update.

        Returns:
            Number of rows updated.
        """
        if not instances or not fields:
            return 0
        meta = self._model._meta
        if meta.write_authority is not None and not self._authority_writes:
            refuse_generic_write(self._model, "bulk_update", fields)
        pk_field = meta.pk_field
        db = self._get_db(for_write=True)

        # Validate every field name against the model's own field set BEFORE it
        # is interpolated as a column identifier below. This turns field_name
        # into a trusted allowlist entry (no SQL injection if a caller passes an
        # unexpected/user-derived name) and gives a clear error on a typo rather
        # than a confusing SQL failure.
        for field_name in fields:
            if field_name not in meta.fields:
                raise ValueError(
                    f"bulk_update: {field_name!r} is not a field of "
                    f"{self._model.__name__}; valid fields: {sorted(meta.fields)}"
                )
        refuse_scope_column(self._model, "bulk_update", fields)
        refuse_frozen_write(self._model, "bulk_update", fields)

        # Stamp each instance's managed columns, then widen the field list by
        # exactly what was stamped. Every instance of one class stamps the same
        # column set, so the last answer is the whole answer; the values still
        # differ per instance, which the CASE builder below reads off each one
        # like any other field. Validation runs first, deliberately: a typo in
        # the caller's list should be reported before anything is mutated.
        named = frozenset(fields)
        stamped: tuple[str, ...] = ()
        for inst in instances:
            stamped = inst._stamp_partial_update(named)
        if stamped:
            fields = [*fields, *stamped]

        # Every value this statement writes goes through its field's validator
        # first — the same check save() runs — so an instance mutated after it
        # was loaded (`book.price = -1`) cannot put a value its declaration
        # forbids into the row. All instances are checked before the one
        # statement is built, so a refusal writes nothing. A column only()/
        # defer() left unloaded is refused by name below, not here.
        for inst in instances:
            inst._validated_write(
                tuple(
                    f
                    for f in fields
                    # dynamic-attr: reading each user model instance's field named by the caller-supplied ``fields`` list entry
                    if not isinstance(getattr(inst, f), DeferredColumn)
                )
            )

        # Build UPDATE with CASE for each field.
        #
        # A column declared with create_field(...) is translated by its own
        # field here exactly as save() and bulk_create() translate it, because
        # this statement writes the same columns they do and a row must not
        # hold one encoding when it was written in a batch and another when it
        # was written on its own. The PK is translated too, on both sides of
        # the statement — the WHEN comparison and the WHERE IN list — for the
        # same reason _pk_bind_values translates it: a key whose column holds
        # the textual form is looked up by the textual form or matches nothing.
        #
        # A column only()/defer() left unloaded holds a DeferredColumn, and this
        # is the point where its value is read, so this is where it is refused.
        # Without the check the placeholder travelled on to the native parameter
        # encoder, which rejected it through PyObject_Str as "parameter 1: has a
        # str() that raised" — an accurate report of what the encoder saw and no
        # help at all to the caller, whose mistake was upstream in the query.
        # filter() already answers with DeferredFieldError; a write path must not
        # answer with less. One isinstance per value, on a path that is about to
        # issue a database round trip.
        custom_cols = meta.custom_field_columns
        pk_custom = custom_cols.get(pk_field)
        # A container column is bound in the form save() binds it (its JSON
        # form, or an array's list) — a set has no spelling of its own.
        container_cols = self._model.__dhi_stored_container_columns__
        json_writers = self._model.__dhi_container_writers__

        params: list[BindValue] = []
        set_clauses: list[str] = []
        pk_values: list[BindValue] = []

        for field_name in fields:
            cases: list[str] = []
            field_custom = custom_cols.get(field_name)
            for inst in instances:
                # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
                pk_val = getattr(inst, pk_field)
                # dynamic-attr: reading each user model instance's field named by the caller-supplied ``fields`` list entry
                field_val = getattr(inst, field_name)
                if isinstance(field_val, DeferredColumn):
                    raise DeferredFieldError(
                        f"bulk_update cannot write "
                        f"{self._model.__name__}.{field_name}: this instance "
                        f"came from a query that narrowed its columns with "
                        f"only()/defer(), so it carries no value for that "
                        f"column. Re-run the query without the narrowing, or "
                        f"call `await obj.refresh_from_db("
                        f"fields=[{field_name!r}])` on each instance first."
                    )
                if field_name in meta.timestamptz_columns:
                    refuse_naive_instant(self._model.__name__, field_name, field_val)
                if pk_custom is not None:
                    pk_val = apply_to_db(pk_custom, pk_val)
                if field_custom is not None:
                    field_val = apply_to_db(field_custom, field_val)
                if container_cols and field_name in container_cols:
                    field_val = stored_container_value(
                        json_writers, field_name, field_val
                    )
                params.append(pk_val)
                params.append(field_val)
                cases.append(
                    f"WHEN {qi(pk_field)} = ${len(params) - 1} THEN ${len(params)}"
                )
            # `ELSE {field_name}` is load-bearing twice over. PostgreSQL types a
            # CASE by unifying its result branches, and a bare `THEN $n` gives
            # it nothing to unify against, so the parameter resolves to text and
            # the assignment fails with "column is of type integer but
            # expression is of type text" for every column that is not text.
            # Naming the column as the default branch supplies a known type and
            # the parameters take it — with no type map to keep in step with the
            # DDL generator. It is also the safe reading of the statement: a row
            # inside the WHERE that matched no WHEN would otherwise be set to
            # NULL rather than left alone.
            qcol = qi(field_name)
            set_clauses.append(f"{qcol} = CASE {' '.join(cases)} ELSE {qcol} END")

        # Collect all PKs for WHERE clause. defer() is allowed to skip the
        # primary key (only() never is), so the key an instance is matched by
        # can be the placeholder too — refused here, once per instance, for the
        # same reason the field values are.
        for inst in instances:
            # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
            pk_val = getattr(inst, pk_field)
            if isinstance(pk_val, DeferredColumn):
                raise DeferredFieldError(
                    f"bulk_update cannot match {self._model.__name__} rows by "
                    f"{pk_field}: this instance came from a query that left the "
                    f"primary key unloaded with defer(), so it carries no key "
                    f"to update by. Re-run the query without deferring "
                    f"{pk_field!r}."
                )
            pk_values.append(
                pk_val if pk_custom is None else apply_to_db(pk_custom, pk_val)
            )

        pk_placeholders = ", ".join(
            f"${len(params) + i + 1}" for i in range(len(pk_values))
        )
        params.extend(pk_values)

        sql = (
            f"UPDATE {qi(meta.table)} SET {', '.join(set_clauses)} "
            f"WHERE {qi(pk_field)} IN ({pk_placeholders})"
        )
        # The instances name the rows; the queryset bounds them. A bulk_update
        # reached through a filtered queryset — a tenant-scoped manager, a
        # soft-delete manager, `filter(author__name=...)` — writes only the
        # listed rows that queryset matches, the same rows its update() would
        # write, traversals included (see _write_where).
        scope = self._write_where(params)
        if scope:
            sql += f" AND ({scope})"
        replaced = replaced_file_columns(meta, fields)
        if replaced:
            # A replaced file goes after COMMIT, as with update() and save().
            rows = await db.query(sql + replaced_files_returning(replaced), *params)
            await discard_replaced_files(meta, rows, replaced, db)
            rowcount = len(rows)
        else:
            rowcount = await db.execute(sql, *params)
        await invalidate_or_defer(get_query_cache(), meta.table, db=db)
        return rowcount

    def _resolve_in_bulk_field(self, field_name: str) -> str:
        """Resolve and validate the column in_bulk() will key its result by.

        The key must identify a row on its own — a primary key or a ``unique``
        column. Keying by anything else silently collapses rows that share a
        value, losing records with no error, which is the whole reason this is
        checked up front rather than discovered later.
        """
        meta = self._model._meta
        if field_name == "pk":
            if meta.is_composite_pk:
                raise ValueError(
                    f"in_bulk() cannot key {self._model.__name__} by 'pk': its "
                    f"primary key is composite ({', '.join(meta.pk_fields)}). "
                    f"Pass field_name= a single unique column."
                )
            return meta.pk_field

        field = meta.fields.get(field_name)
        if field is None:
            raise ValueError(
                f"{self._model.__name__} has no field {field_name!r}; "
                f"in_bulk() cannot key by it."
            )
        if not field.primary_key and not field.unique:
            raise ValueError(
                f"in_bulk()'s field_name must be a primary key or a unique "
                f"field; {self._model.__name__}.{field_name} is neither, so "
                f"rows sharing a value would silently overwrite each other."
            )
        return field_name

    async def in_bulk(
        self, id_list: list[int | str] | None = None, field_name: str = "pk"
    ):
        """Return a dict mapping field values to this queryset's results.

        Args:
            id_list: Values to fetch. None = every row the queryset matches.
            field_name: Column to key by — must be the primary key or a unique
                column, otherwise rows sharing a value would silently overwrite
                each other.

        Returns:
            Dict mapping the key column's value to the result for that row. The
            result is whatever the queryset yields: a model instance, or the
            dict/tuple of values()/values_list(). When the key column was not
            part of a values()/only() narrowing it is selected anyway — a row
            cannot be keyed by a column that was never fetched — and, for
            values()/values_list(), stripped back out of the returned row so the
            caller still gets the shape they asked for.
        """
        actual_field = self._resolve_in_bulk_field(field_name)

        qs = self
        if id_list is not None:
            if not id_list:
                return {}
            qs = qs.filter(**{f"{actual_field}__in": id_list})

        values_fields = qs._values_fields
        if values_fields is None:
            # Model instances. A narrowing that dropped the key column would
            # leave nothing to key by, so widen it back.
            if qs._only is not None and actual_field not in qs._only:
                qs = qs._clone()
                qs._only = list(qs._only) + [actual_field]
            elif qs._defer is not None and actual_field in qs._defer:
                qs = qs._clone()
                qs._defer = [c for c in qs._defer if c != actual_field]
            instances = await qs.all()
            # dynamic-attr: keying each user model instance by ``actual_field``, a column name resolved at runtime (meta.pk_field or a caller-supplied field)
            return {getattr(inst, actual_field): inst for inst in instances}

        if qs._flat:
            # values_list(flat=True) yields bare scalars — there is no room in
            # the result for a key column distinct from the value.
            if list(values_fields) != [actual_field]:
                raise ValueError(
                    f"in_bulk(field_name={field_name!r}) cannot key a flat "
                    f"values_list({', '.join(values_fields)}); drop flat=True "
                    f"or select {actual_field!r} alone."
                )
            return {value: value for value in await qs.all()}

        selected = list(values_fields)
        added = actual_field not in selected
        if added:
            selected.append(actual_field)
            qs = qs._clone(values_fields=selected)
        rows = await qs.all()

        if qs._values_as_dict:
            result: dict[object, object] = {}
            for row in rows:
                key = row[actual_field]
                if added:
                    row = {k: v for k, v in row.items() if k != actual_field}
                result[key] = row
            return result

        # values_list(*fields) → tuples in `selected` order (annotations follow).
        key_index = selected.index(actual_field)
        tuple_result: dict[object, object] = {}
        for row in rows:
            key = row[key_index]
            if added:
                row = row[:key_index] + row[key_index + 1 :]
            tuple_result[key] = row
        return tuple_result

    async def aiterator(self, chunk_size: int = 2000):
        """Async iterator over results, streamed from a server-side cursor.

        Executes the query ONCE behind a PostgreSQL ``DECLARE CURSOR`` and pulls
        ``FETCH FORWARD chunk_size`` pages from it. That is what makes the
        iteration correct as well as cheap: the cursor holds a position in one
        result set, so rows cannot be duplicated or skipped between chunks the
        way repeated OFFSET queries allow when the query has no total ordering
        (PostgreSQL is free to return rows in a different physical order each
        time, and concurrent writes shift them). Each page is also O(1) rather
        than re-scanning and discarding ``offset`` rows.

        The cursor pins one pool connection for the lifetime of the iteration
        and is always closed, including when the consumer abandons the generator
        early.

        Args:
            chunk_size: Rows to fetch per page. Must be strictly positive.

        Yields:
            One result at a time, shaped as this queryset promised — model
            instances, or the dicts/tuples/scalars of values()/values_list().
        """
        if chunk_size <= 0:
            raise ValueError("Chunk size must be strictly positive.")

        sql, params = self._build_select()
        db = self._get_db()
        cursor = await db.server_cursor(sql, params, page_size=chunk_size)
        try:
            while True:
                rows = await cursor.fetch_page()
                if not rows:
                    break
                results = self._rows_to_results(rows)
                if self._prefetch_related and results:
                    await self._execute_prefetch(results)
                for result in results:
                    yield result
                if cursor.is_exhausted:
                    break
        finally:
            await cursor.close()

    async def update(self, returning: list[str] | None = None, **values):
        """Update all matching rows.

        Writes the columns it is handed plus the managed ones: every write
        path stamps — ``save()``, ``bulk_create()``, ``bulk_update()`` and this
        one — so ``TimestampMixin``'s ``updated_at`` moves with the rows it
        changes. A caller that means it to stand still names it
        (``updated_at=F("updated_at")`` keeps it, ``updated_at=<value>`` sets
        it), and the stamp stands down.

        No per-row signal is sent: a set-based write names no instances, so
        ``pre_save``/``post_save`` have nothing to carry. The table's query
        cache is invalidated (after COMMIT inside a transaction), which is
        what a set-based write owes every reader.

        Args:
            returning: Column names to return from updated rows.
                       None (default) returns affected row count (int).
                       List of column names returns list[dict] with those columns.
            **values: Column assignments (name=value or name=F(...)).

        Returns:
            int (affected count) when returning=None.
            list[dict] when returning is specified.

        Usage:
            # Standard: returns count
            n = await Post.objects.filter(id=1).update(score=F("score") + 1)

            # With RETURNING: returns updated rows
            rows = await Post.objects.filter(id=1).update(
                score=F("score") + 1,
                returning=["id", "score", "author_id"],
            )
            # rows = [{"id": 1, "score": 42, "author_id": 7}]
        """
        sql, params, replaced = self._update_statement(values, returning)
        db = self._get_db(for_write=True)
        if replaced:
            # The statement writes a file column: each row's old path comes
            # back with its new one, and a replaced file is removed after
            # COMMIT (see discard_replaced_files) — as a deleted row's is.
            rows = await discard_replaced_files(
                self._model._meta, await db.query(sql, *params), replaced, db
            )
            await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
            return rows if returning is not None else len(rows)
        # Invalidate AFTER the write succeeds, not before. Invalidating first
        # opens a window where a concurrent read repopulates the cache with
        # pre-update rows; delete() already invalidates post-execute. Inside a
        # transaction "after the write" is not yet enough — the rows are not
        # visible to anyone else until COMMIT — so this goes through the same
        # door save() does, which defers the bump to the commit.
        if returning is not None:
            rows = await db.query(sql, *params)
            await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
            return rows
        rowcount = await db.execute(sql, *params)
        await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
        return rowcount

    def _update_statement(
        self,
        values: dict[str, BindValue | Expression],
        returning: list[str] | None,
    ) -> tuple[str, list[BindValue], tuple[str, ...]]:
        """The statement ``update(returning=..., **values)`` sends, unsent.

        The checked SET (:meth:`_checked_update_values`), then the compiled
        UPDATE with the file columns it replaces; returns the SQL, its bind
        values and those file columns. ``update()`` executes it and
        ``to_sql(kind="update")`` shows it, so the preview is the statement
        the write runs — its managed stamp, its refusals, its cache entry.
        The versioned queryset compiles its own form under this name.
        """
        values = self._checked_update_values(values)
        meta = self._model._meta
        replaced = replaced_file_columns(meta, values) if meta.file_columns else ()
        sql, params = self._build_update(
            values, returning=returning, replaced_files=replaced
        )
        return sql, params, replaced

    def _checked_update_values(
        self, values: dict[str, BindValue | Expression]
    ) -> dict[str, BindValue | Expression]:
        """The SET values of a set-based UPDATE, refused or held to their fields.

        The write authority's refusal, then each literal value through its
        field's declaration exactly as a ``save()`` of the same column is — the
        set-based path is still a write of that column. An Expression
        (``F("score") + 1``) is SQL the database evaluates, not a value, and is
        left to the column's CHECK. A key that names no field is refused by
        name in ``_build_update``, which runs next. Shared by ``update()`` and
        the versioned queryset's own ``update()``.
        """
        if self._model._meta.write_authority is not None and not self._authority_writes:
            refuse_generic_write(self._model, "update", values)
        refuse_scope_column(self._model, "update", values)
        refuse_frozen_write(self._model, "update", values)
        # The managed columns move with the write (TimestampMixin's
        # updated_at) unless the caller named them.
        stamped = self._model._stamp_set_based_update(values)
        if stamped:
            values = {**values, **stamped}
        literals = {
            name: value
            for name, value in values.items()
            if not isinstance(value, Expression)
        }
        if not literals:
            return values
        checked = validate_write(self._model, literals)
        # An enum field's validator hands back the member; the column holds
        # its value, which is what the bind takes.
        return {
            name: (
                value
                if name not in checked
                else checked[name].value
                if isinstance(checked[name], enum.Enum)
                else checked[name]
            )
            for name, value in values.items()
        }

    async def delete(self):
        """Delete all matching rows. Returns number of deleted rows."""
        if self._model._meta.write_authority is not None and not self._authority_writes:
            refuse_generic_write(self._model, "delete", None)
        refuse_frozen_delete(self._model, "objects.delete")
        sql, params = self._build_delete()
        db = self._get_db(for_write=True)
        meta = self._model._meta
        if meta.file_columns:
            # The rows name stored files; the statement returns the paths it
            # let go, and they are removed once the delete commits.
            rows = await db.query(sql + file_returning_clause(meta), *params)
            rowcount = len(rows)
            await discard_deleted_row_files(meta, rows, db)
        else:
            rowcount = await db.execute(sql, *params)
        # Bulk delete doesn't go through Model.delete(), so invalidate here —
        # through the same door, so an open transaction defers the bump.
        await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
        return rowcount

    async def transition(
        self,
        *,
        expect: dict[str, BindValue],
        set: dict[str, BindValue],  # noqa: A002 — the verb's own vocabulary: expect a state, set a state
    ):
        """Move ONE row from an expected state to a new one, or report the loss.

        One statement: ``UPDATE … WHERE <this queryset's filters> AND
        <expect> RETURNING *``. The expected state is part of the WHERE, so the
        database decides the race: two callers that both read "pending" and both
        try to move it to "done" cannot both succeed — the second one's WHERE no
        longer matches the row the first one committed. That is the difference
        from reading the state, checking it in Python and writing afterwards,
        where both callers pass the check and the last write wins.

        Returns the row as it now stands (a model instance), or ``None`` when no
        row was in the expected state — the caller lost the race, or the row
        never matched. A transition names one row; a queryset whose filters
        match several in the expected state raises ``MultipleObjectsReturned``
        and the statement is rolled back (it runs in a transaction, a savepoint
        inside the caller's), so a mis-keyed transition cannot fan out.

        ``set`` values go through the same field validation ``update()`` applies,
        and an ``Expression`` (``F("n") + 1``) is allowed. Like ``update()``,
        this is set-based: no signals fire, the query cache is invalidated.
        """
        if not set:
            raise ValueError("transition: set must name at least one column")
        model = self._model
        target = self.filter(**expect) if expect else self
        db = target._get_db(for_write=True)
        async with db.transaction():
            rows = await target.update(returning=list(model._meta.column_names), **set)
            if len(rows) > 1:
                raise model.MultipleObjectsReturned(
                    f"transition matched {len(rows)} {model.__name__} rows; "
                    f"a transition names exactly one row"
                )
        if not rows:
            return None
        return model.from_record(rows[0])

    async def aggregate(self, **kwargs):
        """Compute aggregate values over the queryset. Returns a dict.

        Usage:
            stats = await Book.objects.aggregate(
                total=Sum("price"),
                avg_price=Avg("price"),
                count=Count("id"),
            )
            # stats == {"total": 299.50, "avg_price": 14.97, "count": 20}
        """
        sql, params, aliases = self._build_aggregate(kwargs)
        db = self._get_db()
        row = await db.query_one(sql, *params)
        if row is None:
            # Return defaults for empty result sets
            result = {}
            for alias, expr in kwargs.items():
                if isinstance(expr, Aggregate):
                    result[alias] = expr.empty_result_set_value
                else:
                    result[alias] = None
            return result

        return _row_to_dict(row, aliases)

    # --- SQL generation ---

    def _build_aggregate(
        self, aggregates: dict[str, Expression]
    ) -> tuple[str, list[BindValue], list[str]]:
        """Build the ``aggregate()`` statement: (sql, params, output aliases).

        The aggregates read bare column names of this model (``Sum("price")``,
        ``Count("id")``). A queryset that filters across a foreign key needs
        the related table joined, and beside a joined table a bare ``id`` or
        ``created_at`` is ambiguous. So a traversing queryset aggregates over
        a derived table: ``SELECT <aggregates> FROM (SELECT base.* FROM base
        LEFT JOIN … WHERE …) AS base`` — the inner SELECT is this queryset's
        own FROM and WHERE (the SELECT join builder, the mixin conditions
        qualified to the base table), and the outer one sees exactly one
        table under the base table's name, so every bare name means what it
        meant without the join. The joins are all many-to-one (a foreign key
        into its target's primary key), so the derived table holds each base
        row at most once: the aggregate is over exactly the rows the SELECT
        returns.

        An aggregate may itself read across a forward foreign key —
        ``aggregate(Sum("author__score"))``, a ``When(author__name=...)``
        inside a ``Case``: the path's join is added, and the derived table
        exposes the joined column under the path's own name
        (``t1."score" AS "author__score"``), which is the name the aggregate
        renders, so every aggregate is still over one table's columns. The
        aggregates are bound to that table like an annotation beside a join
        (``Expression.qualify``), with the model's reading of a key, so a
        ``When`` condition names the column its model names. A path across a
        reverse relation is refused by name: joined, it would multiply the
        rows being aggregated, which is the answer to a different question.

        An aggregate may read an annotation —
        ``annotate(total=F("price") * F("qty")).aggregate(Sum("total"))``. The
        annotation is a SELECT output, not a column, so the statement takes
        the derived-table form and the inner SELECT carries the annotation
        under its name (joined for any traversal it names), which the
        aggregate reads. An annotation that is itself an aggregate is a value
        per group, and the aggregate over it reads the grouped rows instead
        (``_build_aggregate_over_groups``).

        Not compiled-SQL cached: an aggregate expression binds its own values
        (a ``FILTER`` clause, a ``Value``) at positions the WHERE hit path does
        not collect.
        """
        model = self._model
        fields = model._meta.fields
        table = model._meta.table
        split = model._meta.key_splitter
        annotations = self._annotations
        # Every column path an aggregate names that traverses a relation, and
        # the join paths those traversals need.
        exposed: dict[str, None] = {}
        agg_fk_paths: set[str] = set()
        # The annotations an aggregate reads, which the derived table carries.
        carried: dict[str, None] = {}
        for alias, expr in aggregates.items():
            _validate_alias_name(alias, source="aggregate")
            if not isinstance(expr, Expression):
                raise TypeError(
                    f"aggregate() values must be Expression instances, got {type(expr)}"
                )
            # An aggregate's FILTER condition is a filter() condition: a path
            # across a reverse relation in it becomes a correlated EXISTS
            # against the aggregated row (``_normalize_q`` below), so only the
            # operand's own paths are refused for crossing one.
            filter_paths = (
                frozenset(expr.filter_paths())
                if isinstance(expr, Aggregate) and expr.filter is not None
                else frozenset()
            )
            for path in expr.column_paths():
                if path in fields:
                    continue
                if annotations and path.split("__", 1)[0] in annotations:
                    carried[path.split("__", 1)[0]] = None
                    continue
                if _classify_condition_key(path, model, annotations):
                    if path in filter_paths:
                        continue
                    raise NotImplementedError(
                        f"aggregate({alias}=...) names {path!r}, which crosses a "
                        f"reverse relation of {model.__name__}; joined, it would "
                        f"count each row once per related row. Aggregate the "
                        f"related model (filtered by this one), or annotate a "
                        f"Subquery."
                    )
                hops: set[str] = set()
                self._fk_paths_for_key(path, hops)
                if hops:
                    agg_fk_paths |= hops
                    exposed["__".join(split(path).column_path)] = None

        carried_exprs = {name: annotations[name] for name in carried}
        if any(
            isinstance(expr, Expression) and expr.contains_aggregate
            for expr in carried_exprs.values()
        ):
            return self._build_aggregate_over_groups(aggregates)
        for expr in carried_exprs.values():
            if not isinstance(expr, Expression):
                continue
            for path in expr.column_paths():
                if path not in fields and path.split("__", 1)[0] not in annotations:
                    self._fk_paths_for_key(path, agg_fk_paths)

        params: list[BindValue] = []
        # The WITH prefix binds first; the aggregate expressions and the WHERE
        # are numbered after it.
        cte_prefix_sql = self._cte_prefix(params) if self._ctes else ""

        # A slice (``[:10]``, ``limit(10)``) says which rows are aggregated:
        # the first ten in this queryset's order. A bare aggregate statement
        # has no row set to slice — ``SELECT SUM(x) FROM t LIMIT 10`` limits
        # the one result row, not the rows summed — so a sliced queryset
        # aggregates over the derived table, whose inner SELECT carries the
        # ordering and the LIMIT/OFFSET (and the joins its ordering needs).
        sliced = self._limit is not None or self._offset is not None
        fk_paths = self._get_fk_filter_paths(include_order_by=sliced)
        if agg_fk_paths:
            fk_paths = list(dict.fromkeys([*fk_paths, *sorted(agg_fk_paths)]))
        derived = bool(fk_paths or carried_exprs or sliced)
        # In the derived-table form the aggregates read the derived table's
        # columns — the base table's own, the exposed paths and the carried
        # annotations — under the base table's name. An annotation is a SELECT
        # output named as ``annotate()`` wrote it, so it is read unqualified,
        # exactly as the SELECT that defines it spells it. Over the base table
        # alone the columns render as written, and the scope still gives a
        # When condition the model's reading of its key.
        scope = (
            ModelColumnScope(table, {}, frozenset(carried_exprs), split, model, table)
            if derived
            else self._single_table_scope(table, set())
        )

        select_parts = []
        aliases = []
        for alias, expr in aggregates.items():
            expr = expr.qualify(scope)
            if isinstance(expr, Aggregate) and expr.filter is not None:
                expr = expr.with_filter_node(self._aggregate_filter_node(expr, scope))
            # A SELECT item: nothing beside it types a literal it holds.
            expr_sql, expr_params = expr.as_typed_sql(len(params))
            params.extend(expr_params)
            select_parts.append(f"{expr_sql} AS {alias}")
            aliases.append(alias)

        select_sql = f"{cte_prefix_sql}SELECT {', '.join(select_parts)} FROM "
        if not derived:
            sql = select_sql + qi(table)
            where_sql, where_params, _ = self._build_where_tree().compile(
                start_idx=len(params) + 1
            )
            if where_sql:
                params.extend(where_params)
                sql += f" WHERE {where_sql}"
            return sql, params, aliases

        joins, join_aliases = self._resolve_joins(
            extra_paths=fk_paths, include_select_related=False
        )
        columns = [f"{qi(table)}.*"]
        columns.extend(
            f"{self._qualify_column(path, table, join_aliases)} AS {qi(path)}"
            for path in exposed
        )
        # Each carried annotation, bound to the inner statement's tables the
        # way the SELECT that defines it binds it, typed as a SELECT item.
        annotation_scope = self._column_scope(table, join_aliases)
        for name, expr in carried_exprs.items():
            if isinstance(expr, Expression):
                if annotation_scope is not None:
                    expr = expr.qualify(annotation_scope)
                expr_sql, expr_params = expr.as_typed_sql(len(params))
                params.extend(expr_params)
                columns.append(f"{expr_sql} AS {name}")
            else:
                columns.append(f"{expr} AS {name}")
        where_sql, where_params, _ = self._build_where_tree(
            table, join_aliases
        ).compile(start_idx=len(params) + 1)
        params.extend(where_params)
        base = f"SELECT {', '.join(columns)} FROM {qi(table)} {' '.join(joins)}"
        if where_sql:
            base += f" WHERE {where_sql}"
        if sliced:
            if self._ordering:
                order_parts = []
                for name in self._ordering:
                    desc = name.startswith("-")
                    col = self._qualify_column(
                        name[1:] if desc else name, table, join_aliases
                    )
                    order_parts.append(f"{col} DESC" if desc else f"{col} ASC")
                base += f" ORDER BY {', '.join(order_parts)}"
            if self._limit is not None:
                params.append(self._limit)
                base += f" LIMIT ${len(params)}"
            if self._offset is not None:
                params.append(self._offset)
                base += f" OFFSET ${len(params)}"
        return f"{select_sql}({base}) AS {qi(table)}", params, aliases

    def _build_aggregate_over_groups(
        self, aggregates: dict[str, Expression]
    ) -> tuple[str, list[BindValue], list[str]]:
        """``aggregate()`` over an annotation that is itself an aggregate.

        ``values("author_id").annotate(n=Count("id")).aggregate(Avg("n"))``
        asks for an aggregate of the per-group values: the groups are this
        queryset's own rows, so the aggregate reads them as a derived table,
        ``SELECT <aggregates> FROM (<this queryset's SELECT>) AS base``, and
        the grouping, HAVING, ordering and slice are the ones the queryset
        states. The aggregates may name only what that SELECT returns — its
        ``values()`` fields and its annotations — and anything else is refused
        by name, as is an aggregate annotation with no ``values()`` to group
        by (there are no groups to aggregate over).
        """
        model = self._model
        table = model._meta.table
        annotations = self._annotations
        if not self._values_fields:
            raise NotImplementedError(
                f"aggregate() over an aggregate annotation of {model.__name__} "
                f"needs the rows grouped: call values(<group fields>) before "
                f"annotate(), so each row is one group."
            )
        outputs = (*self._values_fields, *annotations)
        for alias, expr in aggregates.items():
            for path in expr.column_paths():
                if not any(path == o or path.startswith(f"{o}__") for o in outputs):
                    raise NotImplementedError(
                        f"aggregate({alias}=...) names {path!r}, which the "
                        f"grouped rows it aggregates do not hold; they hold "
                        f"{', '.join(outputs)}."
                    )
        inner_sql, inner_params = self._build_select()
        params: list[BindValue] = list(inner_params)
        scope = self._single_table_scope(table, set(annotations))
        select_parts: list[str] = []
        aliases: list[str] = []
        for alias, expr in aggregates.items():
            expr_sql, expr_params = expr.qualify(scope).as_typed_sql(len(params))
            params.extend(expr_params)
            select_parts.append(f"{expr_sql} AS {alias}")
            aliases.append(alias)
        sql = f"SELECT {', '.join(select_parts)} FROM ({inner_sql}) AS {qi(table)}"
        return sql, params, aliases

    def _build_select(self, columns_override=None):
        """Build a SELECT query with JOINs, annotations, GROUP BY.

        Two-tier cache architecture:
        - FAST PATH (cache hit): compute structural key from filter keys + mixin
          state, collect bind params directly — NO WhereNode tree allocation.
        - SLOW PATH (cache miss): build WhereNode tree, compile to SQL, cache it.

        Pre-allocates the parts list with estimated capacity, uses list-based
        SQL assembly with a single join at the end to avoid O(n²) concatenation.

        ``columns_override``: when given (e.g. ``"1"`` from ``exists()``), the
        SELECT list is emitted verbatim as that string and annotation columns
        are skipped — no full column list is built, no ``.upper()`` splicing.
        It participates in the compile cache key so the overridden variant
        caches independently from the normal SELECT.
        """
        meta = self._model._meta
        table = meta.table

        # Cacheable if no Expression annotations (which have runtime params)
        has_expr_annotations = self._annotations and any(
            isinstance(expr, Expression) for expr in self._annotations.values()
        )
        # An Exists/NotExists filter takes part in the cache like any other
        # condition: its inner query's structural key is part of the WHERE
        # fingerprint and its bind values are collected on the hit path (see
        # _fast_where_key and _collect_where_params). An Exists whose inner
        # query cannot itself be cached marks this queryset _has_inline_rhs at
        # filter() time. CTE clauses inject a WITH prefix and their own
        # parameters, so with_cte() marks the queryset _has_inline_rhs too and
        # its params get collected + renumbered on every call.

        # ── FAST PATH: cache hit without tree construction ──
        if not has_expr_annotations and not self._has_inline_rhs:
            cache_key = self._fast_cache_key(meta)
            if columns_override is not None:
                # Distinct cache namespace so "SELECT 1" variants never
                # collide with the full-column SELECT for the same shape.
                cache_key = f"C{columns_override!r}\x1f{cache_key}"
            cached_sql = _compiled_sql_cache.get(cache_key)
            if cached_sql is not None:
                # CACHE HIT: collect params without building WhereNode tree.
                # LIMIT/OFFSET are trailing bound params (see the slow path) —
                # append them in the same order so $N numbering stays aligned.
                params = self._collect_where_params()
                if self._limit is not None:
                    params.append(self._limit)
                if self._offset is not None:
                    params.append(self._offset)
                return cached_sql, params

        # ── SLOW PATH: cache miss — full SQL generation ──
        joins: list[str] = []
        join_aliases: dict[str, str] = {}

        fk_paths = self._get_fk_filter_paths(include_order_by=True)
        # An annotation renders bare column names (Count("id"), F("score")),
        # and beside a joined table those are ambiguous or, worse, resolve to
        # the joined table's column of the same name. When the joins are there
        # only for the WHERE — nothing projects, orders by or select_relates a
        # joined column — the traversal moves into a primary-key semi-join and
        # the FROM keeps the base table alone, so every bare name means what it
        # means without the join. The rows selected are the same: the joins
        # are many-to-one, so they never multiply a base row. Decided from the
        # annotations, the select_related paths, the ordering, the values
        # fields and the filter keys, every one of which is in the cache key.
        where_joins_only = bool(
            fk_paths
            and self._annotations
            and not self._select_related
            and not self._projection_fk_paths()
        )
        if where_joins_only:
            fk_paths = []
        if self._select_related or fk_paths:
            joins, join_aliases = self._resolve_joins(extra_paths=fk_paths)

        table_alias = table if join_aliases else None

        # _build_where_tree() already drops conditions that target an AGGREGATE
        # annotation alias (e.g. `.annotate(c=Count(...)).filter(c__gt=1)`) — an
        # aggregate can't appear in WHERE. It (and any mixin override) stays the
        # canonical WHERE path. The dropped conditions become the HAVING tree.
        where_tree = self._build_where_tree(table_alias, join_aliases)
        _, _, having_filters, having_excludes = self._partition_having_conditions()
        having_tree = None
        if having_filters or having_excludes:
            having_tree = self._build_condition_tree(
                having_filters,
                having_excludes,
                table_alias,
                join_aliases,
                include_raw=False,
            )

        params: list[BindValue] = []

        # CTE prefix (task #197) — prepend `WITH [RECURSIVE] name AS (body)`
        # clauses. Each clause's `{idx}` placeholders are substituted
        # left-to-right with consecutive `$N` indices; the clause
        # parameters are appended to `params` so that any downstream
        # `len(params)+1` offset calculations for annotations/WHERE
        # naturally flow after the CTE parameter positions.
        cte_prefix_sql = self._cte_prefix(params) if self._ctes else ""

        # Each annotation's SELECT item, rendered (and its parameters bound)
        # before the column list, so an annotation values() names can stand
        # at its own position in that list (skipped entirely for a
        # columns_override probe). Beside a joined table every column an
        # annotation names is bound to its table first: a bare "id" is
        # ambiguous there, and a name only the joined table has would
        # silently read the joined column.
        scope = self._column_scope(table, join_aliases)
        annotation_items: dict[str, str] = {}
        for alias, expr in (
            () if columns_override is not None else self._annotations.items()
        ):
            if isinstance(expr, Expression):
                if scope is not None:
                    expr = expr.qualify(scope)
                # A SELECT item: nothing beside it types a literal it holds
                # (``annotate(v=Value(7))`` read back as the text ``'7'``).
                expr_sql, expr_params = expr.as_typed_sql(len(params))
                params.extend(expr_params)
                annotation_items[alias] = f"{expr_sql} AS {alias}"
            else:
                annotation_items[alias] = f"{expr} AS {alias}"

        # Build SELECT columns
        if columns_override is not None:
            # exists()-style probe: emit the literal SELECT list (e.g. "1")
            # and skip the annotation columns entirely — the caller only
            # cares whether a row matches, not about its values.
            columns = columns_override
        elif self._values_fields:
            # A traversed field reads a joined column whose own name is only
            # its last part ("t1"."name" for author__name); it is labelled
            # with the path the caller asked for, which is the key the row is
            # read back by — and "name" beside the base table's own "name"
            # would otherwise be two columns under one label.
            #
            # An annotation values() names is a SELECT output, not a column:
            # it is emitted once, as its own item, at the position values()
            # gave it (``values_list(..., flat=True)`` reads position 0). Named
            # as a bare column beside its item it was ``SELECT v, <expr> AS v``
            # — a reference to a column the table does not have.
            select_cols = []
            for f in self._values_fields:
                item = annotation_items.pop(f, None)
                if item is not None:
                    select_cols.append(item)
                elif join_aliases and "__" in f:
                    select_cols.append(
                        f"{self._qualify_column(f, table, join_aliases)} AS {qi(f)}"
                    )
                else:
                    select_cols.append(self._qualify_column(f, table, join_aliases))
            columns = ", ".join(select_cols)
        elif self._select_related:
            columns = self._build_joined_columns(table, join_aliases)
        else:
            col_names = meta.column_names
            if self._only is not None:
                # Always include the primary key — otherwise the hydrated
                # instance has no valid .pk, so it could not be saved, deleted
                # or refetched. only() never drops it. Preserve model column
                # order.
                only_set = set(self._only)
                only_set.add(meta.pk_field)
                col_names = [c for c in col_names if c in only_set]
            elif self._defer is not None:
                defer_set = set(self._defer)
                col_names = [c for c in col_names if c not in defer_set]
            columns = (
                ", ".join(f"{qi(table)}.{qi(c)}" for c in col_names)
                if joins
                else ", ".join(qi(c) for c in col_names)
            )

        # The annotations values() did not place, after the columns.
        if annotation_items:
            columns += ", " + ", ".join(annotation_items.values())

        # Assemble SQL parts list
        distinct = "DISTINCT " if self._distinct else ""
        parts = [f"SELECT {distinct}{columns} FROM {qi(table)}"]
        parts.extend(joins)

        # WHERE clause (compile tree → SQL + params)
        if where_joins_only:
            where_sql = self._traversal_semijoin(params, self._get_fk_filter_paths())
        else:
            where_sql, where_params, _ = where_tree.compile(start_idx=len(params) + 1)
            if where_sql:
                params.extend(where_params)
        if where_sql:
            parts.append(f"WHERE {where_sql}")

        # GROUP BY
        if self._group_by is True and self._annotations:
            group_cols = self._auto_group_by_columns(table, join_aliases)
            if group_cols:
                parts.append(f"GROUP BY {', '.join(group_cols)}")
        elif isinstance(self._group_by, list) and self._group_by:
            parts.append(f"GROUP BY {', '.join(self._group_by)}")

        # HAVING (filters on aggregate annotation aliases) — comes after GROUP BY,
        # its params numbered after the WHERE params.
        if having_tree is not None:
            having_sql, having_params, _ = having_tree.compile(
                start_idx=len(params) + 1
            )
            if having_sql:
                # Postgres HAVING cannot reference a SELECT output alias, so
                # expand `c` back to its aggregate expression (`COUNT(id)`).
                having_sql = self._expand_aggregate_aliases(having_sql, scope)
                params.extend(having_params)
                parts.append(f"HAVING {having_sql}")

        # ORDER BY
        if self._ordering:
            order_parts = []
            for field in self._ordering:
                desc = field.startswith("-")
                fname = field[1:] if desc else field
                col = self._qualify_column(fname, table, join_aliases)
                order_parts.append(f"{col} DESC" if desc else f"{col} ASC")
            parts.append(f"ORDER BY {', '.join(order_parts)}")

        # LIMIT/OFFSET are BOUND PARAMS, not inlined literals — otherwise every
        # distinct page (`LIMIT 20 OFFSET 40`, `OFFSET 60`, ...) compiles to a
        # different SQL string, blowing up both the ORM's compiled-SQL cache and
        # the fixed-size native query registry (one slot per page). Parameterized,
        # all pages of a query collapse to ONE `... LIMIT $n OFFSET $m` template.
        # They are appended AFTER the WHERE params so the $N numbering is
        # contiguous; the fast-path cache-hit branch mirrors this order.
        if self._limit is not None:
            params.append(self._limit)
            parts.append(f"LIMIT ${len(params)}")

        if self._offset is not None:
            params.append(self._offset)
            parts.append(f"OFFSET ${len(params)}")

        if self._for_update:
            lock = self._for_update.lstrip()
            if joins:
                # The rows this queryset returns are base-table rows, and those
                # are the rows it locks. A bare FOR UPDATE over a LEFT JOIN is
                # refused by PostgreSQL ("cannot be applied to the nullable side
                # of an outer join"), and it would lock the related rows too.
                lock = lock.replace("FOR UPDATE", f"FOR UPDATE OF {qi(table)}", 1)
            parts.append(lock)

        sql = " ".join(parts)
        if cte_prefix_sql:
            sql = cte_prefix_sql + sql

        # Cache the compiled SQL template — but NOT if a CTE, an expression
        # annotation, or an inline F()/subquery RHS was involved, since those
        # embed per-call SQL fragments or params the hit path does not collect
        # (a CTE sets _has_inline_rhs — see with_cte).
        if not has_expr_annotations and not self._has_inline_rhs:
            _store_compiled(_compiled_sql_cache, cache_key, sql)

        return sql, params

    def _cte_prefix(self, params: list[BindValue]) -> str:
        """The ``WITH [RECURSIVE] ...`` prefix of every ``with_cte`` clause.

        Each clause's ``{idx}`` placeholders become consecutive ``$N`` markers
        starting after whatever ``params`` already holds, and the clause's
        values are appended to ``params`` in that order — so a statement that
        emits the prefix first numbers everything after it from there. Every
        statement kind (SELECT, COUNT, UPDATE, DELETE, aggregate) prefixes with
        this, because a ``where_raw`` fragment naming the CTE is part of the
        queryset's WHERE and every one of them compiles that WHERE.
        """
        recursive = any(c.recursive for c in self._ctes)
        cte_fragments: list[str] = []
        for clause in self._ctes:
            body = clause.body_sql
            for p in clause.params:
                params.append(p)
                body = body.replace("{idx}", f"${len(params)}", 1)
            cte_fragments.append(f"{clause.name} AS ({body})")
        keyword = "WITH RECURSIVE " if recursive else "WITH "
        return keyword + ", ".join(cte_fragments) + " "

    def _fast_cache_key(self, meta) -> str:
        """Compute structural cache key WITHOUT building a WhereNode tree.

        The key is a STRING, and that is the point of its shape rather than an
        incidental encoding. The compiled-SQL cache is one dictionary all
        twenty-four server threads read on every query, and CPython looks a
        dictionary up through a specialised path when every key it holds is a
        string: two strings are compared by their cached hashes and then by
        identity or bytes. A tuple key takes the general path, which walks the
        tuple and reference-counts each member it touches — a write to memory
        every thread shares, on the one read this cache exists to make free.
        Measured across the four corners of the question (own dictionary or
        shared, key object identical or freshly built), the type of the key is
        the axis that decides whether the read scales.

        Every component is either a fixed-width flag, a hexadecimal number or a
        ``repr``, and the components are separated by a unit separator that a
        ``repr`` escapes and the other two cannot contain — so distinct query
        shapes cannot render to the same string.

        Compact path (common case: no values/only/defer/annotations/group_by/
        select_related/distinct/for_update) carries the model, the WHERE
        fingerprint and the shape. The full path carries everything, behind its
        own discriminator so the two families cannot collide.

        The ordering and the LIMIT flag are rendered once per queryset and kept
        on the instance: both are fixed the moment it exists — every chainable
        returns a clone rather than mutating — and rendering the ordering tuple
        costs more than everything else in the key put together, so a queryset
        executed more than once should pay it once. The memo is read inline
        rather than through a property because a property object is an ordinary
        shared object that every reader reference-counts, which is precisely
        the cost this key exists to remove.
        """
        shape_key = self._shape_key_cache
        if shape_key is None:
            # Two different orderings must never render alike, and joining on
            # the unit separator is injective here because ``order_by`` puts
            # every field name through the bare-identifier allowlist before it
            # can reach ``_ordering``: ASCII letters, digits and underscores,
            # optionally behind a leading minus. No reachable field name
            # contains the separator, so the join can be read back apart. An
            # empty ordering and an absent one render alike, which is right —
            # they compile the same SQL.
            shape_key = self._shape_key_cache = _ORDER_SEP.join(
                self._ordering or ()
            ) + ("L" if self._limit is not None else "N")

        is_common = (
            not self._values_fields
            and self._only is None
            and self._defer is None
            and not self._annotations
            and not self._select_related
            and not self._distinct
            and not self._for_update
            and not self._group_by
        )

        if is_common and self._offset is None:
            # Compact key — covers 90%+ of production queries (no offset, no
            # values/only/defer/annotations/group_by/select_related/distinct/
            # for_update). LIMIT is a bound param now, so only its PRESENCE
            # (not its value) changes the SQL — key on the flag so every
            # `.limit(n)` shares one cached template.
            return f"{meta.cache_key_prefix}S{self._fast_where_key()}\x1f{shape_key}"

        # Full key for complex queries
        if self._values_fields:
            col_key = ("v", tuple(self._values_fields))
        elif self._only is not None:
            col_key = ("o", tuple(sorted(self._only)))
        elif self._defer is not None:
            col_key = ("d", tuple(sorted(self._defer)))
        else:
            col_key = ()

        # An annotation contributes the SQL it compiles to, not its ``str``.
        # Most Expression classes define no ``__str__``, so ``str(expr)`` is the
        # default object repr — which carries an ADDRESS, and therefore renders
        # a fresh key for every call and fills the cache with one entry per
        # annotated query. ``_build_select`` never reaches this branch with an
        # Expression annotation (one disables the fast cache outright, because
        # its parameters vary per call), so no shipped path was affected; the
        # fingerprint is made structural anyway, because a fingerprint that is
        # only correct as long as nobody calls it from somewhere else is not a
        # fingerprint.
        ann_key = (
            tuple(
                (
                    alias,
                    expr.as_sql(0)[0] if isinstance(expr, Expression) else str(expr),
                )
                for alias, expr in self._annotations.items()
            )
            if self._annotations
            else ()
        )

        if self._group_by is True:
            gb_key: tuple = (True,)
        elif isinstance(self._group_by, list) and self._group_by:
            gb_key = tuple(self._group_by)
        else:
            gb_key = ()

        select_related = (
            tuple(sorted(self._select_related)) if self._select_related else ()
        )
        return (
            f"{meta.cache_key_prefix}F{col_key!r}\x1f{select_related!r}"
            f"\x1f{self._fast_where_key()}\x1f{ann_key!r}\x1f{shape_key}"
            f"{'O' if self._offset is not None else 'o'}"
            f"{'D' if self._distinct else 'd'}"
            f"\x1f{(self._for_update or '')!r}\x1f{gb_key!r}"
        )

    def _fast_where_key(self) -> str:
        """Structural fingerprint for WHERE clause only (no tree needed).

        Simple filters (no Q, no raw WHERE): the Zig native FNV-1a hash, in
        hexadecimal. Q objects / raw WHERE: the ``repr`` of the structural
        traversal Q needs anyway.

        Both are text, for the reason :meth:`_fast_cache_key` gives, and the two
        cannot be confused for one another: a hexadecimal number begins with a
        digit or a minus sign and a ``repr`` of a tuple begins with a bracket.
        ``hex`` rather than a format specification because it is the cheaper of
        the two by a measurable margin on this path.
        """
        if not self._has_q and not self._raw_wheres and not self._has_exists:
            # Zig native hash: iterates filter/exclude tuples directly, zero list alloc
            native_hash = _native_where_hash(self._filters, self._excludes)
            mixin = self._mixin_cache_key()
            return f"{hex(native_hash)}{mixin!r}" if mixin else hex(native_hash)

        # Q objects require recursive _structural_key() traversal; an Exists
        # contributes its inner query's whole structural key (the native hash
        # sees only that a value is there, not what the subquery is).
        filter_keys = tuple(
            ("__q__", v._structural_key())
            if k == "__q__"
            else (k, _exists_structural_key(v))
            if k == "__exists__"
            else (k, _value_shape(v))
            for k, v in self._filters
        )
        exclude_keys = tuple(
            ("__q__", (~v)._structural_key())
            if k == "__q__"
            else (k, _exists_structural_key(v))
            if k == "__exists__"
            else (k, _value_shape(v))
            for k, v in self._excludes
        )
        raw_keys = tuple(t for t, _ in self._raw_wheres)
        return repr((filter_keys, exclude_keys, raw_keys, self._mixin_cache_key()))

    def _mixin_cache_key(self) -> tuple:
        """Mixin state contributing to cache key. Overridden by mixin QuerySets."""
        return ()

    _PASSTHROUGH_SUFFIXES = PASSTHROUGH_SUFFIXES

    def _collect_where_params(
        self, target: list[BindValue] | None = None
    ) -> list[BindValue]:
        """Collect WHERE bind params WITHOUT building a WhereNode tree.

        Fast-path for cache hits. Inlines passthrough lookups (exact, gt, gte,
        lt, lte, iexact, regex, iregex) as direct append — no bind_params()
        call, no list allocation. Uses rfind for suffix extraction (no rsplit list).

        If target is provided, appends to it (for UPDATE which has SET params first).
        """
        params = target if target is not None else []
        _passthrough = self._PASSTHROUGH_SUFFIXES

        # An ``__exists__`` entry reaches the non-passthrough branch (its key
        # ends in ``__`` with an empty suffix), so it is recognised there and
        # the plain-column appends above it pay nothing for it.
        for key, value in self._filters:
            if key == "__q__" and isinstance(value, Q):
                value._collect_bind_params(params)
            elif value is not None:
                sep = key.rfind("__")
                if sep < 0 or key[sep + 2 :] in _passthrough:
                    params.append(value)
                elif key == "__exists__":
                    _collect_exists_params(value, params)
                else:
                    params.extend(resolve_bind_params(key, value))
            else:
                params.extend(resolve_bind_params(key, value))

        for key, value in self._excludes:
            if key == "__q__" and isinstance(value, Q):
                value._collect_bind_params(params)
            elif value is not None:
                sep = key.rfind("__")
                if sep < 0 or key[sep + 2 :] in _passthrough:
                    params.append(value)
                elif key == "__exists__":
                    _collect_exists_params(value, params)
                else:
                    params.extend(resolve_bind_params(key, value))
            else:
                params.extend(resolve_bind_params(key, value))

        for _, raw_params in self._raw_wheres:
            params.extend(raw_params)

        self._collect_mixin_params(params)

        return params

    def _collect_mixin_params(self, params: list[BindValue]) -> None:
        """Append mixin-injected bind params. Overridden by mixin QuerySets."""
        pass

    def _exists_structural_key(self, negated: bool) -> tuple:
        """What an ``[NOT] EXISTS (this query)`` condition compiles from.

        Everything its compiled SQL depends on: which of the two it is, this
        query's complete SELECT cache key (its model included), and the
        positions and field names of its ``OuterRef`` values — the SELECT key
        alone cannot tell ``user_id=OuterRef("user_id")`` from ``user_id=5``
        (both are one bound scalar to it), and the outer compile splices a
        column reference in for the first and binds the second.
        """
        outer_refs = tuple(
            (i, p.field)
            for i, p in enumerate(_inner_select_params(self))
            if isinstance(p, OuterRef)
        )
        return (negated, self._fast_cache_key(self._model._meta), outer_refs)

    def _append_exists_params(self, params: list[BindValue]) -> None:
        """Append what ``[NOT] EXISTS (this query)`` binds, in ``$N`` order.

        This query's SELECT parameters with every ``OuterRef`` taken out — the
        compile replaced each of those with a column reference to the outer
        table, so it binds nothing — which is the list
        ``_compile_exists_filter`` ends with once it has removed its sentinels.
        """
        for p in _inner_select_params(self):
            if not isinstance(p, OuterRef):
                params.append(p)

    def _build_count(self):
        """Build a COUNT query. Fast-path cached."""
        meta = self._model._meta
        table = meta.table

        # Inline F()/subquery RHS embeds per-call SQL/params — not fast-cacheable,
        # and neither is a CTE prefix, whose values the hit path does not collect
        # (with_cte sets _has_inline_rhs for that reason).
        use_cache = not self._has_inline_rhs
        if use_cache:
            # Fast-path cache key (no tree)
            count_key = f"{meta.cache_key_prefix}N{self._fast_where_key()}"
            cached_sql = _compiled_count_cache.get(count_key)
            if cached_sql is not None:
                return cached_sql, self._collect_where_params()

        # Cache miss — build full SQL
        join_aliases: dict[str, str] = {}
        joins: list[str] = []
        fk_paths = self._get_fk_filter_paths()
        if self._select_related or fk_paths:
            joins, join_aliases = self._resolve_joins(extra_paths=fk_paths)

        table_alias = table if join_aliases else None
        where_tree = self._build_where_tree(table_alias, join_aliases)

        params: list[BindValue] = []
        # The WITH prefix binds first, so the WHERE is numbered after it.
        cte_prefix_sql = self._cte_prefix(params) if self._ctes else ""
        parts = [f"{cte_prefix_sql}SELECT COUNT(*) FROM {qi(table)}"]
        parts.extend(joins)

        where_sql, where_params, _ = where_tree.compile(start_idx=len(params) + 1)
        if where_sql:
            params.extend(where_params)
            parts.append(f"WHERE {where_sql}")

        sql = " ".join(parts)
        if use_cache:
            _store_compiled(_compiled_count_cache, count_key, sql)

        return sql, params

    def _build_update(
        self,
        values,
        returning: list[str] | None = None,
        replaced_files: tuple[str, ...] = (),
    ):
        """Build an UPDATE query with optional RETURNING clause.

        ``replaced_files`` names file columns whose before/after paths the
        statement returns too (:func:`replaced_files_returning`), for
        ``update()`` to remove a replaced file after COMMIT.

        Cached by SET column names + WHERE structure + returning spec.
        """
        meta = self._model._meta
        table = meta.table

        # A slice (limit/offset) cannot be honored by a bare UPDATE — PostgreSQL
        # UPDATE has no LIMIT/OFFSET. Silently ignoring it would update EVERY
        # matching row (data-loss bug), so refuse it.
        if self._limit is not None or self._offset is not None:
            raise TypeError("Cannot update a query once a slice has been taken.")

        # Validate returning early (before cache lookup)
        if returning is not None and not returning:
            raise ValueError("returning must be a non-empty list of column names")

        # Validate every SET key and RETURNING column against the model's own
        # fields BEFORE they are interpolated as identifiers (and before the
        # compiled-SQL cache is consulted/populated — an unvalidated key would
        # otherwise poison the cache with injected SQL). This makes .update()
        # safe even when a caller spreads a user-controlled dict of column names,
        # and turns a typo into a clear error.
        valid_cols = meta.column_names
        for col in values:
            # Accept a field name ("author") or its column ("author_id" for FKs);
            # reject anything else (typo or an injected identifier).
            if col not in meta.fields and col not in valid_cols:
                raise ValueError(
                    f"update: {col!r} is not a field of {self._model.__name__}; "
                    f"valid fields: {sorted(meta.fields)}"
                )
        if returning is not None:
            for col in returning:
                if col not in valid_cols and col not in meta.fields:
                    raise ValueError(
                        f"update: returning column {col!r} is not a field of "
                        f"{self._model.__name__}"
                    )

        # A column declared with create_field(...) stores the form its own
        # field says it stores, and the set-based path is no exception: without
        # this, .update(secret=...) writes the CLEAR value into a column every
        # other path reads as ciphertext and writes as ciphertext, so the table
        # holds two different encodings of one column and neither the write nor
        # the read that follows it raises.
        #
        # The translation happens here, once, before either branch below reads
        # the values — the compiled-SQL cache HIT path binds values.values()
        # directly and the MISS path walks the same mapping, so translating in
        # either one alone would leave the other writing the untranslated form.
        # Once is not tidiness: EncryptedField.to_db_value is not idempotent.
        #
        # An Expression value — F("score") + 1 — is passed through untouched. It
        # is SQL, not a value: it compiles into the SET clause and the column it
        # reads is the stored form already, so there is nothing to translate and
        # handing it to a field's validate() would reject the expression object.
        tz_cols = meta.timestamptz_columns
        if tz_cols:
            for col, val in values.items():
                if col in tz_cols:
                    refuse_naive_instant(self._model.__name__, col, val)
        custom_cols = meta.custom_field_columns
        if custom_cols:
            translated: dict[str, object] = {}
            for col, val in values.items():
                custom = custom_cols.get(col)
                translated[col] = (
                    val
                    if custom is None or isinstance(val, Expression)
                    else apply_to_db(custom, val)
                )
            values = translated
        # A container column is written in the form save() writes it — its
        # JSON form, or an array's list — for the same once-for-both-branches
        # reason; an Expression is SQL and passes through.
        container_cols = self._model.__dhi_stored_container_columns__
        if container_cols:
            json_writers = self._model.__dhi_container_writers__
            values = {
                col: (
                    stored_container_value(json_writers, col, val)
                    if col in container_cols and not isinstance(val, Expression)
                    else val
                )
                for col, val in values.items()
            }

        # Cache key: model + SET columns (not values) + WHERE structure + returning.
        # Skip cache when any SET value is an Expression (F, CombinedExpression)
        # OR the WHERE has an inline F()/subquery RHS — both embed per-call SQL —
        # OR a CTE prefix binds values the hit path does not collect.
        has_expressions = any(isinstance(v, Expression) for v in values.values())
        use_cache = not has_expressions and not self._has_inline_rhs
        if use_cache:
            set_cols = tuple(values.keys())
            ret_key = tuple(returning) if returning is not None else ()
            update_key = (
                f"{meta.cache_key_prefix}U{set_cols!r}"
                f"\x1f{self._fast_where_key()}\x1f{ret_key!r}"
            )
            if replaced_files:
                # The versioned update compiles the same SET without these.
                update_key += f"\x1fF{replaced_files!r}"
            cached_sql = _compiled_sql_cache.get(update_key)
            if cached_sql is not None:
                # Cache hit: collect SET values + WHERE params
                params = list(values.values())
                self._collect_where_params(target=params)
                return cached_sql, params

        # Cache miss: build full SQL. The WITH prefix binds first, so the SET
        # and WHERE values are numbered after it.
        params: list[BindValue] = []
        cte_prefix_sql = self._cte_prefix(params) if self._ctes else ""
        set_parts = []
        # An UPDATE names one table; the scope renders its columns as written
        # and gives a When condition in a SET (``Case(When(pk=...))``) the
        # model's reading of its key.
        set_scope = self._single_table_scope(table, set()) if has_expressions else None
        for col, val in values.items():
            if isinstance(val, Expression):
                # A bare Value is assigned to the column and takes its type,
                # as a plain value does. A literal inside arithmetic stands
                # beside a column, and untyped the server infers it from that
                # column: ``x = (int_col + $1)`` reads 1.5 as an integer and
                # refuses it. Rendered as an operand it carries its own type,
                # and the result is assigned (cast) to the column.
                qualified = val.qualify(set_scope)
                expr_sql, expr_params = (
                    qualified.as_sql(len(params))
                    if isinstance(val, Value)
                    else qualified.as_operand_sql(len(params))
                )
                params.extend(expr_params)
                set_parts.append(f"{qi(col)} = {expr_sql}")
            else:
                params.append(val)
                set_parts.append(f"{qi(col)} = ${len(params)}")

        parts = [f"{cte_prefix_sql}UPDATE {qi(table)} SET {', '.join(set_parts)}"]

        where_sql = self._write_where(params)
        if where_sql:
            parts.append(f"WHERE {where_sql}")

        if replaced_files:
            parts.append(
                replaced_files_returning(replaced_files, returning or ()).lstrip()
            )
        elif returning is not None:
            parts.append(f"RETURNING {', '.join(qi(c) for c in returning)}")

        sql = " ".join(parts)
        if use_cache:
            _store_compiled(_compiled_sql_cache, update_key, sql)
        return sql, params

    def _build_delete(self):
        """Build a DELETE query. Cached by WHERE structure."""
        meta = self._model._meta
        table = meta.table

        # A slice (limit/offset) cannot be honored by a bare DELETE — PostgreSQL
        # DELETE has no LIMIT/OFFSET. Silently ignoring it would delete EVERY
        # matching row (data-loss bug), so refuse it.
        if self._limit is not None or self._offset is not None:
            raise TypeError("Cannot delete a query once a slice has been taken.")

        # Cache key: model + WHERE structure. Inline F()/subquery RHS embeds
        # per-call SQL/params, and a CTE prefix binds values the hit path does
        # not collect (with_cte sets _has_inline_rhs), so neither is fast-cacheable.
        use_cache = not self._has_inline_rhs
        if use_cache:
            delete_key = f"{meta.cache_key_prefix}D{self._fast_where_key()}"
            cached_sql = _compiled_sql_cache.get(delete_key)
            if cached_sql is not None:
                return cached_sql, self._collect_where_params()

        # Cache miss: build full SQL
        params: list[BindValue] = []
        cte_prefix_sql = self._cte_prefix(params) if self._ctes else ""
        parts = [f"{cte_prefix_sql}DELETE FROM {qi(table)}"]

        where_sql = self._write_where(params)
        if where_sql:
            parts.append(f"WHERE {where_sql}")

        sql = " ".join(parts)
        if use_cache:
            _store_compiled(_compiled_sql_cache, delete_key, sql)
        return sql, params

    def _write_where(self, params: list[BindValue]) -> str:
        """The WHERE condition of an UPDATE or DELETE of this queryset's rows.

        Appends its bind values to ``params``, numbered after what ``params``
        already holds, and returns the condition without the ``WHERE``
        keyword ("" when the queryset has none).

        A filter that traverses a foreign key (``author__name="x"``) names a
        column of another table, which the SELECT reaches through a LEFT JOIN.
        An UPDATE or DELETE has no JOIN clause, so the condition selects the
        rows by primary key instead: ``pk IN (SELECT pk FROM base LEFT JOIN …
        WHERE …)``, the subquery being exactly the FROM and WHERE of this
        queryset's SELECT — the same join builder, the same NULL handling of
        a missing related row, the same mixin conditions qualified to the base
        table, the same Exists correlation (inside the subquery the base table
        name is the inner FROM, the nearest scope). The statement therefore
        writes exactly the rows the SELECT returns. A composite key compares as
        a row value. The SET clause, F() expressions and RETURNING stay in the
        outer statement, whose only table is the target, so their bare column
        names cannot become ambiguous against a joined table — which is why
        this is the shape rather than PostgreSQL's ``UPDATE … FROM`` /
        ``DELETE … USING``: those put the joined tables beside the target
        (every bare name in SET and RETURNING can collide with one), and they
        join inner, so a filter the LEFT JOIN answers for a row with no
        related row (``author__name__isnull=True``) would write nothing.

        A queryset that traverses nothing compiles exactly as before: its
        conditions directly, unqualified.
        """
        fk_paths = self._get_fk_filter_paths()
        if not fk_paths:
            where_sql, where_params, _ = self._build_where_tree().compile(
                start_idx=len(params) + 1
            )
            if where_sql:
                params.extend(where_params)
            return where_sql
        return self._traversal_semijoin(params, fk_paths)

    def _traversal_semijoin(self, params: list[BindValue], fk_paths: list[str]) -> str:
        """``pk IN (SELECT pk FROM base LEFT JOIN … WHERE …)`` for ``fk_paths``.

        The condition that selects this queryset's rows by primary key when its
        WHERE traverses foreign keys and the statement around it must not see
        the joined tables (see ``_write_where``). Binds the WHERE values into
        ``params`` after what it already holds.
        """
        meta = self._model._meta
        table = meta.table
        joins, join_aliases = self._resolve_joins(
            extra_paths=fk_paths, include_select_related=False
        )
        where_sql, where_params, _ = self._build_where_tree(
            table, join_aliases
        ).compile(start_idx=len(params) + 1)
        params.extend(where_params)
        pk_cols = meta.pk_fields
        inner_cols = ", ".join(f"{qi(table)}.{qi(c)}" for c in pk_cols)
        outer_cols = (
            qi(pk_cols[0])
            if len(pk_cols) == 1
            else f"({', '.join(qi(c) for c in pk_cols)})"
        )
        subquery = f"SELECT {inner_cols} FROM {qi(table)} {' '.join(joins)}"
        if where_sql:
            subquery += f" WHERE {where_sql}"
        return f"{outer_cols} IN ({subquery})"

    def _nullable_columns(self) -> frozenset[str]:
        """Cached set of this model's nullable DB column names."""
        return _model_nullable_columns(self._model)

    def _negation_nullable(self, join_aliases: dict[str, str] | None) -> frozenset[str]:
        """The column paths a negated condition must treat as possibly NULL.

        The base model's nullable columns, and — when the WHERE is compiled
        against joins — every traversed column path that can read NULL: one
        behind a nullable foreign key (the LEFT JOIN finds no related row) or
        one that is itself nullable on its model. ``exclude(author__name="x")``
        then keeps the books with no author, as it keeps a book whose own
        nullable column is NULL: ``NOT (t1.name = $1) OR t1.name IS NULL``.
        Without it the bare ``NOT (...)`` is NULL for those rows and drops them.
        """
        base = _model_nullable_columns(self._model)
        if not join_aliases:
            return base
        paths: set[str] = set()
        for key in self._collect_filter_keys():
            parts = key.split("__")
            model = self._model
            maybe_null = False
            for i, part in enumerate(parts):
                fields = model._meta.fields
                field_meta = fields.get(part)
                column = part
                if (not field_meta or not field_meta.foreign_key) and (
                    f"{part}_id" in fields
                ):
                    column = f"{part}_id"
                    field_meta = fields[column]
                if field_meta is None:
                    break
                nullable_here = column in _model_nullable_columns(model)
                if i > 0 and (maybe_null or nullable_here):
                    paths.add("__".join(parts[: i + 1]))
                if not field_meta.foreign_key or i == len(parts) - 1:
                    break
                related = _get_model_by_table(field_meta.foreign_key)
                if related is None:
                    break
                maybe_null = maybe_null or nullable_here
                model = related
        return base | paths if paths else base

    def _aggregate_annotation_aliases(self) -> set[str]:
        """Annotation aliases whose expression is an aggregate (Count/Sum/...)."""
        return {
            alias
            for alias, expr in self._annotations.items()
            if isinstance(expr, Expression) and expr.contains_aggregate
        }

    def _column_scope(
        self, table: str, join_aliases: dict[str, str]
    ) -> ColumnScope | None:
        """How an annotation's column names bind in this statement.

        None when there is no annotation to bind. With a joined table, a scope
        whose ``column`` is the one qualifier the WHERE, ORDER BY and values()
        columns use: the base table's column, or the joined alias's for a path
        that traverses. With the base table alone, a scope that renders every
        column as written (a bare name means the base table's column) and
        still carries the model's reading of a key, so a ``When`` condition
        means what a filter would — ``When(pk=...)`` the primary-key column.
        """
        annotations = self._annotations
        if not annotations:
            return None
        aliases = set(annotations)
        if not join_aliases:
            return self._single_table_scope(table, aliases)
        return ModelColumnScope(
            table,
            join_aliases,
            frozenset(aliases),
            self._model._meta.key_splitter,
            self._model,
            table,
        )

    def _aggregate_filter_node(self, agg: Aggregate, scope: ColumnScope) -> WhereNode:
        """An aggregate's FILTER condition, compiled as a ``filter()`` condition
        of this queryset is: pk aliases resolved, ``__in`` values materialized,
        custom-field values in their stored form, a key that names nothing
        refused by name, and a path across a reverse relation rewritten into a
        correlated EXISTS against the aggregated row — so ``Count("id",
        filter=Q(book__title="x"))`` counts each author once whether one of its
        books matches or ten do, instead of joining and counting the books.
        A negated leaf gets the same NULL demotion ``exclude()`` gives it."""
        normalized = _normalize_q(agg.filter, self)
        return normalized.to_node(
            scope.table,
            scope.join_aliases,
            set(scope.annotation_aliases),
            self._negation_nullable(None),
            _exists_compiler(self, scope.table),
            scope.split,
            operand_casts=True,
        )

    def _single_table_scope(self, table: str, aliases: set[str]) -> ColumnScope:
        """A scope for a statement over the base table alone.

        Columns render as written — a bare, quoted name — and an annotation
        alias as ``annotate()`` spelled it; what the scope adds is the model's
        reading of a key (``model_key_splitter``) for the ``When`` conditions
        it binds, which compile against ``table``.
        """
        return ModelColumnScope(
            table,
            {},
            frozenset(aliases),
            self._model._meta.key_splitter,
            self._model,
            None,
        )

    def _expand_aggregate_aliases(self, sql: str, scope: ColumnScope | None) -> str:
        """Replace aggregate-annotation aliases in a HAVING fragment with their
        SQL expression (Postgres forbids output-alias references in HAVING).

        Substitutes all aliases in a single pass so a replacement is never
        re-scanned. Only the aliases the fragment names are expanded: an
        aggregate the HAVING does not mention (a ``Coalesce(Sum(...), 0.0)``
        selected beside ``filter(n__gte=3)``) is no business of it. An
        aggregate the HAVING does name whose expression binds parameters
        isn't supported here (they'd duplicate/reorder params) — raise
        clearly.
        """
        agg = {
            alias
            for alias in self._aggregate_annotation_aliases()
            if re.search(rf"\b{re.escape(alias)}\b", sql)
        }
        if not agg:
            return sql
        expr_map: dict[str, str] = {}
        for alias in agg:
            expr = self._annotations.get(alias)
            if scope is not None:
                expr = expr.qualify(scope)
            expr_sql, expr_params = expr.as_sql(0)
            if expr_params:
                raise NotImplementedError(
                    f"filter() on aggregate annotation '{alias}' whose "
                    f"expression binds parameters is not supported on this "
                    f"branch (HAVING would duplicate its parameters)."
                )
            expr_map[alias] = expr_sql
        pattern = r"\b(" + "|".join(re.escape(a) for a in expr_map) + r")\b"
        return re.sub(pattern, lambda m: expr_map[m.group(1)], sql)

    def _partition_having_conditions(self):
        """Split filters/excludes into (where, having) by aggregate-alias usage.

        A simple leaf condition whose column is an aggregate annotation alias
        (e.g. ``filter(c__gt=1)`` after ``annotate(c=Count("id"))``) must go to
        HAVING, not WHERE. Q/Exists entries and plain-column conditions stay in
        WHERE. Returns ``(where_filters, where_excludes, having_filters,
        having_excludes)``.

        A queryset with no annotations — nearly every one — answers without
        walking the annotation mapping at all. That mapping is usually the
        manager's own empty dict, carried forward by every clone and shared by
        every thread, and iterating a shared container is a touch on it.
        """
        if not self._annotations:
            return self._filters, self._excludes, [], []
        agg = self._aggregate_annotation_aliases()
        if not agg:
            return self._filters, self._excludes, [], []

        def _is_agg_key(key: str) -> bool:
            return not key.startswith("__") and key.split("__", 1)[0] in agg

        wf, hf = [], []
        for entry in self._filters:
            (hf if _is_agg_key(entry[0]) else wf).append(entry)
        we, he = [], []
        for entry in self._excludes:
            (he if _is_agg_key(entry[0]) else we).append(entry)
        return wf, we, hf, he

    def _build_where_tree(
        self,
        table_alias: str | None = None,
        join_aliases: dict[str, str] | None = None,
    ) -> WhereNode:
        """Build the WHERE clause as a composable WhereNode tree.

        Excludes conditions that target an aggregate annotation alias — those
        belong in HAVING and are built separately by the SELECT compiler. Mixin
        QuerySets override this to append their own WHERE conditions as children,
        so its signature must stay ``(table_alias, join_aliases)``.

        No param indexing here — that happens during WhereNode.compile().
        """
        where_filters, where_excludes, _, _ = self._partition_having_conditions()
        return self._build_condition_tree(
            where_filters, where_excludes, table_alias, join_aliases, include_raw=True
        )

    def _build_condition_tree(
        self,
        filters,
        excludes,
        table_alias: str | None = None,
        join_aliases: dict[str, str] | None = None,
        include_raw: bool = True,
    ) -> WhereNode:
        """Build a WhereNode tree from explicit filter/exclude lists.

        Shared by WHERE (via ``_build_where_tree``) and HAVING (SELECT compiler).
        NOT overridden by mixins, so the HAVING tree never inherits a mixin's
        WHERE-only condition. ``include_raw`` appends raw WHERE fragments (WHERE
        only). Negated leaves get Django-style NULL demotion for nullable columns.
        """
        root = WhereNode(connector="AND")
        # Copied only when there is something to copy: the mapping is usually
        # the manager's shared empty dict, and copying a shared container
        # takes its lock where testing it for emptiness does not.
        annotations = self._annotations
        annotation_aliases = set(annotations) if annotations else set()
        # Only a negated condition asks which columns can be NULL: an exclude,
        # or a Q that may carry a ~Q inside it. A tree of plain filter()
        # conditions never reads the answer, so it is fetched on first need.
        nullable: frozenset[str] | None = None
        # Outer table name used for OuterRef substitution in Exists subqueries.
        outer_table = table_alias or self._model._meta.table
        # Compiles an EXISTS leaf inside a Q (a condition across a reverse
        # relation) against this query's table. Built only when there is one.
        exists_compiler = (
            _exists_compiler(self, outer_table) if self._has_exists else None
        )
        # Every leaf key is read against this model: a column named like a
        # transform (``year``) is that column, on this table or across a join.
        split = self._model._meta.key_splitter

        for key, value in filters:
            if key == "__q__" and isinstance(value, Q):
                if nullable is None:
                    nullable = self._negation_nullable(join_aliases)
                q_node = value.to_node(
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    nullable,
                    exists_compiler,
                    split,
                    operand_casts=True,
                )
                if not q_node.is_empty:
                    root.children.append(q_node)
            elif key == "__exists__":
                # Exists / NotExists correlated subquery — compile the
                # inner queryset with OuterRef values resolved to
                # outer_table.field references.
                exists_node = self._compile_exists_filter(
                    value, outer_table, negate=False
                )
                root.children.append(exists_node)
            else:
                node = resolve_lookup_node(
                    key,
                    value,
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    split,
                    operand_casts=True,
                )
                root.children.append(node)

        if excludes and nullable is None:
            nullable = self._negation_nullable(join_aliases)
        for key, value in excludes:
            if key == "__q__" and isinstance(value, Q):
                negated = ~value
                q_node = negated.to_node(
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    nullable,
                    exists_compiler,
                    split,
                    operand_casts=True,
                )
                if not q_node.is_empty:
                    root.children.append(q_node)
            elif key == "__exists__":
                # exclude(Exists(...)) → NOT EXISTS (...) at compile time.
                exists_node = self._compile_exists_filter(
                    value, outer_table, negate=True
                )
                root.children.append(exists_node)
            else:
                node = resolve_exclude_node(
                    key,
                    value,
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    nullable,
                    split,
                    operand_casts=True,
                )
                root.children.append(node)

        # Raw WHERE fragments: convert {idx} placeholders to {}
        if include_raw:
            for sql_template, raw_params in self._raw_wheres:
                template = sql_template
                for _ in raw_params:
                    template = template.replace("{idx}", "{}", 1)
                root.children.append(
                    WhereNode(template=template, bind_values=list(raw_params))
                )

        return root

    def _compile_exists_filter(
        self, exists_expr, outer_table: str, negate: bool
    ) -> WhereNode:
        """Compile an `Exists` / `NotExists` expression into a WhereNode.

        The inner queryset is compiled to SQL with any `OuterRef("field")`
        values in its filter list replaced by raw SQL fragments of the
        form `outer_table.field`. The resulting `$N` parameter markers
        are rewritten to `{}` placeholders so the outer WhereNode's
        compile can renumber them against the outer query's bind params.
        """
        # Determine negation from both exclude() semantics AND from any
        # pre-existing NotExists class wrap (user did `~Exists(...)`).
        effective_negate = negate
        if isinstance(exists_expr, NotExists):
            effective_negate = not effective_negate

        inner_qs = exists_expr.queryset

        # Detect OuterRef values in the inner queryset's filter list.
        # Replace each with a unique raw-SQL sentinel string that
        # survives the normal compile, then substitute the sentinel
        # for `outer_table.field` in the final SQL.
        #
        # Sentinel tokens include a 128-bit per-call random nonce so
        # that no user-supplied filter value can ever collide with
        # them — even adversarial input that hard-codes the literal
        # `__HYPER_OUTERREF_*__` prefix. Without the nonce, passing
        # `title="__HYPER_OUTERREF_1__"` as a filter value would make
        # `sub_params.index(token)` return the user's value instead of
        # the injected sentinel, scrambling the OuterRef substitution;
        # the per-call nonce eliminates the collision risk entirely.
        # Regression-covered by `scripts/test_orm_subquery_fuzz.py`.
        nonce = token_hex(16)
        patched_filters = []
        patched_excludes = []
        # (sentinel_token, sql_fragment, outer field name)
        sentinels: list[tuple[str, str, str]] = []
        counter = [0]

        def _make_sentinel(field_name: str) -> str:
            counter[0] += 1
            token = f"__HYPER_OUTERREF_{nonce}_{counter[0]}__"
            sentinels.append((token, f"{qi(outer_table)}.{qi(field_name)}", field_name))
            return token

        def _scan_value(val):
            if isinstance(val, OuterRef):
                return _make_sentinel(val.field)
            return val

        for k, v in inner_qs._filters:
            if k == "__q__" and isinstance(v, Q):
                # Q subtree — walk its children for OuterRefs too
                patched_filters.append((k, _walk_q_for_outerref(v, _make_sentinel)))
            else:
                patched_filters.append((k, _scan_value(v)))

        for k, v in inner_qs._excludes:
            if k == "__q__" and isinstance(v, Q):
                patched_excludes.append((k, _walk_q_for_outerref(v, _make_sentinel)))
            else:
                patched_excludes.append((k, _scan_value(v)))

        # Build a sibling queryset with patched filters — avoid mutating
        # the user's original queryset.
        patched = inner_qs._clone(filters=patched_filters, excludes=patched_excludes)
        sub_sql, sub_params = patched._build_select()

        # Replace OuterRef sentinels with `outer_table.field` raw SQL.
        for token, sql_fragment, field_name in sentinels:
            # The sentinel appears as a bound string param in sub_sql
            # and in sub_params. Remove it from params and splice the
            # SQL fragment directly into sub_sql at the param position.
            # Strategy: find `$N` placeholders whose corresponding param
            # is the sentinel, and replace with the raw fragment.
            try:
                param_idx = sub_params.index(token)
            except ValueError:
                # The lookup rewrote the value before binding it (a
                # `contains`/`startswith` pattern, a transform of the value),
                # so the sentinel is not a parameter of its own and there is
                # no column reference to splice in. Binding the rewritten
                # sentinel text instead would compare against garbage.
                raise TypeError(
                    f"OuterRef({field_name!r}) can only be "
                    f"compared directly (exact, gt, gte, lt, lte, iexact, a "
                    f"column transform); its lookup rewrites the value it binds"
                ) from None
            sub_params.pop(param_idx)
            # Rewrite sub_sql: replace `$(param_idx+1)` with the SQL
            # fragment, and shift higher-indexed `$N` down by one. The marker
            # is matched whole — `$1` must not match the front of `$12`.
            sub_sql = re.sub(
                rf"\${param_idx + 1}(?!\d)",
                lambda _m, frag=sql_fragment: frag,
                sub_sql,
                count=1,
            )

            # Renumber later `$N` markers down by 1 — anything with
            # N > param_idx + 1 becomes N - 1.
            def _shift(m, cutoff=param_idx + 1):
                n = int(m.group(1))
                if n > cutoff:
                    return f"${n - 1}"
                return m.group(0)

            sub_sql = re.sub(r"\$(\d+)", _shift, sub_sql)

        # Build a template with `{}` placeholders that outer compile()
        # will renumber to the right `$N` offsets.
        # After sentinel substitution, sub_sql's remaining `$N` markers
        # are real parameters that need to become `{}`.
        def _to_brace(m, seen=[0]):  # noqa: B006 — intentional mutable default as counter
            seen[0] += 1
            return "{}"

        sub_template = re.sub(r"\$\d+", _to_brace, sub_sql)

        prefix = "NOT EXISTS" if effective_negate else "EXISTS"
        return WhereNode(
            template=f"{prefix} ({sub_template})",
            bind_values=list(sub_params),
        )

    # --- JOIN resolution ---

    def _collect_filter_keys(self) -> list[str]:
        """Collect all leaf column keys from filters/excludes, descending Q trees.

        Q leaves (and grouped exclude kwargs, which are stored as ``__q__``
        entries) contribute their keys too, so FK-spanning inside Q — e.g.
        ``filter(Q(author__name="x"))`` or ``exclude(author__name="x")`` —
        resolves the JOIN just like a plain ``filter(author__name="x")``.

        A column an F()/expression on the RIGHT of a condition names is
        collected too: ``filter(price__gt=F("author__min_price"))`` reads the
        author's column, so it needs the author joined in every statement kind
        exactly as a traversal on the left does. Only a queryset holding an
        inline right-hand side can have one, so no other pays to look.
        """
        keys: list[str] = []
        inline = self._has_inline_rhs

        def _add_rhs(value) -> None:
            if isinstance(value, Expression) and not isinstance(value, Subquery):
                keys.extend(value.column_paths())

        def _walk_q(q):
            for child in q.children:
                if isinstance(child, Q):
                    _walk_q(child)
                elif child[0] != EXISTS_KEY:
                    keys.append(child[0])
                    if inline:
                        _add_rhs(child[1])

        for key, value in list(self._filters) + list(self._excludes):
            if key == "__q__" and isinstance(value, Q):
                _walk_q(value)
            elif not key.startswith("__"):
                keys.append(key)
                if inline:
                    _add_rhs(value)
        return keys

    def _is_m2m_field(self, name: str) -> bool:
        """True if ``name`` is a ManyToManyField descriptor on the model."""
        return _is_m2m_descriptor(self._model, name)

    def _fk_paths_for_key(self, key: str, fk_paths: set[str]) -> None:
        """Add the FK-span path prefixes of a single column key to ``fk_paths``."""
        parts = key.split("__")
        # M2M-spanning filters (e.g. filter(tags__name="x")) need a junction
        # JOIN the single-hop FK machinery can't express. Fail loudly with a
        # clear message instead of emitting invalid SQL (`table.tags__name`).
        if self._is_m2m_field(parts[0]):
            raise NotImplementedError(
                f"Relation-spanning across the many-to-many field "
                f"'{parts[0]}' (in filter {key!r}) is not supported on this "
                f"branch. Query the related model directly, or use "
                f"`field__in=<QuerySet/Subquery>` against the target's PKs."
            )
        # A single-part key is a scalar column comparison — never a JOIN.
        if len(parts) == 1:
            return
        current_fields = self._model._meta.fields
        accumulated = ""
        for i, part in enumerate(parts):
            field_meta = current_fields.get(part)
            # FK shorthand: "author" maps to the "author_id" FK column.
            if (
                not field_meta or not field_meta.foreign_key
            ) and f"{part}_id" in current_fields:
                field_meta = current_fields.get(f"{part}_id")
            if field_meta and field_meta.foreign_key:
                # The last part is a terminal column, never a hop.
                if i == len(parts) - 1:
                    break
                related_model = _get_model_by_table(field_meta.foreign_key)
                if not related_model:
                    # No model to ask: the part after it is taken as a hop, as
                    # the JOIN resolver will be the one to name what it finds.
                    accumulated = f"{accumulated}__{part}" if accumulated else part
                    fk_paths.add(accumulated)
                    break
                related_fields = related_model._meta.fields
                # A FK part is a hop into the related model only when the
                # part after it names something ON that model: one of its
                # fields, the FK shorthand of one, or its pk alias. Anything
                # else — `in`, `isnull`, `gt`, a transform — is a lookup on
                # the FK column itself (`author_id__in=[...]`), which compiles
                # against this table's own column and needs no JOIN.
                following = parts[i + 1]
                if (
                    following not in related_fields
                    and f"{following}_id" not in related_fields
                    and following != "pk"
                ):
                    break
                accumulated = f"{accumulated}__{part}" if accumulated else part
                fk_paths.add(accumulated)
                current_fields = related_fields
            else:
                break

    def _projection_fk_keys(self) -> list[str]:
        """Column keys the SELECT names outside its WHERE: ORDER BY (with the
        ``-`` DESC prefix stripped) and the ``values()``/``values_list()``
        fields — ``values("author__name")`` reads the joined column exactly as
        ``order_by("author__name")`` sorts by it — and every column an
        annotation names: ``annotate(a=F("author__name"))`` reads it too."""
        keys = [f.removeprefix("-") for f in self._ordering] if self._ordering else []
        if self._values_fields:
            keys.extend(self._values_fields)
        annotations = self._annotations
        if annotations:
            for expr in annotations.values():
                if isinstance(expr, Expression):
                    keys.extend(expr.column_paths())
        return keys

    def _projection_fk_paths(self) -> list[str]:
        """The FK-span paths only the projection (ordering, values) needs."""
        fk_paths: set[str] = set()
        for key in self._projection_fk_keys():
            self._fk_paths_for_key(key, fk_paths)
        return list(fk_paths)

    def _get_fk_filter_paths(self, include_order_by: bool = False) -> list[str]:
        """Extract FK-spanning field paths from filters/excludes (+ order_by).

        For filter(author__name="Alice"), returns ["author"].
        For filter(author__publisher__name="O'Reilly"), returns
        ["author", "author__publisher"]. With ``include_order_by=True`` (used by
        SELECT), ``order_by("author__name")`` and ``values("author__name")`` add
        the same JOIN so the ORDER BY and the projection can qualify to the
        joined column. COUNT/UPDATE/DELETE/aggregate pass False — they project
        and order nothing and must not add spurious joins.

        Scalar FK comparisons like ``filter(author_id=1)`` do NOT generate a
        JOIN — only traversal INTO the related model does.
        """
        fk_paths: set[str] = set()
        keys = self._collect_filter_keys()
        if include_order_by:
            keys = keys + self._projection_fk_keys()
        for key in keys:
            self._fk_paths_for_key(key, fk_paths)
        return list(fk_paths)

    def _resolve_joins(
        self,
        extra_paths: list[str] | None = None,
        *,
        include_select_related: bool = True,
    ) -> tuple[list[str], dict[str, str]]:
        """Resolve select_related fields + FK filter paths into LEFT JOIN clauses.

        ``include_select_related=False`` joins only ``extra_paths``: a statement
        that projects no joined columns (the row-selecting subquery of an
        UPDATE or DELETE, the filtered base of an aggregate) needs the joins
        its WHERE names and nothing more.

        Returns:
            (list_of_join_sql_strings, {field_path: table_alias})
        """
        joins = []
        aliases = {}
        alias_counter = [0]

        all_paths = list(self._select_related) if include_select_related else []
        if extra_paths:
            for p in extra_paths:
                if p not in all_paths:
                    all_paths.append(p)

        for field_path in all_paths:
            parts = field_path.split("__")
            current_model = self._model
            current_alias = self._model._meta.table
            accumulated_path = ""

            for part in parts:
                accumulated_path = (
                    f"{accumulated_path}__{part}" if accumulated_path else part
                )

                if accumulated_path in aliases:
                    # Already joined
                    current_alias = aliases[accumulated_path]
                    # Resolve the model for this path (try both "author" and "author_id")
                    field_meta = current_model._meta.fields.get(
                        part
                    ) or current_model._meta.fields.get(f"{part}_id")
                    if field_meta and field_meta.foreign_key:
                        related_model = _get_model_by_table(field_meta.foreign_key)
                        if related_model:
                            current_model = related_model
                    continue

                # Find the FK field (try both "author" and "author_id")
                field_meta = current_model._meta.fields.get(part)
                fk_col_name = part
                if not field_meta or not field_meta.foreign_key:
                    field_meta = current_model._meta.fields.get(f"{part}_id")
                    fk_col_name = f"{part}_id"
                if not field_meta or not field_meta.foreign_key:
                    raise ValueError(
                        f"Cannot resolve join for '{field_path}': "
                        f"'{part}' is not a FK field on {current_model.__name__}"
                    )

                # Look up related model
                related_model = _get_model_by_table(field_meta.foreign_key)
                if related_model is None:
                    raise ValueError(
                        f"Cannot resolve select_related('{field_path}'): "
                        f"no model registered for table '{field_meta.foreign_key}'"
                    )

                # Generate alias
                alias_counter[0] += 1
                alias = f"t{alias_counter[0]}"
                aliases[accumulated_path] = alias

                # Find the PK of the related model
                related_pk = related_model._meta.pk_field

                # Generate LEFT JOIN (use actual FK column name, e.g., author_id not author)
                # The alias is framework-generated and always safe, but it is quoted
                # at its definition too, so every reference to it — here, in the
                # SELECT list, and in `_qualify_column` — is spelled one way. One
                # spelling is what lets a reader match a column in the emitted SQL
                # back to the clause that introduced it.
                join_sql = (
                    f"LEFT JOIN {qi(related_model._meta.table)} AS {qi(alias)} "
                    f"ON {qi(current_alias)}.{qi(fk_col_name)} "
                    f"= {qi(alias)}.{qi(related_pk)}"
                )
                joins.append(join_sql)

                current_model = related_model
                current_alias = alias

        return joins, aliases

    def _split_narrowing(self, paths: list[str]) -> ColumnNarrowing | None:
        """Split this query's ``only()``/``defer()`` names across joined tables.

        A name is addressed to a joined table by prefixing it with the
        select_related path it belongs to, using the same ``__`` separator the
        path itself uses: ``only("title", "author_id__name")``. The longest
        matching path wins, so a nested path (``author_id__publisher_id``) takes
        precedence over its own prefix. Anything else is a base-table column.

        A name that reads as related (it contains ``__``) but matches no joined
        path is a mistake the query can only silence, so it raises here, at
        build time, naming the paths that were available.
        """
        if self._only is not None:
            mode = "only"
            names: list[str] = self._only
        elif self._defer is not None:
            mode = "defer"
            names = self._defer
        else:
            return None

        base_columns = self._model._meta.column_names
        joined = sorted((p for p in paths if p), key=len, reverse=True)
        per_path: dict[str, set[str]] = {"": set()}

        for name in names:
            if name in base_columns:
                per_path[""].add(name)
                continue
            matched = False
            for path in joined:
                prefix = f"{path}__"
                if name.startswith(prefix):
                    per_path.setdefault(path, set()).add(name[len(prefix) :])
                    matched = True
                    break
            if matched:
                continue
            if "__" in name:
                available = ", ".join(joined) if joined else "none"
                raise ValueError(
                    f"{mode}({name!r}) addresses a related column, but "
                    f"{name.rsplit('__', 1)[0]!r} is not a select_related() path "
                    f"on this query (available: {available})."
                )
            per_path[""].add(name)

        return ColumnNarrowing(
            mode=mode,
            per_path={path: frozenset(cols) for path, cols in per_path.items()},
        )

    def _select_related_plan(self) -> tuple[JoinedNode, ...]:
        """The tables this select_related query spans, with their real columns.

        The base table is the first node, then one node per joined path in the
        order ``_resolve_joins`` assigns aliases — parents before children, so a
        nested relation is attached to an instance that already exists.

        Two columns per node are never narrowed away: the primary key (without
        it the hydrated instance has no identity, cannot be saved, deleted or
        refetched, and an all-NULL outer join cannot be told from a real row)
        and the FK column each traversed segment follows (the JOIN reads it and
        the related instance is attached over it). Everything else answers to
        ``only()``/``defer()``, and whatever is left out is recorded as a
        ``DeferredSpec`` on its own node, so an unloaded column on a JOINED
        instance raises like an unloaded column on the base one.

        Only the paths the caller actually passed to ``select_related()`` become
        nodes. A join that exists purely to support an FK-spanning filter or
        ordering contributes no columns to the SELECT — nothing ever hydrated
        them.
        """
        main_model = self._model
        order: list[str] = [""]
        models: dict[str, type] = {"": main_model}
        parts_by_path: dict[str, tuple[str, ...]] = {"": ()}
        required: dict[str, set[str]] = {"": {main_model._meta.pk_field}}

        for field_path in self._select_related:
            segments = field_path.split("__")
            current_model = main_model
            accumulated = ""
            for depth, part in enumerate(segments):
                parent = accumulated
                accumulated = f"{accumulated}__{part}" if accumulated else part
                field_meta = current_model._meta.fields.get(part)
                fk_col = part
                if field_meta is None or not field_meta.foreign_key:
                    field_meta = current_model._meta.fields.get(f"{part}_id")
                    fk_col = f"{part}_id"
                if field_meta is None or not field_meta.foreign_key:
                    raise ValueError(
                        f"Cannot resolve join for '{field_path}': "
                        f"'{part}' is not a FK field on {current_model.__name__}"
                    )
                related_model = _get_model_by_table(field_meta.foreign_key)
                if related_model is None:
                    raise ValueError(
                        f"Cannot resolve select_related('{field_path}'): "
                        f"no model registered for table '{field_meta.foreign_key}'"
                    )
                required[parent].add(fk_col)
                if accumulated not in models:
                    order.append(accumulated)
                    models[accumulated] = related_model
                    parts_by_path[accumulated] = tuple(segments[: depth + 1])
                    required[accumulated] = {related_model._meta.pk_field}
                current_model = related_model

        narrowing = self._split_narrowing(order)
        aliases = self._join_related_aliases
        nodes: list[JoinedNode] = []

        for path in order:
            model = models[path]
            col_names = model._meta.column_names
            keep = required[path]
            named = None if narrowing is None else narrowing.per_path.get(path)
            if named is None:
                columns = tuple(col_names)
            elif narrowing.mode == "only":
                columns = tuple(c for c in col_names if c in named or c in keep)
            else:
                columns = tuple(c for c in col_names if c not in named or c in keep)
            selected = frozenset(columns)
            skipped = frozenset(c for c in col_names if c not in selected)
            row_keys = (
                columns if not path else tuple(f"{path}__{col}" for col in columns)
            )
            nodes.append(
                JoinedNode(
                    field_path=path,
                    model=model,
                    columns=columns,
                    row_keys=row_keys,
                    deferred=_build_deferred_spec(model, skipped),
                    alias=aliases.get(path),
                    parts=parts_by_path[path],
                )
            )

        return tuple(nodes)

    def _build_joined_columns(
        self, main_table: str, join_aliases: dict[str, str]
    ) -> str:
        """Build the SELECT column list for a select_related query.

        Reads the same plan hydration reads, so the emitted columns are exactly
        the ones ``_populate_select_related`` will look for — including whatever
        ``only()``/``defer()`` narrowed away on the base table or on any joined
        one.
        """
        parts: list[str] = []
        for node in self._select_related_plan():
            if not node.field_path:
                parts.extend(f"{qi(main_table)}.{qi(col)}" for col in node.columns)
                continue
            alias = join_aliases[node.field_path]
            parts.extend(
                f"{qi(alias)}.{qi(col)} AS {key}"
                for col, key in zip(node.columns, node.row_keys)
            )
        return ", ".join(parts)

    def _populate_select_related(self, rows) -> list[object]:
        """Convert rows with joined data back into nested model instances.

        Two attach modes:

        1. **Plain select_related** (default): the FK column value on
           the parent instance is REPLACED with the related model
           instance. `book.author_id` → Author instance.
        2. **join_related alias**: the related instance is attached
           on a SIBLING attribute name (from `_join_related_aliases`)
           and the FK column value on the parent is left untouched.
           `ticket.state_id` stays int, `ticket.state` becomes
           TicketStateConfig.

        Annotations are attached to the BASE instance, exactly as
        ``_populate_results`` attaches them for an unjoined query. The SELECT
        has always emitted the annotation columns after the joined ones — only
        hydration ignored them, so ``.select_related(...).annotate(...)``
        silently produced instances with no annotation attribute at all.
        """
        result = []

        # One plan per query (not per row × per related model) — the same plan
        # that built the SELECT, so every row key here is a column the query
        # actually emitted. Each entry carries the node's hydration
        # constructor (``from_record`` for a full node, ``from_partial_record``
        # for a narrowed one) beside its DeferredSpec, which the row loop passes
        # through — no callable is built to carry it — and the loop does no
        # per-row f-string formatting.
        plan = self._select_related_plan()
        base_node = plan[0]
        main_cols = base_node.columns
        main_count = len(main_cols)
        main_deferred = base_node.deferred
        main_from_record = (
            self._model.from_record
            if main_deferred is None
            else self._model.from_partial_record
        )

        related_plan = [
            (
                node.model.from_record
                if node.deferred is None
                else node.model.from_partial_record,
                node.deferred,
                node.columns,
                node.row_keys,
                node.alias,
                node.parts,
            )
            for node in plan[1:]
        ]

        # Annotation columns follow every joined column in the emitted SELECT,
        # so a positional row finds them past the sum of the plan's column
        # counts; a dict row finds them under their alias.
        annotation_aliases = tuple(self._annotations)
        annotation_offset = sum(len(node.columns) for node in plan)

        for row in rows:
            row_is_dict = isinstance(row, dict)
            # Build main instance from first N columns — slice once, feed the
            # slice through from_record's fast path (object.__new__ + dict
            # update, no per-field validation) instead of a full __init__.
            if row_is_dict:
                main_data = {col: row.get(col) for col in main_cols}
            else:
                main_data = dict(zip(main_cols, row[:main_count]))
            instance = (
                main_from_record(main_data)
                if main_deferred is None
                else main_from_record(main_data, main_deferred)
            )

            # Attach related instances
            for (
                related_from_record,
                related_deferred,
                related_cols,
                row_keys,
                alias,
                parts,
            ) in related_plan:
                related_data = {}
                all_null = True

                if row_is_dict:
                    for col, key in zip(related_cols, row_keys):
                        val = row.get(key)
                        related_data[col] = val
                        if val is not None:
                            all_null = False
                else:
                    for col, key in zip(related_cols, row_keys):
                        val = _row_val_by_key(row, key)
                        related_data[col] = val
                        if val is not None:
                            all_null = False

                # Build nested instance (or None if all NULLs = no related row).
                # from_record hydrates via the same fast path as the main row.
                if all_null:
                    related_instance = None
                elif related_deferred is None:
                    related_instance = related_from_record(related_data)
                else:
                    related_instance = related_from_record(
                        related_data, related_deferred
                    )

                # Decide the attach attribute: plain select_related
                # overwrites the FK column; join_related attaches on
                # the alias sibling attribute leaving the FK int intact.
                if alias is not None:
                    # join_related path — attach on sibling attribute,
                    # do NOT touch the FK column on the instance.
                    # dynamic-attr: attaching the joined instance onto a user-model attribute named by the runtime join alias
                    setattr(instance, alias, related_instance)
                    continue

                # Plain select_related — set on the right parent
                # (handles nested paths like "author__publisher").
                target = instance
                for part in parts[:-1]:
                    # dynamic-attr: walking a user-supplied select_related path (e.g. "author__publisher") across user model instances' relation attributes
                    target = getattr(target, part, None)
                    if target is None:
                        break
                if target is not None:
                    # dynamic-attr: attaching the related instance onto the user model attribute named by the final select_related path segment
                    setattr(target, parts[-1], related_instance)

            if row_is_dict:
                for alias in annotation_aliases:
                    # dynamic-attr: attaching an annotation value onto a user model instance under the runtime annotation alias
                    setattr(instance, alias, row.get(alias))
            elif annotation_aliases:
                row_len = len(row)
                for i, alias in enumerate(annotation_aliases):
                    pos = annotation_offset + i
                    # dynamic-attr: attaching an annotation value onto a user model instance under the runtime annotation alias
                    setattr(instance, alias, row[pos] if pos < row_len else None)

            result.append(instance)

        return result

    def _deferred_spec(self) -> DeferredSpec | None:
        """Columns this query's only()/defer() narrowing leaves unloaded.

        Returns None for an un-narrowed query (the overwhelmingly common case)
        so hydration keeps the full-record fast path. Mirrors the column
        selection ``_build_select`` performs, including only()'s guarantee that
        the primary key is always fetched.
        """
        if self._only is None and self._defer is None:
            return None
        meta = self._model._meta
        if self._only is not None:
            loaded = set(self._only)
            loaded.add(meta.pk_field)
            names = frozenset(c for c in meta.column_names if c not in loaded)
        else:
            skipped = set(self._defer)
            names = frozenset(c for c in meta.column_names if c in skipped)
        return _build_deferred_spec(self._model, names)

    def _populate_results(self, rows) -> list[object]:
        """Convert rows to model instances, attaching annotation values."""
        spec = self._deferred_spec()
        if not self._annotations:
            if spec is None:
                # Hoist the bound classmethod out of the comprehension so the
                # attribute lookup happens once, not once per row.
                from_record = self._model.from_record
                return [from_record(row) for row in rows]
            from_partial = self._model.from_partial_record
            return [from_partial(row, spec) for row in rows]

        result = []
        col_names = self._model._meta.column_names
        if spec is not None:
            # The SELECT emitted only the loaded columns, so the model slice of
            # a positional row is narrower and a dict row has no key for the
            # skipped ones — read both against the narrowed list.
            col_names = [c for c in col_names if c not in spec.names]
        col_count = len(col_names)
        from_record = (
            self._model.from_record if spec is None else self._model.from_partial_record
        )
        annotation_aliases = list(self._annotations.keys())

        for row in rows:
            # Build instance from model columns — slice the model's columns
            # out of the (columns + annotations) row and hydrate via the
            # from_record fast path, then attach annotations as attributes.
            if isinstance(row, dict):
                model_data = {c: row.get(c) for c in col_names}
                instance = (
                    from_record(model_data)
                    if spec is None
                    else from_record(model_data, spec)
                )
                for alias in annotation_aliases:
                    # dynamic-attr: attaching an annotation value onto a user model instance under the runtime annotation alias
                    setattr(instance, alias, row.get(alias))
            else:
                model_data = dict(zip(col_names, row[:col_count]))
                instance = (
                    from_record(model_data)
                    if spec is None
                    else from_record(model_data, spec)
                )
                row_len = len(row)
                for i, alias in enumerate(annotation_aliases):
                    pos = col_count + i
                    val = row[pos] if pos < row_len else None
                    # dynamic-attr: attaching an annotation value onto a user model instance under the runtime annotation alias
                    setattr(instance, alias, val)

            result.append(instance)

        return result

    # --- Prefetch execution ---

    async def _execute_prefetch(self, instances: list):
        """Execute prefetch_related queries and attach results to instances."""
        db = self._get_db()

        for field_path in self._prefetch_related:
            parts = field_path.split("__")
            # For now, handle single-level prefetch
            field_name = parts[0]

            # Check if it's a M2M descriptor
            # dynamic-attr: probing the user model class for a relation attribute named by the runtime prefetch path segment, to detect an M2M descriptor
            m2m_desc = getattr(self._model, field_name, None)
            if m2m_desc is not None and hasattr(m2m_desc, "_is_m2m"):
                await self._prefetch_m2m(instances, field_name, m2m_desc, db)
                continue

            # Reverse FK prefetch: the foreign key pointing at us under this
            # name — the same authority a filter across the relation asks, so
            # a model with two FKs to us (sender_id/recipient_id) resolves by
            # related_name, and an ambiguous name is refused.
            rel = reverse_relation(self._model, field_name)
            if rel is None:
                raise ValueError(
                    f"Cannot resolve prefetch_related('{field_path}'): "
                    f"no reverse FK or M2M found for '{field_name}' on {self._model.__name__}"
                )
            related_model = rel.model
            fk_field_name = rel.fk_column

            # Collect parent values of the column the foreign key holds (the
            # primary key unless the key names another column).
            pk_field = rel.target_column
            # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
            parent_pks = [getattr(inst, pk_field) for inst in instances]
            if not parent_pks:
                continue

            # Query related objects in batch — use IN with individual params
            related_table = qi(related_model._meta.table)
            related_cols = ", ".join(qi(c) for c in related_model._meta.column_names)
            placeholders = ", ".join(f"${i + 1}" for i in range(len(parent_pks)))
            sql = (
                f"SELECT {related_cols} FROM {related_table} "
                f"WHERE {qi(fk_field_name)} IN ({placeholders})"
            )
            rows = await db.query(sql, *parent_pks)

            # Group by FK value. The hydration constructor is reached ONCE, not
            # once per row: a classmethod reached through a class builds a bound
            # method around the function inside its wrapper, so reaching it per
            # row allocates per row and takes a reference on an object every
            # thread shares. The main result loop has always hoisted it; this
            # loop is the same shape over the same kind of rows.
            related_by_fk: dict[Any, list] = {}
            fk_idx = related_model._meta.column_names.index(fk_field_name)
            related_from_record = related_model.from_record
            for row in rows:
                related_inst = related_from_record(row)
                fk_val = _row_val(row, fk_idx)
                related_by_fk.setdefault(fk_val, []).append(related_inst)

            # Attach to parent instances
            for inst in instances:
                # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
                pk_val = getattr(inst, pk_field)
                related_list = related_by_fk.get(pk_val, [])
                # dynamic-attr: attaching the prefetched list onto the user model instance under the runtime reverse-relation name
                setattr(inst, field_name, related_list)

    async def _prefetch_m2m(self, instances, field_name, descriptor, db):
        """Prefetch M2M related objects."""
        # Class-level descriptor access (getattr on the model class) returns the
        # descriptor WITHOUT resolving its target model, so `_target_model` may
        # still be None when the target was registered after the source. Resolve
        # it here (mirrors M2MManager.all()) to avoid a NoneType._meta crash.
        descriptor._ensure_target()
        pk_field = self._model._meta.pk_field
        # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
        parent_pks = [getattr(inst, pk_field) for inst in instances]
        if not parent_pks:
            return

        junction_table = descriptor._junction_table
        source_col = descriptor._source_col
        target_col = descriptor._target_col
        target_model = descriptor._target_model

        # Query junction + target in a single JOIN
        target_table = qi(target_model._meta.table)
        target_pk = qi(target_model._meta.pk_field)
        junction_sql = qi(junction_table)
        source_col_sql = qi(source_col)
        target_col_sql = qi(target_col)
        target_cols = ", ".join(
            f"{target_table}.{qi(c)}" for c in target_model._meta.column_names
        )

        placeholders = ", ".join(f"${i + 1}" for i in range(len(parent_pks)))
        # Alias the junction source column: on a name collision with a target
        # column (self-referential M2M / overlapping names) the projected row
        # would otherwise carry two identically-named keys and a dict row would
        # keep only one — corrupting both the grouping key and the target
        # hydration. The unique alias keeps the source PK addressable.
        sql = (
            f"SELECT {junction_sql}.{source_col_sql} AS __hyper_m2m_src, {target_cols} "
            f"FROM {junction_sql} "
            f"JOIN {target_table} "
            f"ON {junction_sql}.{target_col_sql} = {target_table}.{target_pk} "
            f"WHERE {junction_sql}.{source_col_sql} = ANY(ARRAY[{placeholders}])"
        )
        rows = await db.query(sql, *parent_pks)

        # Group by source FK
        related_by_source: dict[Any, list] = {}
        target_cols = target_model._meta.column_names  # hoisted (#3)
        target_from_record = target_model.from_record
        for row in rows:
            # Slice the target model's columns out of the junction+target row
            # (index 0 / the "__hyper_m2m_src" alias is the junction source_col)
            # and hydrate via from_record.
            if isinstance(row, dict):
                source_pk = row.get("__hyper_m2m_src")
                target_data = {col: row.get(col) for col in target_cols}
            else:
                source_pk = _row_val(row, 0)
                row_len = len(row)
                target_data = {
                    col: (row[1 + i] if 1 + i < row_len else None)
                    for i, col in enumerate(target_cols)
                }
            target_inst = target_from_record(target_data)
            related_by_source.setdefault(source_pk, []).append(target_inst)

        # Attach to instances
        for inst in instances:
            # dynamic-attr: reading each user model instance's PK column, whose name (pk_field) is only known at runtime
            pk_val = getattr(inst, pk_field)
            # dynamic-attr: writing the framework-injected M2M prefetch cache attribute whose name is built from the runtime field name
            setattr(inst, f"_{field_name}_cache", related_by_source.get(pk_val, []))

    # --- Column qualification ---

    def _qualify_column(
        self, col: str, main_table: str | None, join_aliases: dict[str, str]
    ) -> str:
        """Qualify a column name with the correct table alias.

        Delegates to the lookups module for consistent FK-span resolution.
        """
        return _lookup_qualify_column(
            col,
            main_table,
            join_aliases,
            set(self._annotations.keys()),
        )

    def _auto_group_by_columns(
        self, main_table: str | None, join_aliases: dict[str, str]
    ) -> list[str]:
        """Auto-generate GROUP BY columns: all non-aggregate SELECT columns."""
        group_cols = []

        if self._values_fields:
            # GROUP BY the values() fields — but not an aggregate annotation
            # values() names: it is the value per group, never a key of one
            # (PostgreSQL refuses an aggregate in GROUP BY).
            aggregates = self._aggregate_annotation_aliases()
            for f in self._values_fields:
                if f in aggregates:
                    continue
                group_cols.append(
                    self._qualify_column(f, main_table, join_aliases)
                    if main_table
                    else f
                )
        else:
            # GROUP BY all model columns
            prefix = f"{qi(main_table)}." if main_table else ""
            for col in self._model._meta.column_names:
                group_cols.append(f"{prefix}{qi(col)}")

        return group_cols

    def _get_db(self, for_write: bool = False):
        """Resolve the database connection for this query.

        Priority:
        1. Explicit .using() — string alias or Database instance
        2. Model Meta.database — per-model binding
        3. ConnectionManager router — read/write routing (primary for writes)
        4. Global default database

        Args:
            for_write: If True, route to primary (not replica) for write operations.
        """
        # Explicit .using()
        if self._using is not None:
            if isinstance(self._using, str):
                return get_connections()[self._using]
            # Database instance or any object with query/execute interface
            return self._using

        # Per-model binding or router. Resolve the LIVE connection-manager
        # singleton at call time — importing `_connections` by value at module
        # load captured None (the pre-configuration state) and never observed
        # a later set_connections()/configure(), silently disabling read/write
        # routing. get_connections() returns the live singleton.
        #
        # A locking read (select_for_update) is routed as a write: the lock
        # belongs to the connection that will write the row, and a replica
        # takes no lock at all — PostgreSQL refuses FOR UPDATE on a hot
        # standby, and on an async replica it would lock a copy nobody writes.
        try:
            conns = get_connections()
            if conns is not None and conns._databases:
                if for_write or self._for_update:
                    return conns.resolve_for_write(self._model)
                return conns.resolve_for_read(self._model)
        except ImportError, KeyError:
            pass

        return get_db()


# ---------------------------------------------------------------------------
# Row access helpers (handle both dict and tuple rows from pg.zig/asyncpg)
# ---------------------------------------------------------------------------


def _row_val(row, idx: int) -> Any:
    """Get value from row by positional index."""
    if isinstance(row, dict):
        # idx 0 is the overwhelming common case (scalar/PK read-backs). Grab the
        # first value directly instead of materializing list(row.keys()) just to
        # index it — dicts preserve insertion order, so values()[0] is column 0.
        # Empty dict → None, matching the original `idx < len(keys)` guard.
        if idx == 0:
            return next(iter(row.values()), None)
        keys = list(row.keys())
        return row[keys[idx]] if idx < len(keys) else None
    return row[idx] if idx < len(row) else None


def _row_val_by_key(row, key: str) -> Any:
    """Get value from row by column name/key."""
    if isinstance(row, dict):
        return row.get(key)
    # For tuple rows, we can't look up by name — this shouldn't happen
    # in well-formed queries since we use AS aliases
    return None


def _row_to_dict(row, fields: list[str]) -> dict[str, object]:
    """Convert a row to a dict using given field names."""
    if isinstance(row, dict):
        return {f: row.get(f) for f in fields}
    return dict(zip(fields, row))


def _row_to_tuple(row, fields: list[str]) -> tuple:
    """Convert a row to a tuple with values in ``fields`` order (values_list)."""
    if isinstance(row, dict):
        return tuple(row.get(f) for f in fields)
    return tuple(row[: len(fields)])


def pin_manager_queryset(manager: QuerySet) -> None:
    """Pin ``Model.objects`` — the queryset every chain in the program starts at.

    A manager is built once, by the metaclass, out of the class statement, and
    never replaced; it is reached by name on every ``Model.objects.filter(...)``
    a handler writes, and the first thing that chain does is read nine
    containers off it — the empty filter, exclude, select-related, prefetch,
    annotation, raw-WHERE and CTE collections ``_clone`` carries forward. Each
    of those reads is a reference count on an object all twenty-four server
    threads share, so the manager read measured four per cent of the machine's
    control at twenty-four threads: extra threads took work away.

    Pinning the manager, its class and those nine containers removes the
    counting. The containers are safe to pin because nothing ever mutates one
    in place: ``filter()`` copies the list it extends, ``where_raw`` and
    ``with_cte`` build a new list and assign it, and ``only()``/``defer()``
    replace rather than append. A manager that could be appended to would be a
    cross-query bug long before it was a pinning question.

    The class is pinned too, because a model with an STI discriminator or a
    queryset mixin gets a queryset class of its OWN, built by the metaclass
    beside the manager; ``_clone`` reads it through ``type(self)`` once per
    step of every chain. The set is bounded by the number of model classes in
    the program, which is the same bound the model registry already has.
    """
    immortal(manager)
    pin_class(type(manager))
    immortal(manager._filters)
    immortal(manager._excludes)
    immortal(manager._ordering)
    immortal(manager._select_related)
    immortal(manager._prefetch_related)
    immortal(manager._join_related_aliases)
    immortal(manager._annotations)
    immortal(manager._raw_wheres)
    immortal(manager._ctes)


async def transition(
    qs: QuerySet,
    *,
    expect: dict[str, BindValue],
    set: dict[str, BindValue],  # noqa: A002 — the verb's own vocabulary: expect a state, set a state
):
    """Move one row of ``qs`` from ``expect`` to ``set``; ``None`` = lost the race.

    The function form of :meth:`QuerySet.transition`, for call sites that read
    as a verb: ``await transition(Invite.objects.filter(id=i),
    expect={"accepted_at": None}, set={"accepted_at": now})``.
    """
    return await qs.transition(expect=expect, set=set)


# The classes a query builds per call. `QuerySet` is cloned by every `filter()`
# and `exclude()` in the chain; `CompiledQuery` comes out of `to_sql()`; the
# deferred-column records are built per row that a `only()`/`defer()` query
# hydrates, and `JoinedNode`/`SpannedPK` per joined or composite-key row. All of
# them are also type-tested — a deferred column's whole purpose is to answer an
# isinstance check on a value that is usually NOT one, which walks the other
# value's class MRO to say so.
for _query_class in (
    QuerySet,
    CompiledQuery,
    DeferredColumn,
    DeferredSpec,
    ColumnNarrowing,
    JoinedNode,
    SpannedPK,
):
    pin_class(_query_class)

del _query_class
