"""The row triggers a model's ``Meta`` declares, as one kind of schema object.

These declarations install a row trigger on the model's table:
``Meta.counters`` (a parent column kept by every child write,
:mod:`hyperdjango.counters`), ``Meta.append_only`` (UPDATE and DELETE refused),
``Meta.change_token`` (a fresh token on every insert and update),
``Meta.immutable_columns`` / ``Meta.mutable_columns`` (a change to a column
fixed at insert refused, :mod:`hyperdjango.immutable_columns`) and
``Meta.balanced_by`` (a deferred constraint trigger refusing an unbalanced
journal group at COMMIT, :mod:`hyperdjango.journal`). Each is
a :class:`TableTrigger`: its table, its timing, and the body of the function
it runs. ``hyper setup``, ``makemigrations`` and the schema repair all take
them from the same place (``models.model_triggers``), so a migrated database
and one ``hyper setup`` built carry the same triggers.

A trigger is named by what it does. The name is its family — the identity of
the declaration: which counter, or that the table is append-only — then a
digest of the table, the timing, the body and the argument. A changed
declaration (another condition on a counter, another watched column, another
token column) is a new name, which is how a migration diff and the repair see
that the live trigger no longer describes the model, exactly as a hierarchy
guard's name does. The trigger's function has the trigger's name, so every
table owns its functions and dropping one never touches another table.

:meth:`TableTrigger.create_sql` reads the catalog before it writes it: the
function is created only when it is not there, and the trigger only when the
table does not have it. On a table that already carries it the statement
takes no lock on the table, so ``hyper setup`` re-run against a live table
does not queue behind (and then in front of) every open writer. When it does
create the trigger it drops, in the same statement, any other trigger of the
same family on the table — the one a changed declaration replaces — so a
counter is never kept twice, nor missing, while it is swapped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from hyperdjango.constraints import render_sql_literal
from hyperdjango.immortal_compat import immortal
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.sqlident import qi, validate_identifier

#: Dollar-quote tags of the guarded DDL block and the function body within it.
_DDL_TAG = "$hyper_trigger_ddl$"
_BODY_TAG = "$hyper_trigger$"

#: Text a trigger body may not contain: it would end the dollar quotes early.
RESERVED_TAGS = (_DDL_TAG, _BODY_TAG)

_DIGEST_LEN = 8

#: Every name a framework row trigger has had: a family, and a content digest
#: after it. A counter's family carries the 16-hex digest of the counter's
#: identity; ``hyper_change_token`` and a counter's bare family are the names
#: these triggers had before they were named by content, recognised so a
#: database set up then is brought to the current ones.
_FRAMEWORK_NAME = immortal(
    re.compile(
        r"hyper_(?:counter_[0-9a-f]{16}|balance_(?:in|out)_[0-9a-f]{16}|append_only"
        r"|change_token|immutable_columns|journal_balance|journal_memo)"
        r"(?:_[0-9a-f]{8})?\Z"
    )
)

#: The per-table name the append-only trigger had before it was named by
#: content: ``<table>_append_only``.
_LEGACY_APPEND_ONLY_SUFFIX = "_append_only"


@dataclass(frozen=True, slots=True)
class TableTrigger:
    """One row trigger a model declares, as its DDL states it.

    ``family`` is the declaration's identity; the name is the family and a
    digest of everything the trigger does. ``timing`` is the text between the
    trigger's name and ``ON`` (``AFTER INSERT OR DELETE OR UPDATE OF a, b``),
    ``body`` the PL/pgSQL body of its function, and ``argument`` a literal
    passed to the function (``TG_ARGV[0]``), or None. ``replaces`` names
    triggers outside the family that this one supersedes on the table (the
    name the trigger had before it was named by content); installing it drops
    them too.

    ``deferred`` makes it a constraint trigger, ``DEFERRABLE INITIALLY
    DEFERRED``: it runs at COMMIT rather than after each statement, so an
    invariant that holds of a whole transaction's rows (a journal's debits
    equal to its credits) is checked once they are all written. Its timing
    must then be ``AFTER``, which PostgreSQL requires of a constraint trigger.

    ``statement`` makes it ``FOR EACH STATEMENT`` rather than ``FOR EACH
    ROW`` (never deferred: PostgreSQL defers row triggers only).

    ``pinned`` creates the function with its ``search_path`` fixed to
    ``pg_catalog``, the schema ``hyper setup`` installs it in, then
    ``pg_temp``: every table, function and operator its body names resolves
    there, whatever ``search_path`` the writing session has. A body that
    names a table — the journal sums its own table, a counter updates its
    parent — is pinned, or a session whose ``search_path`` names another
    schema first would check or update that schema's table instead.
    """

    table: str
    family: str
    timing: str
    body: str
    argument: str | None = None
    replaces: tuple[str, ...] = ()
    deferred: bool = False
    statement: bool = False
    pinned: bool = False
    #: The transition tables a statement trigger reads (``NEW TABLE AS x`` /
    #: ``OLD TABLE AS x``), or None.
    referencing: str | None = None

    def __post_init__(self) -> None:
        if any(tag in self.body for tag in RESERVED_TAGS):
            raise ValueError(
                f"trigger body for {self.table!r} contains a reserved dollar tag"
            )
        if not _FRAMEWORK_NAME.fullmatch(self.name):
            raise ValueError(f"trigger family {self.family!r} is not a framework one")
        if self.deferred and not self.timing.startswith("AFTER "):
            raise ValueError(
                f"deferred trigger on {self.table!r} must be AFTER, got {self.timing!r}"
            )
        if self.deferred and self.statement:
            raise ValueError(
                f"deferred trigger on {self.table!r} cannot be FOR EACH STATEMENT"
            )
        if self.referencing is not None and (
            not self.statement or not self.timing.startswith("AFTER ")
        ):
            raise ValueError(
                f"a trigger on {self.table!r} reading transition tables must be "
                "an AFTER statement trigger"
            )

    @property
    def name(self) -> str:
        """The trigger's name, which is also its function's name."""
        parts = [self.table, self.timing, self.body, self.argument or ""]
        # Only a deferred trigger adds its kind, so every name a row trigger
        # had before constraint triggers existed is unchanged.
        if self.deferred:
            parts.append("deferred")
        if self.statement:
            parts.append("statement")
        if self.pinned:
            parts.append("pinned")
        if self.referencing is not None:
            parts.append(self.referencing)
        digest = sha256_hex_truncated("\x00".join(parts).encode(), _DIGEST_LEN)
        return f"{self.family}_{digest}"

    def _call(self) -> str:
        argument = "" if self.argument is None else render_sql_literal(self.argument)
        return f"{qi(self.name)}({argument})"

    def create_sql(self) -> str:
        """Install the trigger on the existing table; a no-op when it is there.

        One statement, idempotent as text, reading the catalog before it
        creates anything, so it takes no lock on a table that already carries
        the trigger. Installing it drops the family's other triggers on the
        table in the same statement (and their functions).
        """
        name = self.name
        name_lit = render_sql_literal(name)
        table_lit = render_sql_literal(qi(self.table))
        family_lit = render_sql_literal(self.family)
        replaced = "".join(
            f" OR t.tgname = {render_sql_literal(old)}" for old in self.replaces
        )
        kind = "CONSTRAINT TRIGGER" if self.deferred else "TRIGGER"
        deferral = (
            "\n            DEFERRABLE INITIALLY DEFERRED" if self.deferred else ""
        )
        level = "STATEMENT" if self.statement else "ROW"
        referencing = (
            "" if self.referencing is None else f" REFERENCING {self.referencing}"
        )
        # Resolved when the function is created, in the schema it is created
        # in: pg_catalog first so no schema shadows a builtin, pg_temp last so
        # no temporary table shadows the one the body names.
        pin = (
            "        EXECUTE format('ALTER FUNCTION %I.%I() SET search_path = "
            "pg_catalog, %I, pg_temp', current_schema(), "
            f"{name_lit}, current_schema());\n"
            if self.pinned
            else ""
        )
        return (
            f"DO {_DDL_TAG}\n"
            "DECLARE\n"
            "    hyper_stale text;\n"
            "BEGIN\n"
            "    IF to_regprocedure(quote_ident(current_schema()) || '.' || "
            f"quote_ident({name_lit}) || '()') IS NULL THEN\n"
            f"        CREATE FUNCTION {qi(name)}() RETURNS trigger LANGUAGE plpgsql\n"
            f"        AS {_BODY_TAG}\n{self.body}{_BODY_TAG};\n"
            f"{pin}"
            "    END IF;\n"
            "    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = "
            f"{table_lit}::regclass AND tgname = {name_lit}) THEN\n"
            f"        CREATE {kind} {qi(name)} {self.timing} ON {qi(self.table)}"
            f"{deferral}{referencing}\n"
            f"            FOR EACH {level} EXECUTE FUNCTION {self._call()};\n"
            "    END IF;\n"
            "    FOR hyper_stale IN SELECT t.tgname FROM pg_trigger t\n"
            f"        WHERE t.tgrelid = {table_lit}::regclass AND NOT t.tgisinternal\n"
            f"          AND t.tgname <> {name_lit}\n"
            f"          AND (t.tgname = {family_lit}"
            f" OR left(t.tgname, {len(self.family) + 1}) = {family_lit} || '_'"
            f"{replaced})\n"
            "    LOOP\n"
            "        EXECUTE format('DROP TRIGGER %I ON %s', hyper_stale, "
            f"{table_lit});\n"
            "        EXECUTE format('DROP FUNCTION IF EXISTS %I()', hyper_stale);\n"
            "    END LOOP;\n"
            "END\n"
            f"{_DDL_TAG}"
        )


def drop_trigger_sql(table: str, name: str) -> str:
    """Remove one framework trigger — trigger and function — as one statement."""
    return (
        f"DO {_DDL_TAG}\n"
        "BEGIN\n"
        f"    DROP TRIGGER IF EXISTS {qi(name)} ON {qi(table)};\n"
        f"    DROP FUNCTION IF EXISTS {qi(name)}();\n"
        "END\n"
        f"{_DDL_TAG}"
    )


def is_framework_trigger_name(table: str, name: str) -> bool:
    """Whether a live trigger on ``table`` is one a model's Meta installs.

    Only these are ever dropped by a migration diff or the repair; any other
    trigger on the table is not the model's to manage.
    """
    return bool(_FRAMEWORK_NAME.fullmatch(name)) or (
        name == f"{table}{_LEGACY_APPEND_ONLY_SUFFIX}"
    )


RETENTION_SWEEP_SETTING = "hyper.retention_sweep"
"""The transaction-local setting the retention sweeper turns on around its
DELETE of an append-only table that declares a retention (and off again).
Never sufficient alone: the trigger lets a row go only when it is also past
the table's retention (:func:`append_only_trigger`)."""


