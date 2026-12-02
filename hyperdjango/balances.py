"""Running balances the database keeps: ``Meta.balances``.

A journal's balance per key — what one organization owes on its receivable
in one currency — is the signed sum of its lines: debits less credits. Summed
on every read, it costs a scan of the key's whole history: an organization
rated a hundred thousand times reads a hundred thousand lines each time its
credit is checked, and the read grows for as long as the journal is kept.
Kept by hand beside each write, every writer has to remember it, and a second
writer (a repair, a fixture load, raw SQL) leaves it wrong.

The journal declares the balance instead, once::

    class LedgerEntry(TimestampMixin, Model):
        class Meta:
            append_only = True
            balances = (
                BalanceCache(
                    ReceivableBalance,
                    key=(("party_org_id", "org_id"), ("currency", "currency")),
                    where=Q(account="customer_receivable"),
                ),
            )

and ``hyper setup`` installs two statement triggers on the journal, with
transition tables: after an INSERT statement, the lines it wrote that meet
``where`` are summed per key (debits less credits) and added to the balance
model's row for that key; after a DELETE statement (the retention sweeper's,
the only delete an append-only journal allows), the lines it removed are
taken away the same way. One upsert per statement, however many lines it
wrote; every writer is covered — the ORM, a bulk insert, raw SQL — and the
balance commits or rolls back with the lines. Several journals may keep one
balance model (an organization's receivable spans four journals): each
declares its own :class:`BalanceCache` into the same model and key.

**Shards.** Every rated request of one organization writes its receivable:
one balance row per key would make every writer of that organization wait on
the row lock of the one before it until COMMIT — a throughput ceiling on the
rating path. The balance is kept in ``shards`` rows per key instead, chosen
by the writing backend (``pg_backend_pid() % shards``): concurrent writers
land on different rows, and a read sums at most ``shards`` rows. Rows are
upserted in key order, so two statements writing several keys cannot
deadlock on each other.

**What it requires.** The journal must be ``append_only`` (an UPDATE could
move a line between keys or change its amount with no trigger to follow it);
the key's journal columns, ``side`` and ``amount`` must be columns of the
journal and ``amount`` an exact number; the balance model must hold the key's
columns, an integer shard column, an exact balance column, and a unique key
over the key's columns and the shard. A line whose key has a NULL is not
counted (a platform account names no party). Every one of these is refused
when the class is built.

:func:`balance_drift` lists the keys whose kept balance differs from their
lines (a balance written some other way, a journal loaded with triggers
off); :func:`reconcile_balances` sets them from the lines, exact beside live
writers.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from hyperdjango.constraints import compile_condition, render_sql_literal
from hyperdjango.database import Database, get_db
from hyperdjango.expressions import Q
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.sqlident import qi
from hyperdjango.table_triggers import RESERVED_TAGS, TableTrigger
from hyperdjango.where import BindValue

__all__ = [
    "BalanceCache",
    "BalanceDrift",
    "BoundBalance",
    "balance_drift",
    "balance_triggers",
    "balances_of",
    "bind_balance",
    "reconcile_balances",
    "register_balances",
]

#: The most shards one balance may declare.
MAX_SHARDS = 1024

#: The name each trigger's transition table has in its body.
_ROWS = "hyper_balance_rows"

#: Column types a balance or an amount may have: exact numbers.
_EXACT_TYPES = ("NUMERIC", "DECIMAL", "INTEGER", "BIGINT", "SMALLINT")
_INTEGER_TYPES = ("INTEGER", "BIGINT", "SMALLINT")


@dataclass(frozen=True, slots=True)
class BalanceCache:
    """A running balance of this journal's lines, kept in ``into`` per key.

    ``key`` pairs each journal column with the balance model's column that
    holds it; ``where`` is the condition a line must meet to be counted (a
    ``Q`` over the journal's own columns, with values the CHECK compiler can
    write as literals; ``None``: every line). ``side``/``amount`` name the
    journal's columns and ``debit``/``credit`` the two values ``side`` holds;
    the balance is debits less credits. ``column`` and ``shard`` name the
    balance model's balance and shard columns; ``shards`` how many rows a
    key's balance is spread over (see the module docstring).
    """

    into: type
    key: tuple[tuple[str, str], ...]
    where: Q | None = None
    side: str = "side"
    amount: str = "amount"
    debit: str = "debit"
    credit: str = "credit"
    column: str = "balance"
    shard: str = "shard"
    shards: int = 16


@dataclass(frozen=True, slots=True)
class BoundBalance:
    """A :class:`BalanceCache` resolved against its journal's table."""

    journal_table: str
    balance_table: str
    #: (journal column, balance column), in the key's order.
    key: tuple[tuple[str, str], ...]
    #: The condition over the journal's columns, unqualified; ``TRUE`` for
    #: none — with every key column NOT NULL added.
    condition_sql: str
    side: str
    amount: str
    debit: str
    credit: str
    column: str
    shard: str
    shards: int
    #: Whether the balance model keeps ``created_at`` / ``updated_at``.
    stamped: bool
    #: The balance's identity (journal table, balance table, key): what its
    #: two triggers' families are made of.
    digest: str

    @property
    def balance_keys(self) -> tuple[str, ...]:
        return tuple(b for _, b in self.key)

    @property
    def journal_keys(self) -> tuple[str, ...]:
        return tuple(j for j, _ in self.key)

    def signed_sql(self) -> str:
        """One line's contribution: its amount, negative on the credit side."""
        side = qi(self.side)
        amount = qi(self.amount)
        return (
            f"CASE WHEN {side} = {render_sql_literal(self.debit)} THEN {amount} "
            f"ELSE -{amount} END"
        )


