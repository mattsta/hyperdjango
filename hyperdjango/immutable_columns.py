"""Columns fixed once a row exists: ``Meta.immutable_columns`` / ``Meta.mutable_columns``.

``Meta.append_only`` makes a whole row permanent: no UPDATE, no DELETE. Many
tables need less and more at once — a row whose TERMS are fixed when it is
written while a little of its STATE still moves. A contract's take rate and
report deadline never change after signing, but the contract is closed one
day; a usage record's facts, source and time are what it was rated on, and
only its finality moves. With nothing below the application holding the terms,
one ``.update()`` or one hand-written SQL session re-prices history the next
time anything re-reads it.

A model says which columns are fixed, in whichever form is shorter::

    class Contract(TimestampMixin, Model):
        class Meta:
            table = "contracts"
            immutable_columns = ("take_bps", "report_deadline")

    class UsageRecord(TimestampMixin, Model):
        class Meta:
            table = "usage_records"
            mutable_columns = ("finality",)     # every other column is fixed

``immutable_columns`` names the fixed columns; ``mutable_columns`` names the
only columns that may change, and fixes every other column of the table —
including one added later, so the declaration cannot fall behind the model.
The columns the ORM itself moves on every write (``TimestampMixin``'s
``updated_at``, a ``Meta.change_token``) stay writable under
``mutable_columns`` and may not be named by ``immutable_columns``.

An interval ledger freezes its terms with ``LedgerConfig.frozen = True``: the
row's payload is fixed, ``valid_until`` may only be brought EARLIER and never
before the moment of the write (an interval can be cut short, not rewritten
retroactively; the moment is :func:`write_moment_sql` — an end is past only
when it is past on both the database's clock and the instant the write
carries, so a host whose clock is behind the database's still closes "now"),
and once ``ended_at`` is set the row is sealed — a closed
interval is history, and nothing about it changes again. ``ended_by`` and
``reason`` are written with the close. See :mod:`hyperdjango.intervals`.

Held in two places, with one error class:

* **The database.** ``hyper setup`` installs a ``BEFORE UPDATE`` row trigger
  that compares each fixed column's old and new value and refuses a change
  with SQLSTATE ``23H03``
  (:class:`~hyperdjango.db.pgzig_connection.ImmutableColumnError`), naming the
  table and the column. Any writer — the ORM, ``loaddata``, a raw SQL session
  — is refused the same way. Writing a fixed column's CURRENT value is not a
  change and passes, so a whole-row save of an unchanged row still works.
  DELETE is not affected (that is ``Meta.append_only``'s job) — except on a
  frozen interval ledger, whose rows are history: the trigger is then
  ``BEFORE UPDATE OR DELETE`` and refuses every DELETE the same way (a
  closed interval, or an open one somebody relied on, removed by one
  statement would erase the terms a charge was made under).
* **The ORM**, before the statement is sent: ``QuerySet.update()`` (and
  ``transition()``), ``bulk_update()`` and ``bulk_create(update_conflicts=)``
  refuse naming a fixed column; ``save()`` of a stored row refuses a fixed
  column whose value differs from the one the row was read with (whether it
  is in the save's change set or named by ``update_fields``; with no record
  of the read, a column ``update_fields`` names). A container column whose
  attribute is still the very object it was loaded as may have been changed
  in place, which only the database can see, so it is sent and the trigger
  decides.

The trigger is named by its content (see :mod:`hyperdjango.table_triggers`),
so the migration diff and the schema repair add, replace and drop it exactly
as they do every other declared row trigger.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace

from hyperdjango.db.pgzig_connection import (
    IMMUTABLE_COLUMN_SQLSTATE,
    ImmutableColumnError,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.table_triggers import TableTrigger
from hyperdjango.where import BindValue

__all__ = [
    "ColumnFreeze",
    "ImmutableColumnError",
    "declared_column_freeze",
    "immutable_columns_trigger",
    "refuse_frozen_delete",
    "refuse_frozen_save",
    "refuse_frozen_write",
    "resolve_column_freeze",
    "write_moment_sql",
]

# A write that would change a fixed column conflicts with the row as it
# stands: the request was well formed, the row's terms were fixed when it was
# written. The message names the model's columns, so it stays server-side.
register_exception_status(ImmutableColumnError, 409)


@dataclass(frozen=True, slots=True)
class ColumnFreeze:
    """Which columns of a table are fixed once a row is inserted.

    Exactly one form: ``immutable`` names the fixed columns (``mutable`` is
    None), or ``mutable`` names the only columns that may change and every
    other column is fixed. ``managed`` are the columns the ORM moves on every
    write, always writable. ``shorten_only`` columns may only move earlier,
    never before the moment of the write (:func:`write_moment_sql`); once
    ``seal`` is not NULL on a stored row, none of its columns but the managed
    ones may change. ``undeletable`` refuses DELETE of any row (a frozen
    interval ledger). ``source`` is the declaration, for a refusal's message.

    ``write_instant`` names where a write carries its own instant, the first
    one it sets counting (a close's seal, then the row's change stamp, which
    every ORM write moves); ``written`` the column fixed with the instant the
    row was inserted. Both are read by the ``shorten_only`` rule only.
    """

    source: str
    immutable: frozenset[str] = frozenset()
    mutable: frozenset[str] | None = None
    shorten_only: tuple[str, ...] = ()
    seal: str | None = None
    undeletable: bool = False
    managed: frozenset[str] = frozenset()
    write_instant: tuple[str, ...] = ()
    written: str | None = None

    def freezes(self, column: str) -> bool:
        """Whether ``column`` is fixed once its row exists."""
        if self.mutable is None:
            return column in self.immutable
        return column not in self.mutable and column not in self.managed

    def named(self) -> frozenset[str]:
        """Every column the declaration names, for validation."""
        seal = frozenset() if self.seal is None else frozenset({self.seal})
        written = frozenset() if self.written is None else frozenset({self.written})
        return (
            self.immutable
            | (self.mutable or frozenset())
            | frozenset(self.shorten_only)
            | seal
            | frozenset(self.write_instant)
            | written
        )


def _column_set(value: Collection[str], option: str, where: str) -> frozenset[str]:
    if isinstance(value, str) or not isinstance(value, (tuple, list, set, frozenset)):
        raise TypeError(
            f"{where}: Meta.{option} is a tuple of column names, got "
            f"{type(value).__name__}: {value!r}"
        )
    for name in value:
        if not isinstance(name, str):
            raise TypeError(f"{where}: Meta.{option} names a non-string {name!r}")
        validate_identifier(name, kind="column", source=f"{where} Meta.{option}")
    return frozenset(value)


def declared_column_freeze(meta: type | None, where: str) -> ColumnFreeze | None:
    """The column freeze a model's ``Meta`` declares, before it is resolved.

    Refuses both forms at once and an empty ``immutable_columns`` (it would
    fix nothing, which is not what anyone writing it meant).
    """
    # dynamic-attr: optional ``immutable_columns`` on the user-defined Meta class
    immutable = getattr(meta, "immutable_columns", None)
    # dynamic-attr: optional ``mutable_columns`` on the user-defined Meta class
    mutable = getattr(meta, "mutable_columns", None)
    if immutable is not None and mutable is not None:
        raise TypeError(
            f"{where} declares both Meta.immutable_columns and "
            f"Meta.mutable_columns; declare the fixed columns or the changing "
            f"ones, not both"
        )
    if immutable is not None:
        columns = _column_set(immutable, "immutable_columns", where)
        if not columns:
            raise TypeError(f"{where}: Meta.immutable_columns names no column")
        return ColumnFreeze(source="Meta.immutable_columns", immutable=columns)
    if mutable is not None:
        return ColumnFreeze(
            source="Meta.mutable_columns",
            mutable=_column_set(mutable, "mutable_columns", where),
        )
    return None


def resolve_column_freeze(
    declared: ColumnFreeze | None,
    derived: ColumnFreeze | None,
    *,
    columns: Collection[str],
    managed: frozenset[str],
    append_only: bool,
    where: str,
) -> ColumnFreeze | None:
    """The table's column freeze: the Meta's declaration merged with what a
    mixin derives (a frozen interval ledger), checked against its columns.

    A mixin's freeze is always the ``mutable`` form; a ``Meta.mutable_columns``
    adds to its changing columns, a ``Meta.immutable_columns`` beside it is
    refused (the ledger already fixes every payload column). An append-only
    table is refused: it already refuses every UPDATE.
    """
    if declared is None and derived is None:
        return None
    if append_only:
        raise TypeError(
            f"{where} is Meta.append_only, which refuses every UPDATE; a column "
            f"freeze beside it fixes nothing more"
        )
    if derived is not None:
        if declared is not None and declared.mutable is None:
            raise TypeError(
                f"{where} declares Meta.immutable_columns beside "
                f"{derived.source}, which already fixes every column but "
                f"{sorted(derived.mutable or ())}; name extra changing columns "
                f"with Meta.mutable_columns instead"
            )
        mutable = derived.mutable or frozenset()
        if declared is not None and declared.mutable is not None:
            mutable = mutable | declared.mutable
        freeze = ColumnFreeze(
            source=derived.source,
            mutable=mutable,
            shorten_only=derived.shorten_only,
            seal=derived.seal,
            undeletable=derived.undeletable,
            managed=managed,
            write_instant=derived.write_instant,
            written=derived.written,
        )
    else:
        # derived is None, so (by the first test) declared is not.
        freeze = replace(declared, managed=managed)
    if freeze.shorten_only and not freeze.write_instant:
        raise TypeError(
            f"{where} {freeze.source} lets {list(freeze.shorten_only)} be cut "
            f"short but names no column a write carries its instant in"
        )
    unknown = sorted(freeze.named() - frozenset(columns))
    if unknown:
        raise TypeError(
            f"{where} {freeze.source} names columns the table does not have: {unknown}"
        )
    moved = sorted(freeze.immutable & managed)
    if moved:
        raise TypeError(
            f"{where} Meta.immutable_columns names {moved}, which every write "
            f"moves (the ORM stamps them); they cannot be fixed"
        )
    return freeze


def _raise(table: str, message: str, column: str) -> str:
    return (
        f"        RAISE EXCEPTION '{message}', TG_TABLE_NAME\n"
        f"            USING ERRCODE = '{IMMUTABLE_COLUMN_SQLSTATE}', "
        f"COLUMN = '{column}', TABLE = '{table}';\n"
    )


def write_moment_sql(freeze: ColumnFreeze) -> str:
    """The moment of an UPDATE, as the trigger reads it: what a
    ``shorten_only`` column may not be brought before.

    ``LEAST(now(), GREATEST(OLD.<written>, COALESCE(NEW.<write_instant>...)))``
    — an end is in the past only when it is past on both clocks the platform
    keeps. The instant the write carries (a close's seal, else the change
    stamp every ORM write moves — the writer's platform clock, never before
    the row was inserted) is the one judge for a ledger written on the
    platform's clock: a host whose clock is behind the database's by more
    than its transaction closes "now" at an instant ``now()`` alone would
    call past. ``now()`` is the judge for a ledger whose subsystem runs on
    the database's clock (credit, probes, the book's halts: their ends are
    the lock's ``clock_timestamp()``), whose close may record a platform
    instant ahead of it. The trigger cannot tell the two apart, and neither
    is a rewrite of history; an end past on both is. With no instant
    carried, the moment is ``now()``."""
    carried = ", ".join(f"NEW.{qi(c)}" for c in freeze.write_instant)
    instant = f"COALESCE({carried})"
    if freeze.written is not None:
        instant = f"GREATEST(OLD.{qi(freeze.written)}, {instant})"
    return f"LEAST(now(), {instant})"


def immutable_columns_trigger(
    table: str, freeze: ColumnFreeze, columns: Iterable[str]
) -> TableTrigger:
    """The ``BEFORE UPDATE`` trigger that refuses a change to a fixed column.

    ``columns`` is every column of the table, in declaration order; the body
    names each fixed one, so a column added to a ``mutable_columns`` table is
    a changed trigger (a new name) and the migration diff installs it.
    """
    validate_identifier(table, kind="table", source="immutable_columns_trigger")
    ordered = list(dict.fromkeys(columns))
    for column in ordered:
        validate_identifier(column, kind="column", source=f"{table} column freeze")
    lines = ["BEGIN\n"]
    if freeze.undeletable:
        lines.append("    IF TG_OP = 'DELETE' THEN\n")
        lines.append(
            _raise(
                table,
                f"undeletable row of %: {freeze.source} keeps every row as history",
                freeze.seal or "",
            )
        )
        lines.append("    END IF;\n")
    if freeze.seal is not None:
        sealed = [c for c in ordered if c not in freeze.managed]
        changed = "\n        OR ".join(
            f"OLD.{qi(c)} IS DISTINCT FROM NEW.{qi(c)}" for c in sealed
        )
        lines.append(
            f"    IF OLD.{qi(freeze.seal)} IS NOT NULL AND (\n        {changed}\n    ) THEN\n"
        )
        lines.append(
            _raise(
                table,
                f"sealed row of %: {freeze.seal} is set, so the row no longer changes",
                freeze.seal,
            )
        )
        lines.append("    END IF;\n")
    for column in ordered:
        if not freeze.freezes(column):
            continue
        lines.append(
            f"    IF OLD.{qi(column)} IS DISTINCT FROM NEW.{qi(column)} THEN\n"
        )
        lines.append(
            _raise(
                table,
                f"immutable column %.{column}: fixed when the row was inserted",
                column,
            )
        )
        lines.append("    END IF;\n")
    for column in freeze.shorten_only:
        old, new = f"OLD.{qi(column)}", f"NEW.{qi(column)}"
        lines.append(
            f"    IF {old} IS DISTINCT FROM {new} AND NOT (\n"
            f"        {new} IS NOT NULL AND ({old} IS NULL OR {new} < {old})\n"
            f"        AND {new} >= {write_moment_sql(freeze)}\n"
            "    ) THEN\n"
        )
        lines.append(
            _raise(
                table,
                f"immutable column %.{column}: it may only be brought earlier, "
                f"and not before the moment of the write",
                column,
            )
        )
        lines.append("    END IF;\n")
    lines.append("    RETURN NEW;\nEND;\n")
    return TableTrigger(
        table=table,
        family="hyper_immutable_columns",
        timing="BEFORE UPDATE OR DELETE" if freeze.undeletable else "BEFORE UPDATE",
        body="".join(lines),
    )


def _refusal(message: str) -> ImmutableColumnError:
    return ImmutableColumnError(message, sqlstate=IMMUTABLE_COLUMN_SQLSTATE)


def refuse_frozen_write(model: type, verb: str, columns: Iterable[str]) -> None:
    """Refuse a set-based write (``update``, ``bulk_update``, an upsert) that
    names a fixed column of ``model``. One attribute read for a model with no
    freeze."""
    freeze: ColumnFreeze | None = model._meta.column_freeze
    if freeze is None:
        return
    fixed = sorted(column for column in columns if freeze.freezes(column))
    if fixed:
        raise _refusal(
            f"{model.__name__}.objects.{verb}() would write {fixed}, fixed when "
            f"a {model.__name__} row is inserted ({freeze.source})"
        )


def refuse_frozen_delete(model: type, verb: str) -> None:
    """Refuse a DELETE (``Model.delete``, ``QuerySet.delete``) of a table whose
    rows are history (a frozen interval ledger). One attribute read for a
    model with no freeze."""
    freeze: ColumnFreeze | None = model._meta.column_freeze
    if freeze is None or not freeze.undeletable:
        return
    raise _refusal(
        f"{model.__name__}.{verb}() would delete rows of a table that keeps "
        f"every row as history ({freeze.source}); close the interval instead"
    )


def refuse_frozen_save(
    model: type, pk: BindValue, columns: Iterable[str], *, sealed: bool
) -> None:
    """Refuse a ``save()`` of stored row ``pk`` that would change ``columns``.

    ``columns`` are the ones the save knows it changes (see the module
    docstring for the in-place container case); ``sealed`` when the row's
    seal column was set as read, so no column but a managed one may change.
    """
    freeze: ColumnFreeze = model._meta.column_freeze
    if sealed:
        moved = sorted(c for c in columns if c not in freeze.managed)
        if moved:
            raise _refusal(
                f"{model.__name__}.save() would change {moved} of stored row "
                f"{pk!r}, which is sealed: {freeze.seal} is set, so the row no "
                f"longer changes ({freeze.source})"
            )
        return
    fixed = sorted(c for c in columns if freeze.freezes(c))
    if fixed:
        raise _refusal(
            f"{model.__name__}.save() would change {fixed} of stored row "
            f"{pk!r}, fixed when the row was inserted ({freeze.source})"
        )
