"""Double-entry journals the database keeps balanced: ``Meta.balanced_by``.

A double-entry journal is a table of lines, each an amount on one side —
debit or credit — of some account, grouped by the transaction they record (a
request, a transfer, a charge run). The one invariant that makes it a journal
is that every group balances: its debits equal its credits. A writer that
checks the sum before it commits holds that for its own writes only; a second
writer — a fixture load, a repair script, a hand SQL session, a service with a
bug — commits an unbalanced group and nothing notices until a statement
does not add up.

A model declares the invariant once::

    class LedgerEntry(TimestampMixin, Model):
        class Meta:
            table = "ledger_entries"
            append_only = True
            balanced_by = JournalBalance(group=("request_id", "currency"))
            indexes = [Index(fields=("request_id", "currency"))]

        id: int = Field(primary_key=True, auto=True)
        request_id: int = Field()
        currency: str = Field(max_length=3)
        side: str = Field()                  # "debit" | "credit"
        amount: Decimal = Field(max_digits=20, decimal_places=6)

``group`` names the columns that identify one balanced set (a group of lines
in more than one currency balances per currency, so the currency belongs in
the group); ``side`` and ``amount`` name the columns holding the side and the
non-negative amount, and ``debit``/``credit`` the two values ``side`` holds
(an enum column's ``.value``s).

``hyper setup`` installs a constraint trigger, ``DEFERRABLE INITIALLY
DEFERRED``, on INSERT, UPDATE and DELETE: at COMMIT, for each group a row of
the transaction touched, it sums debits minus credits and refuses the COMMIT
with SQLSTATE ``23H04``
(:class:`~hyperdjango.db.pgzig_connection.UnbalancedJournalError`) naming the
table, the group and the net when it is not zero. Deferred, so a group may be
written line by line, over several statements, and is judged once it is
whole; a row whose side is neither value, or whose amount is NULL or
negative, is refused the same way. A reversal bundle — a line on the other
side for every line of the set it replaces, then the new set — is two
balanced sets and commits.

What the check costs. The group is matched with plain ``=`` on each group
column, so the table's index leading with the group's first column (the
class is refused without one) finds the group's lines, however long the
journal is; ``IS NOT DISTINCT FROM`` cannot use a btree index and scanned the
whole table once per written line. ``=`` never matches NULL, so every group
column and the amount must be NOT NULL (the class is refused otherwise), and
the amount a numeric column (an integer or ``Decimal``, never a float).
PostgreSQL defers row triggers only, so the check fires once per written
line; it sums a group once per pass and skips the group's other lines: the
function remembers the last group it judged in a transaction-local setting
(``hyper_journal.t<table oid>``), and a statement trigger on the table
(``hyper_journal_memo``) forgets it after every write statement, so a line
written after a group was judged — after ``SET CONSTRAINTS ALL IMMEDIATE`` —
is judged again with its group. A bundle of N lines in one group is one
indexed sum at COMMIT, not N.

The function resolves its table in the schema ``hyper setup`` installed it
in (its ``search_path`` is pinned), so a session whose ``search_path`` names
another schema first — another tenant's copy of the table — cannot make the
check sum the wrong table.

A trigger added to a table that already holds lines checks only what is
written from then on: :func:`unbalanced_groups` lists the groups already out
of balance, for an operator to settle before trusting the history.
"""