@dataclass(frozen=True, slots=True)
class BalanceDrift:
    """One key whose kept balance differs from its journals' lines."""

    balance_table: str
    key: tuple[BindValue, ...]
    kept: Decimal
    summed: Decimal


#: balance model → the balances its rows hold, as their journals declared them.
_BALANCES_BY_MODEL: dict[type, list[BoundBalance]] = {}

type ColumnType = Callable[[type, str], str]
"""A model's column's SQL type as ``hyper setup`` writes it (the models
module's own resolver, handed in: this module is imported by it)."""


def bind_balance(
    journal: type, cache: BalanceCache, column_type: ColumnType
) -> BoundBalance:
    """``cache`` resolved against ``journal``'s table, or a refusal naming why."""

    def _type(model: type, column: str) -> str:
        return column_type(model, column).strip().upper()

    meta = journal._meta
    balance_meta = cache.into._meta
    where = f"{journal.__name__}.Meta.balances ({cache.into.__name__})"
    if not meta.append_only:
        raise TypeError(
            f"{where}: the journal must be append_only — an UPDATE could move a "
            "line between keys, or change its amount, with no trigger to follow it"
        )
    if balance_meta.abstract or not balance_meta.table:
        raise TypeError(f"{where}: the balance model must be a concrete model")
    if not cache.key:
        raise TypeError(f"{where}: the key names no column")
    if not 1 <= cache.shards <= MAX_SHARDS:
        raise TypeError(f"{where}: shards is 1 to {MAX_SHARDS}, got {cache.shards}")
    if cache.debit == cache.credit or not cache.debit or not cache.credit:
        raise TypeError(f"{where}: debit and credit are two different values")
    columns = frozenset(meta.fields) | frozenset(meta.sti_child_fields)
    for column in (*(j for j, _ in cache.key), cache.side, cache.amount):
        if column not in columns:
            raise TypeError(f"{where}: {column!r} is not a column of {meta.table!r}")
    if not _type(journal, cache.amount).startswith(_EXACT_TYPES):
        raise TypeError(f"{where}: {cache.amount!r} must be an exact number")
    balance_columns = frozenset(balance_meta.fields)
    for column in (*(b for _, b in cache.key), cache.column, cache.shard):
        if column not in balance_columns:
            raise TypeError(
                f"{where}: {column!r} is not a column of {balance_meta.table!r}"
            )
    if not _type(cache.into, cache.column).startswith(_EXACT_TYPES):
        raise TypeError(f"{where}: {cache.column!r} must be an exact number")
    if not _type(cache.into, cache.shard).startswith(_INTEGER_TYPES):
        raise TypeError(f"{where}: {cache.shard!r} must be an integer column")
    unique = frozenset((*(b for _, b in cache.key), cache.shard))
    declared = {frozenset(together) for together in balance_meta.unique_together} | {
        frozenset(u.fields) for u in balance_meta.uniques
    }
    if unique not in declared:
        raise TypeError(
            f"{where}: {balance_meta.table!r} needs a unique key over "
            f"{sorted(unique)} (Meta.unique_together)"
        )
    not_null = " AND ".join(f"{qi(j)} IS NOT NULL" for j, _ in cache.key)
    if cache.where is None:
        condition_sql = not_null
    else:
        condition_sql = (
            f"({compile_condition(cache.where, columns, where)}) AND {not_null}"
        )
    for tag in RESERVED_TAGS:
        if tag in condition_sql:
            raise TypeError(f"{where}: the condition contains {tag!r}")
    key_text = ",".join(f"{j}>{b}" for j, b in cache.key)
    return BoundBalance(
        journal_table=meta.table,
        balance_table=balance_meta.table,
        key=cache.key,
        condition_sql=condition_sql,
        side=cache.side,
        amount=cache.amount,
        debit=cache.debit,
        credit=cache.credit,
        column=cache.column,
        shard=cache.shard,
        shards=cache.shards,
        stamped="created_at" in balance_columns and "updated_at" in balance_columns,
        digest=sha256_hex_truncated(
            f"{meta.table}>{balance_meta.table}:{key_text}".encode(), 16
        ),
    )


