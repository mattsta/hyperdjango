"""Denormalized counts the database keeps: ``Meta.counters``.

A column like ``Forum.post_count`` answers "how many posts does this forum
have" without a COUNT on every page view. Kept by hand, every writer of a
post has to remember it: the insert, the delete, the soft delete, the
restore, a move to another forum, the publish of a draft, a bulk delete, a
statement a maintenance job runs — and a call site that forgets one leaves the
count wrong until something reconciles it. Written as ``F("post_count") + 1``
beside the insert, two concurrent requests are still exact, but only on the
paths that remembered.

The child model declares the count instead, once::

    class Post(SoftDeleteMixin, TimestampMixin, Model):
        class Meta:
            table = "posts"
            counters = (
                CounterCache(
                    Forum, "post_count", fk="forum_id",
                    where=Q(is_deleted=False, status="published"),
                ),
            )

and ``hyper setup`` installs a row trigger on the child table that moves the
parent's column in the same statement as the child write: an insert that
matches ``where`` adds one to the row ``fk`` names, a delete that matched
takes one away, and an update of ``fk`` or of a column ``where`` reads (a
soft delete, a restore, a publish, a move between parents) takes one from the
old parent and adds one to the new as the old and new rows say. Every writer
is covered — the ORM, a bulk ``QuerySet.update()``, raw SQL — and the parent
row's lock makes concurrent writers exact. Updates of any other column never
fire the trigger (``AFTER UPDATE OF <fk>, <where columns>``).

The count is declared on the child because the child names its parent: the
parent class exists when the child is defined, never the other way round.

:func:`reconcile_counters` is the repair verb for a count that was written
some other way (a direct UPDATE of the column, rows loaded with triggers off);
:func:`counter_drift` reports such rows without changing them.
"""

from dataclasses import dataclass

from hyperdjango.constraints import compile_condition
from hyperdjango.database import Database, get_db
from hyperdjango.expressions import Q
from hyperdjango.lookups import split_lookup_key
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.sqlident import qi
from hyperdjango.table_triggers import RESERVED_TAGS, TableTrigger


@dataclass(frozen=True, slots=True)
class CounterCache:
    """A parent column that counts the child rows naming it.

    ``parent`` is the model holding the count, ``column`` its integer column,
    ``fk`` the child's foreign key to ``parent``, and ``where`` the condition a
    child row must meet to be counted (``None``: every row). ``where`` is a
    ``Q`` over the child's own columns, with values the CHECK compiler can
    write as literals.
    """

    parent: type
    column: str
    fk: str
    where: Q | None = None


@dataclass(frozen=True, slots=True)
class BoundCounter:
    """A :class:`CounterCache` resolved against its child's table."""

    child_table: str
    parent_table: str
    parent_key: str
    column: str
    fk: str
    #: The condition over the child's columns, unqualified; ``TRUE`` for none.
    condition_sql: str
    #: The same condition over the trigger's ``new`` / ``old`` row.
    new_condition_sql: str
    old_condition_sql: str
    #: The child columns whose change can move the count.
    watched: tuple[str, ...]
    #: The counter's identity (child key, parent column): the family its
    #: trigger's name starts with, whatever its condition.
    family: str


@dataclass(frozen=True, slots=True)
class CounterDrift:
    """One parent row whose stored count differs from its children."""

    child_table: str
    column: str
    parent_key: int | str
    stored: int
    counted: int


#: parent model → the counters its columns hold, in declaration order.
_COUNTERS_BY_PARENT: dict[type, list[BoundCounter]] = {}


def _condition_columns(condition: Q, into: list[str]) -> None:
    for child in condition.children:
        if isinstance(child, Q):
            _condition_columns(child, into)
            continue
        column = split_lookup_key(child[0]).column_path[0]
        if column not in into:
            into.append(column)