from collections.abc import Collection
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import (
    JOURNAL_UNBALANCED_SQLSTATE,
    UnbalancedJournalError,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.table_triggers import TableTrigger
from hyperdjango.where import BindValue

__all__ = [
    "JournalBalance",
    "UnbalancedJournalError",
    "group_net_sql",
    "journal_balance_trigger",
    "journal_memo_trigger",
    "journal_triggers",
    "unbalanced_groups",
    "validate_journal_balance",
]

# An unbalanced journal group is the writer's bug, never the caller's request:
# no client can correct it, so it is a 500 (the default) — registered here so
# the mapping is stated, not inherited by accident.
register_exception_status(UnbalancedJournalError, 500)


@dataclass(frozen=True, slots=True)
class JournalBalance:
    """``Meta.balanced_by``: which lines form one balanced set, and how a line
    says its side and amount. See the module docstring."""

    group: tuple[str, ...]
    side: str = "side"
    amount: str = "amount"
    debit: str = "debit"
    credit: str = "credit"

    def __post_init__(self) -> None:
        if isinstance(self.group, str) or not isinstance(self.group, tuple):
            raise TypeError(
                f"JournalBalance.group is a tuple of column names, got {self.group!r}"
            )
        if not self.group:
            raise TypeError("JournalBalance.group names no column")
        for column in (*self.group, self.side, self.amount):
            validate_identifier(column, kind="column", source="JournalBalance")
        if len(set(self.group)) != len(self.group):
            raise TypeError(f"JournalBalance.group names a column twice: {self.group}")
        if self.side in self.group or self.amount in self.group:
            raise TypeError("JournalBalance: side and amount cannot be group columns")
        for value in (self.debit, self.credit):
            if not value or "'" in value or "\\" in value:
                raise TypeError(
                    f"JournalBalance side values are plain non-empty text, got {value!r}"
                )
        if self.debit == self.credit:
            raise TypeError("JournalBalance: debit and credit are the same value")


#: The SQL types an amount column may have: exact numbers. A float column
#: would sum 0.1 + 0.2 to something that is not 0.3, so a balanced group
#: could net a rounding residue (or an unbalanced one net zero).
_EXACT_AMOUNT_TYPES = ("NUMERIC", "DECIMAL", "INTEGER", "BIGINT", "SMALLINT")


def validate_journal_balance(
    balance: JournalBalance,
    columns: Collection[str],
    indexed_leading: Collection[str],
    where: str,
    *,
    nullable: Collection[str],
    amount_type: str,
) -> None:
    """Refuse a declaration the check cannot hold exactly and cheaply.

    A column the table does not have; a table with no index leading with the
    group's first column (every commit sums a group; without one that is a
    scan per written line); a nullable group or amount column (the group is
    matched with ``=``, which an index can serve and which never matches
    NULL — and a NULL amount is not an amount); an amount column of a type
    that is not an exact number (``amount_type``, the column's SQL type).
    ``nullable`` names the table's columns that admit NULL.
    """
    missing = sorted(
        {*balance.group, balance.side, balance.amount} - frozenset(columns)
    )
    if missing:
        raise TypeError(
            f"{where} Meta.balanced_by names columns the table does not have: {missing}"
        )
    if balance.group[0] not in indexed_leading:
        raise TypeError(
            f"{where} Meta.balanced_by sums a group at every COMMIT, so the table "
            f"needs an index leading with {balance.group[0]!r}: declare "
            f"Index(fields={balance.group!r}) in Meta.indexes"
        )
    loose = sorted(frozenset((*balance.group, balance.amount)) & frozenset(nullable))
    if loose:
        raise TypeError(
            f"{where} Meta.balanced_by needs NOT NULL group and amount columns "
            f"(a group is matched with =, which never matches NULL, and a NULL "
            f"amount is not an amount); nullable: {loose}"
        )
    if not amount_type.upper().startswith(_EXACT_AMOUNT_TYPES):
        raise TypeError(
            f"{where} Meta.balanced_by amount column {balance.amount!r} is "
            f"{amount_type}; a journal sums exact amounts: declare it Decimal "
            f"(NUMERIC) or int"
        )


def _memo_setting() -> str:
    """The transaction-local setting naming the group last judged on this table."""
    return "'hyper_journal.t' || TG_RELID::text"


def _group_key(balance: JournalBalance, row: str) -> str:
    """The group's values as one text: a row constructor's text form, which
    quotes any value holding a delimiter, so two groups never share one."""
    values = ", ".join(f"{row}.{qi(column)}" for column in balance.group)
    return f"ROW({values})::text"


def _group_net(
    table: str, balance: JournalBalance, values: list[str]
) -> tuple[str, str]:
    """The net of one group — its expression, and the FROM/WHERE naming the
    group's lines, matched with ``=`` on each group column against ``values``
    (one SQL expression per column)."""
    side = f"t.{qi(balance.side)}::text"
    amount = f"t.{qi(balance.amount)}"
    match = " AND ".join(
        f"t.{qi(column)} = {value}"
        for column, value in zip(balance.group, values, strict=True)
    )
    return (
        f"coalesce(sum(CASE {side} WHEN '{balance.debit}' THEN "
        f"{amount} WHEN '{balance.credit}' THEN -{amount} END), 0)",
        f"FROM {qi(table)} t WHERE {match}",
    )


def group_net_sql(table: str, balance: JournalBalance) -> str:
    """The query the trigger runs for one group, with the group's values as
    ``$1..$n`` — for ``EXPLAIN``: its plan must be an index scan."""
    validate_identifier(table, kind="table", source="group_net_sql")
    values = [f"${index}" for index in range(1, len(balance.group) + 1)]
    net, lines = _group_net(table, balance, values)
    return f"SELECT {net} {lines}"


def _judge(table: str, balance: JournalBalance, row: str) -> str:
    """Sum ``row``'s group unless it is the group this pass judged last."""
    values = [f"{row}.{qi(column)}" for column in balance.group]
    placeholders = ", ".join(f"{column}=%" for column in balance.group)
    net, lines = _group_net(table, balance, values)
    return (
        f"        hyper_key := {_group_key(balance, row)};\n"
        "        IF current_setting(hyper_memo, true) IS DISTINCT FROM hyper_key THEN\n"
        f"            SELECT {net}\n"
        f"              INTO hyper_net {lines};\n"
        "            IF hyper_net <> 0 THEN\n"
        f"                RAISE EXCEPTION 'unbalanced journal %: group ({placeholders}) "
        f"nets % (debits minus credits)', TG_TABLE_NAME, {', '.join(values)}, "
        "hyper_net\n"
        f"                    USING ERRCODE = '{JOURNAL_UNBALANCED_SQLSTATE}', "
        f"TABLE = '{table}';\n"
        "            END IF;\n"
        "            PERFORM set_config(hyper_memo, hyper_key, true);\n"
        "        END IF;\n"
    )


def _refuse_line(table: str, balance: JournalBalance) -> str:
    """A line whose side is neither value, or whose amount is NULL or negative."""
    side = f"NEW.{qi(balance.side)}::text"
    amount = f"NEW.{qi(balance.amount)}"
    return (
        f"        IF {side} IS NULL OR {side} NOT IN "
        f"('{balance.debit}', '{balance.credit}') THEN\n"
        "            RAISE EXCEPTION 'unbalanced journal %: side % is neither "
        f"{balance.debit} nor {balance.credit}', TG_TABLE_NAME, {side}\n"
        f"                USING ERRCODE = '{JOURNAL_UNBALANCED_SQLSTATE}', "
        f"COLUMN = '{balance.side}', TABLE = '{table}';\n"
        "        END IF;\n"
        f"        IF {amount} IS NULL OR {amount} < 0 THEN\n"
        "            RAISE EXCEPTION 'unbalanced journal %: amount % is not a "
        f"non-negative amount', TG_TABLE_NAME, {amount}\n"
        f"                USING ERRCODE = '{JOURNAL_UNBALANCED_SQLSTATE}', "
        f"COLUMN = '{balance.amount}', TABLE = '{table}';\n"
        "        END IF;\n"
    )


def journal_balance_trigger(table: str, balance: JournalBalance) -> TableTrigger:
    """The deferred constraint trigger that refuses an unbalanced COMMIT."""
    validate_identifier(table, kind="table", source="journal_balance_trigger")
    body = (
        "DECLARE\n"
        "    hyper_net numeric;\n"
        "    hyper_key text;\n"
        f"    hyper_memo text := {_memo_setting()};\n"
        "BEGIN\n"
        "    IF TG_OP <> 'DELETE' THEN\n"
        + _refuse_line(table, balance)
        + _judge(table, balance, "NEW")
        + "    END IF;\n"
        "    IF TG_OP <> 'INSERT' THEN\n"
        + _judge(table, balance, "OLD")
        + "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
    )
    return TableTrigger(
        table=table,
        family="hyper_journal_balance",
        timing="AFTER INSERT OR UPDATE OR DELETE",
        body=body,
        deferred=True,
        pinned=True,
    )


def journal_memo_trigger(table: str) -> TableTrigger:
    """The statement trigger that makes the balance check forget its last group.

    Fires after every write statement on the table, so a line written after
    its group was judged (a ``SET CONSTRAINTS ALL IMMEDIATE`` pass, then more
    writes) is judged again at COMMIT rather than skipped as already seen.
    """
    validate_identifier(table, kind="table", source="journal_memo_trigger")
    return TableTrigger(
        table=table,
        family="hyper_journal_memo",
        timing="AFTER INSERT OR UPDATE OR DELETE",
        body=(
            "BEGIN\n"
            f"    PERFORM set_config({_memo_setting()}, '', true);\n"
            "    RETURN NULL;\n"
            "END;\n"
        ),
        statement=True,
    )


def journal_triggers(table: str, balance: JournalBalance) -> tuple[TableTrigger, ...]:
    """Every trigger ``Meta.balanced_by`` installs: the check, and its memo reset."""
    return (journal_balance_trigger(table, balance), journal_memo_trigger(table))


async def unbalanced_groups(
    model: type, db: Database, *, limit: int = 100
) -> list[dict[str, BindValue]]:
    """The groups of ``model``'s journal whose lines do not balance.

    Each is the group's column values plus ``net`` (debits minus credits).
    The trigger judges what is written after it is installed; this reads what
    is already there — the first thing to run when ``balanced_by`` is added to
    a table that holds lines, or when triggers were ever disabled.
    """
    balance: JournalBalance | None = model._meta.balanced_by
    if balance is None:
        raise TypeError(f"{model.__name__} declares no Meta.balanced_by")
    if limit < 1:
        raise ValueError(f"unbalanced_groups: limit must be >= 1, got {limit!r}")
    group = ", ".join(qi(column) for column in balance.group)
    side, amount = qi(balance.side), qi(balance.amount)
    sql = (
        f"SELECT {group}, sum(CASE {side}::text WHEN $1 THEN {amount} "
        f"WHEN $2 THEN -{amount} END) AS net "
        f"FROM {qi(model._meta.table)} GROUP BY {group} "
        f"HAVING coalesce(sum(CASE {side}::text WHEN $1 THEN {amount} "
        f"WHEN $2 THEN -{amount} END), 0) <> 0 "
        f"OR bool_or({side}::text IS DISTINCT FROM $1 AND {side}::text "
        f"IS DISTINCT FROM $2) "
        f"ORDER BY {group} LIMIT $3"
    )
    return await db.query(sql, balance.debit, balance.credit, limit)
