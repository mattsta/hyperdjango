"""Acyclic parent hierarchies, held by the database.

A table whose rows name a parent row of the same table — RBAC groups, tenants,
organizations, metering accounts — is a forest only while nothing closes a
loop. The recursive queries that walk it (a user's role tree, a tenant's
ancestor chain, a billing subtree) assume that it is; one loop makes them repeat
rows (an account's usage counted many times over) or, with no bound, run until
the statement timeout, holding a connection, for every request that touches a
member of the loop. A check in one writer before it writes cannot keep the
loop out: two writers each check, each see no loop, and each commit half of
one; an admin form, an import or a hand-written ``UPDATE`` never ran the check.

So the model declares the hierarchy and the table enforces it::

    class Group(TimestampMixin, Model):
        class Meta:
            table = "groups"
            acyclic_parent = "parent_id"          # names the row by its PK

    class Account(TimestampMixin, Model):
        class Meta:
            table = "accounts"
            acyclic_parent = AcyclicParent("parent_account_id", key="account_id")

``hyper setup`` (``generate_ddl_for_model``), ``makemigrations`` and the
additive schema repair then give the table two things:

- a CHECK that no row is its own parent
  (:func:`hyperdjango.constraints.acyclic_parent_check`), and
- a ``BEFORE INSERT OR UPDATE`` row trigger that walks the new parent's
  ancestors and refuses the row when it meets the row itself
  (:class:`~hyperdjango.db.pgzig_connection.HierarchyCycleError`, SQLSTATE
  ``23H01``) or when the chain would pass :data:`HIERARCHY_MAX_DEPTH`
  (:class:`~hyperdjango.db.pgzig_connection.HierarchyDepthError`, ``23H02``).

The walk is correct under concurrency because every hierarchy write to one
table is serialised on one transaction-scoped advisory lock taken inside the
trigger before the walk, and held to COMMIT: under READ COMMITTED each
statement of the walk takes a fresh snapshot after the lock is granted, so it
reads every edge a previous holder committed. Two transactions writing A→B and
B→A run one after the other and the second is refused. Under REPEATABLE READ
and SERIALIZABLE the transaction's snapshot predates the lock, so the walk
reads each ancestor ``FOR SHARE``: an ancestor another transaction re-parented
after the snapshot is a serialization failure (40001) or a detected deadlock
(40P01) — the retryable refusals those isolation levels promise — never a loop
committed.

The lock is taken AFTER the row lock of the row being written, never before
one, so the trigger cannot deadlock two plain writers against each other. A
transaction that writes a hierarchy edge and then goes on to update another row
of the same table another writer is re-parenting can deadlock with it; the
server detects that and aborts one, it does not hang.

Every recursive query the platform runs over such a table stops at the first
repeated row (``CYCLE ... SET is_cycle``) and at :data:`HIERARCHY_MAX_DEPTH`
levels, so a loop that exists anyway — written before the guard was installed,
or with triggers disabled — ends a query rather than holding a connection, and
a reader that answers with the chain reports it.
"""

from dataclasses import dataclass

from hyperdjango.constraints import CompiledCheck, render_sql_literal
from hyperdjango.db.pgzig_connection import (
    HIERARCHY_CYCLE_SQLSTATE,
    HIERARCHY_DEPTH_SQLSTATE,
    HierarchyCycleError,
    HierarchyDepthError,
    HierarchyError,
)
from hyperdjango.locks import advisory_key_sql, advisory_key_text
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.sqlident import qi, validate_identifier

__all__ = [
    "ACYCLIC_LOCK_NAMESPACE",
    "HIERARCHY_MAX_DEPTH",
    "AcyclicGuard",
    "AcyclicParent",
    "HierarchyCycleError",
    "HierarchyDepthError",
    "HierarchyError",
    "drop_acyclic_guard_sql",
    "is_acyclic_guard_name",
]