def bind_counter(child: type, counter: CounterCache) -> BoundCounter:
    """``counter`` resolved against ``child``'s table, or a refusal naming why.

    The foreign key must be a column of the child declared as a foreign key
    to the parent's table; the count must be a non-key column of the parent,
    and the parent must have a single-column primary key.
    """
    meta = child._meta
    where = (
        f"{child.__name__}.Meta.counters ({counter.parent.__name__}.{counter.column})"
    )
    parent_meta = counter.parent._meta
    if parent_meta.abstract or not parent_meta.table:
        raise TypeError(f"{where}: the parent must be a concrete model")
    if parent_meta.is_composite_pk:
        raise TypeError(f"{where}: the parent's primary key is composite")
    parent_field = parent_meta.fields.get(counter.column)
    if parent_field is None:
        raise TypeError(
            f"{where}: {counter.column!r} is not a column of {parent_meta.table!r}"
        )
    if parent_field.primary_key or parent_field.auto:
        raise TypeError(f"{where}: {counter.column!r} is a key column")
    fk_field = meta.fields.get(counter.fk)
    if fk_field is None:
        raise TypeError(f"{where}: {counter.fk!r} is not a column of {meta.table!r}")
    target = (fk_field.foreign_key or "").partition(".")[0]
    if target != parent_meta.table:
        raise TypeError(
            f"{where}: {counter.fk!r} must be a foreign key to "
            f"{parent_meta.table!r} (declare Field(foreign_key={counter.parent.__name__}))"
        )
    columns = frozenset(meta.fields) | frozenset(meta.sti_child_fields)
    watched = [counter.fk]
    if counter.where is None:
        condition_sql = new_sql = old_sql = "TRUE"
    else:
        condition_sql = compile_condition(counter.where, columns, where)
        new_sql = compile_condition(counter.where, columns, where, "new")
        old_sql = compile_condition(counter.where, columns, where, "old")
        _condition_columns(counter.where, watched)
        for tag in RESERVED_TAGS:
            if tag in condition_sql:
                raise TypeError(f"{where}: the condition contains {tag!r}")
    digest = sha256_hex_truncated(
        f"{meta.table}.{counter.fk}>{parent_meta.table}.{counter.column}".encode(), 16
    )
    return BoundCounter(
        child_table=meta.table,
        parent_table=parent_meta.table,
        parent_key=parent_meta.pk_field,
        column=counter.column,
        fk=counter.fk,
        condition_sql=condition_sql,
        new_condition_sql=new_sql,
        old_condition_sql=old_sql,
        watched=tuple(watched),
        family=f"hyper_counter_{digest}",
    )


def register_counters(child: type) -> None:
    """Resolve every counter ``child`` declares, at class creation.

    A declaration that cannot be kept (a column that is not there, a key that
    is not a foreign key to the parent, a condition with no SQL spelling) is
    refused here, at import, rather than at the first ``hyper setup``.
    """
    for counter in child._meta.counters:
        bound = bind_counter(child, counter)
        held = _COUNTERS_BY_PARENT.setdefault(counter.parent, [])
        held[:] = [
            b
            for b in held
            if (b.child_table, b.column) != (bound.child_table, bound.column)
        ]
        held.append(bound)


def counters_of(parent: type) -> tuple[BoundCounter, ...]:
    """The counters held in ``parent``'s columns, as their children declared them."""
    return tuple(_COUNTERS_BY_PARENT.get(parent, ()))


def counter_trigger(bound: BoundCounter) -> TableTrigger:
    """The row trigger that keeps one counter, as its DDL states it."""
    parent = qi(bound.parent_table)
    column = qi(bound.column)
    key = qi(bound.parent_key)
    fk = qi(bound.fk)
    old_in = f"(OLD.{fk} IS NOT NULL AND COALESCE({bound.old_condition_sql}, FALSE))"
    new_in = f"(NEW.{fk} IS NOT NULL AND COALESCE({bound.new_condition_sql}, FALSE))"
    watched = ", ".join(qi(c) for c in bound.watched)
    return TableTrigger(
        table=bound.child_table,
        family=bound.family,
        timing=f"AFTER INSERT OR DELETE OR UPDATE OF {watched}",
        body=(
            "BEGIN\n"
            f"    IF TG_OP = 'UPDATE' AND NEW.{fk} IS NOT DISTINCT FROM OLD.{fk}\n"
            f"       AND {old_in} = {new_in} THEN\n"
            "        RETURN NULL;\n"
            "    END IF;\n"
            f"    IF TG_OP <> 'INSERT' AND {old_in} THEN\n"
            f"        UPDATE {parent} SET {column} = {column} - 1 WHERE {key} = OLD.{fk};\n"
            "    END IF;\n"
            f"    IF TG_OP <> 'DELETE' AND {new_in} THEN\n"
            f"        UPDATE {parent} SET {column} = {column} + 1 WHERE {key} = NEW.{fk};\n"
            "    END IF;\n"
            "    RETURN NULL;\n"
            "END;\n"
        ),
        # The body updates the parent table by name: resolved in the schema
        # the trigger was installed in, never the writing session's path.
        pinned=True,
    )