def append_only_trigger(table: str, *, expired: str | None = None) -> TableTrigger:
    """``Meta.append_only``: UPDATE and DELETE on ``table`` raise.

    INSERT (and SELECT) are unaffected — the table stays writable for appends
    only. The refusal is ``restrict_violation`` naming the table and the
    operation.

    ``expired`` — the table also declares ``Meta.retention``, and this is the
    SQL over the ``old`` row saying it is past a rule of it
    (:func:`hyperdjango.retention.delete_passage`). A DELETE of a row passes
    only when that holds AND :data:`RETENTION_SWEEP_SETTING` is on (the
    sweeper's own transaction): whoever sets the setting, a row inside its
    window stays. Every other DELETE, and every UPDATE, is still refused.
    """
    passage = (
        "    IF TG_OP = 'DELETE' AND "
        f"current_setting('{RETENTION_SWEEP_SETTING}', true) = 'on' "
        f"AND ({expired}) THEN\n"
        "        RETURN OLD;\n"
        "    END IF;\n"
        if expired is not None
        else ""
    )
    return TableTrigger(
        table=table,
        family="hyper_append_only",
        timing="BEFORE UPDATE OR DELETE",
        replaces=(f"{table}{_LEGACY_APPEND_ONLY_SUFFIX}",),
        body=(
            "BEGIN\n"
            f"{passage}"
            "    RAISE EXCEPTION 'append-only table %: % is not permitted', "
            "TG_TABLE_NAME, TG_OP\n"
            "        USING ERRCODE = 'restrict_violation';\n"
            "END;\n"
        ),
    )


def change_token_trigger(table: str, column: str) -> TableTrigger:
    """``Meta.change_token``: every insert and update writes a fresh token.

    The token is a random UUID string written into ``column`` on every insert
    and update, including SQL and bulk writers; it takes part in the writer's
    transaction, so a rollback restores the one before. It is a freshness
    marker, not an ordered revision or a credential.
    """
    validate_identifier(table, kind="table", source="Meta.change_token", lowercase=True)
    validate_identifier(
        column, kind="column", source="Meta.change_token", lowercase=True
    )
    return TableTrigger(
        table=table,
        family="hyper_change_token",
        timing="BEFORE INSERT OR UPDATE",
        body=(
            "BEGIN\n"
            "    NEW := jsonb_populate_record(NEW, jsonb_build_object("
            "TG_ARGV[0], gen_random_uuid()::text));\n"
            "    RETURN NEW;\n"
            "END;\n"
        ),
        argument=column,
    )