#: How many rows one chain may hold, the row itself included: a row may have at
#: most ``HIERARCHY_MAX_DEPTH - 1`` ancestors. The guard refuses a write past
#: it and every recursive walk over a hierarchy table stops at it, so a chain
#: the writers could not keep bounded still ends a query at a known depth.
#: Real hierarchies — organization, team, project; role templates three or
#: four deep — sit far below it.
HIERARCHY_MAX_DEPTH = 32

#: The :func:`hyperdjango.locks.locked_key` namespace of a hierarchy table's
#: writer lock. The key is ``(ACYCLIC_LOCK_NAMESPACE, table)``: application
#: code that takes it with ``locked_key`` waits on exactly the lock the guard
#: trigger takes.
ACYCLIC_LOCK_NAMESPACE = "acyclic_parent"

# ``<table>_acyclic_<8 hex>``: the digest covers the whole function body, so a
# changed guard (another depth bound, another key column) is a new name, which
# is how a migration diff and the additive repair see that the live one no
# longer describes the model.
_GUARD_KIND = "_acyclic_"
_DIGEST_LEN = 8
_MAX_NAME_BYTES = 63

# Dollar-quote tags of the guarded DDL block and the function body within it.
_DDL_TAG = "$hyper_acyclic_ddl$"
_BODY_TAG = "$hyper_acyclic$"


@dataclass(frozen=True, slots=True)
class AcyclicParent:
    """``Meta.acyclic_parent``: the column naming a row's parent in its table.

    ``parent`` is that column. ``key`` is the column the parent is named BY —
    the primary key when None, otherwise a unique column (an account named by
    its account id rather than its serial id). A bare string in ``Meta`` is
    ``AcyclicParent(<string>)``.
    """

    parent: str
    key: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.parent, kind="column", source="AcyclicParent")
        if self.key is not None:
            validate_identifier(self.key, kind="column", source="AcyclicParent")