def register_balances(journal: type, column_type: ColumnType) -> None:
    """Resolve every balance ``journal`` declares, at class creation.

    Every journal keeping one balance model must key it by the same balance
    columns (the rows are one balance per key); a declaration that cannot be
    kept is refused here, at import, rather than at the first ``hyper setup``.
    """
    for cache in journal._meta.balances:
        bound = bind_balance(journal, cache, column_type)
        held = _BALANCES_BY_MODEL.setdefault(cache.into, [])
        held[:] = [b for b in held if b.journal_table != bound.journal_table]
        for other in held:
            if (other.balance_keys, other.column, other.shard) != (
                bound.balance_keys,
                bound.column,
                bound.shard,
            ):
                raise TypeError(
                    f"{journal.__name__}.Meta.balances: {bound.balance_table!r} is "
                    f"kept by {other.journal_table!r} with key "
                    f"{other.balance_keys}, column {other.column!r}, shard "
                    f"{other.shard!r}; every journal keeping it must use the same"
                )
        held.append(bound)


def balances_of(model: type) -> tuple[BoundBalance, ...]:
    """The balances ``model``'s rows hold, as their journals declared them."""
    return tuple(_BALANCES_BY_MODEL.get(model, ()))


def _upsert_body(bound: BoundBalance, sign: str) -> str:
    """The trigger body: the statement's counted lines summed per key and
    added (``sign`` ``+``) or taken away (``-``) on the writer's shard."""
    table = qi(bound.balance_table)
    journal_keys = ", ".join(qi(j) for j in bound.journal_keys)
    balance_keys = ", ".join(qi(b) for b in bound.balance_keys)
    column = qi(bound.column)
    shard = qi(bound.shard)
    stamp_columns = ", created_at, updated_at" if bound.stamped else ""
    stamp_values = ", clock_timestamp(), clock_timestamp()" if bound.stamped else ""
    stamp_update = ", updated_at = EXCLUDED.updated_at" if bound.stamped else ""
    negate = "-" if sign == "-" else ""
    return (
        "BEGIN\n"
        f"    INSERT INTO {table} ({balance_keys}, {shard}, {column}{stamp_columns})\n"
        f"    SELECT {journal_keys}, pg_backend_pid() % {bound.shards}, "
        f"{negate}sum({bound.signed_sql()}){stamp_values}\n"
        f"    FROM {_ROWS} WHERE {bound.condition_sql}\n"
        f"    GROUP BY {journal_keys} ORDER BY {journal_keys}\n"
        f"    ON CONFLICT ({balance_keys}, {shard}) DO UPDATE SET "
        f"{column} = {table}.{column} + EXCLUDED.{column}{stamp_update};\n"
        "    RETURN NULL;\n"
        "END;\n"
    )


def balance_triggers(
    journal: type, column_type: ColumnType
) -> tuple[TableTrigger, ...]:
    """The triggers that keep every balance ``journal`` declares: for each,
    one after INSERT (the lines added) and one after DELETE (taken away)."""
    triggers: list[TableTrigger] = []
    for cache in journal._meta.balances:
        bound = bind_balance(journal, cache, column_type)
        triggers.append(
            TableTrigger(
                table=bound.journal_table,
                family=f"hyper_balance_in_{bound.digest}",
                timing="AFTER INSERT",
                body=_upsert_body(bound, "+"),
                statement=True,
                referencing=f"NEW TABLE AS {_ROWS}",
                # The body writes the balance table by name: resolved in the
                # schema the trigger was installed in.
                pinned=True,
            )
        )
        triggers.append(
            TableTrigger(
                table=bound.journal_table,
                family=f"hyper_balance_out_{bound.digest}",
                timing="AFTER DELETE",
                body=_upsert_body(bound, "-"),
                statement=True,
                referencing=f"OLD TABLE AS {_ROWS}",
                pinned=True,
            )
        )
    return tuple(triggers)