def counter_triggers(child: type) -> tuple[TableTrigger, ...]:
    """The triggers that keep every counter ``child`` declares.

    Each is named by its counter and its whole definition, so a changed
    condition or watched column is a new trigger that replaces the old one
    (see :mod:`hyperdjango.table_triggers`).
    """
    return tuple(
        counter_trigger(bind_counter(child, counter))
        for counter in child._meta.counters
    )


def _counted_sql(bound: BoundCounter) -> str:
    """Each parent row's stored count beside the count of its children."""
    parent = qi(bound.parent_table)
    key = qi(bound.parent_key)
    column = qi(bound.column)
    fk = qi(bound.fk)
    return (
        f"SELECT p.{key}, p.{column}, COALESCE(c.n, 0) "
        f"FROM {parent} p LEFT JOIN ("
        f"SELECT {fk} AS k, count(*) AS n FROM {qi(bound.child_table)} "
        f"WHERE {fk} IS NOT NULL AND ({bound.condition_sql}) GROUP BY {fk}"
        f") c ON c.k = p.{key} "
        f"WHERE p.{column} IS DISTINCT FROM COALESCE(c.n, 0)"
    )


async def counter_drift(parent: type, db: Database | None = None) -> list[CounterDrift]:
    """Every row of ``parent`` whose stored count differs from its children.

    Read-only. Under the trigger every committed state is consistent, so a
    row listed here was written some other way.
    """
    db = db or get_db()
    drift: list[CounterDrift] = []
    for bound in counters_of(parent):
        rows = await db.query_tuples(_counted_sql(bound) + " ORDER BY 1")
        drift.extend(
            CounterDrift(bound.child_table, bound.column, key, stored, counted)
            for key, stored, counted in rows
        )
    return drift


async def reconcile_counters(
    parent: type, db: Database | None = None
) -> list[CounterDrift]:
    """Set every drifted count held in ``parent``'s columns to its children.

    Returns the rows it corrected, each with the count it held before.

    Exact beside live writers: the drifted parent rows are locked first, and
    the recount runs in a later statement, so it reads every child committed
    before the lock was granted. A child write still in flight is either
    already holding the parent row (the lock waits for it, and the recount
    then sees it) or will take the row after this commits (its trigger then
    adds itself to the recounted value, which did not include it).
    """
    db = db or get_db()
    fixed: list[CounterDrift] = []
    for bound in counters_of(parent):
        key = qi(bound.parent_key)
        column = qi(bound.column)
        async with db.transaction():
            locked = await db.query_tuples(
                _counted_sql(bound) + " ORDER BY 1 FOR UPDATE OF p"
            )
            if not locked:
                continue
            stored = {row[0]: row[1] for row in locked}
            rows = await db.query_tuples(
                f"UPDATE {qi(bound.parent_table)} p SET {column} = s.n "
                f"FROM ({_counted_sql(bound)}) AS s(k, stored, n) "
                f"WHERE p.{key} = s.k AND p.{key} = ANY($1) "
                f"RETURNING p.{key}, p.{column}",
                list(stored),
            )
        fixed.extend(
            CounterDrift(bound.child_table, bound.column, k, stored[k], counted)
            for k, counted in rows
        )
    return fixed