@dataclass(frozen=True, slots=True)
class AcyclicGuard:
    """The guard a hierarchy table carries, as its DDL states it.

    ``key_type`` is the SQL type of the key column — the type of the walk's
    cursor. ``check`` is the table's no-self-parent CHECK; its name is the
    ``constraint_name`` every refusal carries, one name for the invariant
    whichever part of it refused the row.
    """

    table: str
    parent: str
    key: str
    key_type: str
    check: CompiledCheck

    @property
    def lock_text(self) -> str:
        """The advisory key text this table's hierarchy writers serialise on."""
        return advisory_key_text(ACYCLIC_LOCK_NAMESPACE, self.table)

    def function_body(self) -> str:
        """The trigger function's body: lock, then walk the new parent's chain."""
        parent = qi(self.parent)
        key = qi(self.key)
        table = qi(self.table)
        table_lit = render_sql_literal(self.table)
        parent_lit = render_sql_literal(self.parent)
        check_lit = render_sql_literal(self.check.name)
        return (
            "DECLARE\n"
            f"    hyper_ancestor {self.key_type} := NEW.{parent};\n"
            "    hyper_depth integer := 1;\n"
            "    hyper_snapshot_reads boolean :=\n"
            "        current_setting('transaction_isolation') <> 'read committed';\n"
            "BEGIN\n"
            "    PERFORM pg_advisory_xact_lock("
            f"{advisory_key_sql(render_sql_literal(self.lock_text))});\n"
            "    WHILE hyper_ancestor IS NOT NULL LOOP\n"
            f"        IF hyper_ancestor = NEW.{key} THEN\n"
            "            RAISE EXCEPTION 'row % of % would be its own ancestor through %',\n"
            f"                NEW.{key}, {table_lit}, {parent_lit}\n"
            f"                USING ERRCODE = '{HIERARCHY_CYCLE_SQLSTATE}',\n"
            f"                CONSTRAINT = {check_lit},\n"
            f"                TABLE = {table_lit}, COLUMN = {parent_lit};\n"
            "        END IF;\n"
            "        hyper_depth := hyper_depth + 1;\n"
            f"        IF hyper_depth > {HIERARCHY_MAX_DEPTH} THEN\n"
            "            RAISE EXCEPTION 'row % of % would be more than % levels deep',\n"
            f"                NEW.{key}, {table_lit}, {HIERARCHY_MAX_DEPTH}\n"
            f"                USING ERRCODE = '{HIERARCHY_DEPTH_SQLSTATE}',\n"
            f"                CONSTRAINT = {check_lit},\n"
            f"                TABLE = {table_lit}, COLUMN = {parent_lit};\n"
            "        END IF;\n"
            "        IF hyper_snapshot_reads THEN\n"
            f"            SELECT h.{parent} INTO hyper_ancestor FROM {table} h\n"
            f"                WHERE h.{key} = hyper_ancestor FOR SHARE;\n"
            "        ELSE\n"
            f"            SELECT h.{parent} INTO hyper_ancestor FROM {table} h\n"
            f"                WHERE h.{key} = hyper_ancestor;\n"
            "        END IF;\n"
            "    END LOOP;\n"
            "    RETURN NEW;\n"
            "END\n"
        )

    @property
    def name(self) -> str:
        """The trigger's name, which is also its function's name."""
        digest = sha256_hex_truncated(
            f"{self.table}\x00{self.function_body()}".encode(), _DIGEST_LEN
        )
        suffix = f"{_GUARD_KIND}{digest}"
        return self.table[: _MAX_NAME_BYTES - len(suffix)] + suffix

    def create_sql(self) -> str:
        """Install the guard on the existing table; a no-op when it is there.

        One block, so it is idempotent as text — ``hyper setup`` re-runs it on
        every start — and the function is created in the current schema (the
        one an unqualified ``CREATE TABLE`` just used) with that search path
        pinned, so the walk reads the table the trigger fired on whichever
        search path the writer has. Two processes installing it at once: the
        loser's duplicate-object error is the "already exists" outcome.
        """
        name = self.name
        name_lit = render_sql_literal(name)
        return (
            f"DO {_DDL_TAG}\n"
            "BEGIN\n"
            "    IF to_regprocedure(quote_ident(current_schema()) || '.' || "
            f"quote_ident({name_lit}) || '()') IS NULL THEN\n"
            f"        CREATE FUNCTION {qi(name)}() RETURNS trigger\n"
            "        LANGUAGE plpgsql SET search_path FROM CURRENT\n"
            f"        AS {_BODY_TAG}\n{self.function_body()}{_BODY_TAG};\n"
            "    END IF;\n"
            "    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = "
            f"{render_sql_literal(qi(self.table))}::regclass AND tgname = {name_lit}) THEN\n"
            f"        CREATE TRIGGER {qi(name)}\n"
            f"            BEFORE INSERT OR UPDATE OF {qi(self.parent)}, {qi(self.key)}"
            f" ON {qi(self.table)}\n"
            f"            FOR EACH ROW WHEN (NEW.{qi(self.parent)} IS NOT NULL)\n"
            f"            EXECUTE FUNCTION {qi(name)}();\n"
            "    END IF;\n"
            "END\n"
            f"{_DDL_TAG}"
        )


def drop_acyclic_guard_sql(table: str, name: str) -> str:
    """Remove one guard — trigger and function — from ``table``, as one statement."""
    return (
        f"DO {_DDL_TAG}\n"
        "BEGIN\n"
        f"    DROP TRIGGER IF EXISTS {qi(name)} ON {qi(table)};\n"
        f"    DROP FUNCTION IF EXISTS {qi(name)}();\n"
        "END\n"
        f"{_DDL_TAG}"
    )


def is_acyclic_guard_name(name: str) -> bool:
    """Whether a live trigger name has the shape of a hierarchy guard's."""
    stem, sep, digest = name.rpartition(_GUARD_KIND)
    return (
        bool(stem)
        and bool(sep)
        and len(digest) == _DIGEST_LEN
        and all(c in "0123456789abcdef" for c in digest)
    )