def _summed_sql(bounds: Sequence[BoundBalance]) -> str:
    """Every key's lines summed across the journals keeping the balance,
    beside its kept balance; only the keys where they differ."""
    first = bounds[0]
    keys = ", ".join(qi(b) for b in first.balance_keys)
    lines = " UNION ALL ".join(
        "SELECT "
        + ", ".join(f"{qi(j)} AS {qi(b)}" for j, b in bound.key)
        + f", ({bound.signed_sql()}) AS n FROM {qi(bound.journal_table)} "
        f"WHERE {bound.condition_sql}"
        for bound in bounds
    )
    return (
        f"WITH summed AS (SELECT {keys}, sum(n) AS n FROM ({lines}) l "
        f"GROUP BY {keys}), "
        f"kept AS (SELECT {keys}, sum({qi(first.column)}) AS n "
        f"FROM {qi(first.balance_table)} GROUP BY {keys}) "
        f"SELECT {keys}, coalesce(kept.n, 0) AS kept, coalesce(summed.n, 0) AS summed "
        f"FROM summed FULL JOIN kept USING ({keys}) "
        "WHERE coalesce(kept.n, 0) <> coalesce(summed.n, 0) "
        f"ORDER BY {keys}"
    )


def _drift_of(bounds: Sequence[BoundBalance], rows) -> list[BalanceDrift]:
    width = len(bounds[0].key)
    return [
        BalanceDrift(
            bounds[0].balance_table,
            tuple(row[:width]),
            Decimal(row[width]),
            Decimal(row[width + 1]),
        )
        for row in rows
    ]


async def balance_drift(model: type, db: Database | None = None) -> list[BalanceDrift]:
    """Every key of ``model`` whose kept balance differs from its lines.

    Read-only, and a scan of every journal keeping it: under the triggers
    every committed state is consistent, so a key listed here was written
    some other way.
    """
    db = db or get_db()
    bounds = balances_of(model)
    if not bounds:
        return []
    return _drift_of(bounds, await db.query_tuples(_summed_sql(bounds)))


async def reconcile_balances(
    model: type, db: Database | None = None
) -> list[BalanceDrift]:
    """Set every drifted key of ``model`` to its lines. Returns the keys it
    corrected, each with the balance it held before.

    Exact beside live writers: the balance table is locked EXCLUSIVE first
    (a journal writer's trigger waits at its upsert; one that already
    upserted holds the table until it commits, and the lock waits for it),
    and the sum runs in a later statement, so it reads every line committed
    before the lock was granted; a writer waiting behind it adds its own
    lines to the reconciled value after this commits.
    """
    db = db or get_db()
    bounds = balances_of(model)
    if not bounds:
        return []
    first = bounds[0]
    table = qi(first.balance_table)
    keys = first.balance_keys
    async with db.transaction():
        await db.execute(f"LOCK TABLE {table} IN EXCLUSIVE MODE")
        drift = _drift_of(bounds, await db.query_tuples(_summed_sql(bounds)))
        for held in drift:
            match = " AND ".join(f"{qi(k)} = ${n}" for n, k in enumerate(keys, 1))
            await db.execute(f"DELETE FROM {table} WHERE {match}", *held.key)
            if held.summed == 0:
                continue
            stamp_columns = ", created_at, updated_at" if first.stamped else ""
            stamp_values = (
                ", clock_timestamp(), clock_timestamp()" if first.stamped else ""
            )
            placeholders = ", ".join(f"${n}" for n in range(1, len(keys) + 1))
            await db.execute(
                f"INSERT INTO {table} ({', '.join(qi(k) for k in keys)}, "
                f"{qi(first.shard)}, {qi(first.column)}{stamp_columns}) "
                f"VALUES ({placeholders}, 0, ${len(keys) + 1}{stamp_values})",
                *held.key,
                held.summed,
            )
    return drift
