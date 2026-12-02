"""Table CHECK, EXCLUDE and UNIQUE constraints declared on models.

A model states an invariant the database must hold with ``Meta.constraints``::

    class Organization(TimestampMixin, Model):
        class Meta:
            table = "orgs"
            constraints = [
                Check("orgs_seats_nonneg", Q(seats__gte=0)),
                Check(
                    "orgs_one_outcome",
                    ~(Q(accepted_at__isnull=False) & Q(revoked_at__isnull=False)),
                ),
                Check("orgs_slug_grammar", Q(slug__regex=r"^[a-z0-9]+(-[a-z0-9]+)*$")),
            ]

The condition is a ``Q`` tree — the same lookups, transforms and ``F()``
arithmetic a ``filter()`` takes — rather than a SQL string. A string is text
spliced into DDL with nothing able to say what it touches; a ``Q`` names every
column it reads (each one checked against the model's columns here) and every
value it compares against (each one rendered by :func:`render_sql_literal`,
which writes the value exactly or refuses it by name). DDL cannot carry bind
parameters, so the values are inlined — that is why the renderer exists and why
it refuses anything whose SQL spelling it cannot state exactly.

Every column annotated with an ``enum.Enum`` also gets a CHECK of its own,
derived rather than declared (:func:`enum_check`): the column accepts the
enum's values and nothing else, so a row the ORM would fail to read back —
``'banana'`` in a status column — cannot be written by any writer at all.
So does every column whose ``Field(...)`` declares a numeric bound
(``gt``/``ge``/``lt``/``le``) or a text length (``min_length``/``max_length``)
(:func:`field_bounds_check`): the database holds the row to the same numbers
the validator does, whichever writer — a raw statement, a SQL console, another
service — put it there.

An invariant across ROWS — two lifetimes of one thing must not overlap — is an
:class:`Exclude` in the same list: ``EXCLUDE USING gist (key WITH =,
(tstzrange(...)) WITH &&)``, its range expressions spelled by
:class:`hyperdjango.ranges.TsTzRange` and its optional ``WHERE`` a ``Q``
compiled exactly as a check's condition is.

Nothing here runs on a request path: conditions are compiled when a model
class is built (so a bad declaration fails at import) and again when DDL or a
migration diff is produced.
"""

import datetime
import decimal
import enum
import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace

from hyperdjango.exprcore import (
    CombinedExpression,
    Expression,
    F,
    NegatedExpression,
    Value,
)
from hyperdjango.expressions import Q
from hyperdjango.extension_ddl import install_extension_plpgsql
from hyperdjango.immortal_compat import immortal
from hyperdjango.lookups import _get_registry_snapshots, split_lookup_key
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.ranges import TsTzRange
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.where import BindValue, WhereNode

__all__ = [
    "Check",
    "CompiledCheck",
    "CompiledExclude",
    "ConstraintDefinitionError",
    "Exclude",
    "TableConstraint",
    "Unique",
    "foreign_key_clause",
    "unique_clause",
    "BTREE_GIST",
    "add_constraint_sql",
    "add_exclude_sql",
    "exclusion_violation_sql",
    "compile_check",
    "compile_exclude",
    "derived_exclude_name",
    "acyclic_parent_check",
    "enum_check",
    "field_bounds_check",
    "render_sql_literal",
    "is_derived_check_name",
    "is_derived_exclude_name",
    "check_violation_count_sql",
    "add_check_sql",
    "add_check_not_valid_sql",
    "row_label_sql",
]

# PostgreSQL's NAMEDATALEN - 1.
_MAX_NAME_BYTES = 63

# A derived CHECK is named ``<table>_<column>_<kind>_<8 hex>``, the kind being
# ``enum`` for an enum column's member set and ``field`` for a Field's bounds:
# the digest covers the table, the column and the condition, so a change to the
# enum's members or to a declared bound is a change of NAME — which is how a
# migration diff and the additive repair see that the live constraint no longer
# describes the model.
_ENUM_KIND = "enum"
_FIELD_KIND = "field"
# An exclusion constraint a mixin derives for the table it is composed into
# (``IntervalLedgerMixin``): the digest covers the table and the whole clause,
# so a change to the ledger's key is a change of NAME: the additive repair adds
# the new one and only then drops the old (never neither on the table).
_LEDGER_KIND = "ledger"
# The CHECK a hierarchy table carries so no row names itself as its parent
# (``Meta.acyclic_parent``): the digest covers the table, the parent column and
# the condition, so a change of the key or the parent column is a change of name.
_ACYCLIC_KIND = "acyclic"
_DIGEST_LEN = 8
_DERIVED_NAME_RE = immortal(re.compile(r"_(enum|field|ledger|acyclic)_[0-9a-f]{8}\Z"))
_DERIVED_EXCLUDE_RE = immortal(re.compile(r"_ledger_[0-9a-f]{8}\Z"))

# Column types an enum's values can be checked against, by the Python type of
# those values. Any other column type — a PostgreSQL enum type, a domain, a
# custom field's own type — already constrains the column or is not one whose
# spelling of the value is known here, and gets no derived check.
_TEXT_COLUMN_RE = immortal(
    re.compile(
        r"\A(TEXT|CITEXT|VARCHAR(\(\d+\))?|CHARACTER VARYING(\(\d+\))?)\Z",
        re.IGNORECASE,
    )
)
_INT_COLUMN_RE = immortal(
    re.compile(r"\A(SMALLINT|INTEGER|INT|BIGINT|INT2|INT4|INT8)\Z", re.IGNORECASE)
)
# Exact numeric columns — integers and NUMERIC — compare a bound the way the
# validator's Python comparison does, for every value they can hold.
_EXACT_NUMERIC_COLUMN_RE = immortal(
    re.compile(
        r"\A(SMALLINT|INTEGER|INT|BIGINT|INT2|INT4|INT8"
        r"|NUMERIC(\(\d+(\s*,\s*\d+)?\))?|DECIMAL(\(\d+(\s*,\s*\d+)?\))?)\Z",
        re.IGNORECASE,
    )
)
# Floating columns hold NaN, which PostgreSQL orders ABOVE every number while a
# Python comparison with NaN is always false: the validator's `value > le` lets
# a NaN through and a CHECK `col <= le` refuses it. The lower bounds agree
# (both let NaN through), the upper bounds agree only when the field refuses
# NaN in the first place (`allow_inf_nan=False`).
_FLOAT_COLUMN_RE = immortal(
    re.compile(r"\A(REAL|FLOAT4|FLOAT8|DOUBLE PRECISION|FLOAT)\Z", re.IGNORECASE)
)

_ARITHMETIC_OPERATORS = frozenset({"+", "-", "*", "/", "%"})
_CONNECTORS = frozenset({"AND", "OR"})

# The dollar-quote tag of the guarded ADD CONSTRAINT block; a condition that
# contains it would end the block early and is refused.
_DO_TAG = "$hyper_check$"


class ConstraintDefinitionError(ValueError):
    """A declared constraint that cannot be turned into DDL exactly as written."""


@dataclass(frozen=True, slots=True)
class Check:
    """A CHECK constraint on the model's table.

    ``name`` is the constraint's name in the database, used exactly as given —
    it is what an ``IntegrityError`` names when a write violates it — so it
    must be a bare identifier of at most 63 bytes. ``condition`` is a ``Q``
    over the model's own columns. ``validate=False`` adds the constraint to an
    existing table ``NOT VALID``: new writes are checked, rows already there
    are not. That is a decision, so it is only ever made by declaring it; the
    default refuses to add a constraint that existing rows violate.

    The migration differ matches a declared check by name, as it matches
    ``Meta.indexes``: changing a condition means giving the constraint a new
    name, so the old one is dropped and the new one added.
    """

    name: str
    condition: Q
    validate: bool = True

    def __post_init__(self) -> None:
        validate_identifier(self.name, kind="constraint", source="Check")
        if not isinstance(self.condition, Q):
            raise ConstraintDefinitionError(
                f"Check {self.name!r}: condition must be a Q, got "
                f"{type(self.condition).__name__}"
            )
        if not self.condition.children:
            raise ConstraintDefinitionError(
                f"Check {self.name!r}: condition is an empty Q"
            )


@dataclass(frozen=True, slots=True)
class Unique:
    """A UNIQUE constraint over ``fields``, with its NULL rule stated.

    ``Unique(("owner_id", "code"))`` is the constraint a
    ``Meta.unique_together`` entry declares. ``nulls_distinct=False`` makes it
    ``UNIQUE NULLS NOT DISTINCT`` (PostgreSQL 15+): a NULL in the key counts as
    a value like any other, so two rows ``(NULL, 'x')`` collide instead of both
    being admitted. That is the key a "one row per owner, where no owner is
    also an owner" invariant needs — without it the NULL owner's rows are
    never unique at all.

    The constraint takes PostgreSQL's own name (``<table>_<cols>_key``) like
    every other UNIQUE the framework writes, so a key is identified by its
    columns; a table declares each column set once. ``INSERT ... ON CONFLICT
    (fields)`` and ``bulk_create(unique_fields=...)`` infer it by those columns,
    and ``get_or_create`` counts it as covering a lookup that passes ``None``
    for one of its columns only when ``nulls_distinct=False``.
    """

    fields: tuple[str, ...]
    nulls_distinct: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.fields, str) or not isinstance(self.fields, tuple):
            raise ConstraintDefinitionError(
                f"Unique(fields=...) is a tuple of column names, got "
                f"{type(self.fields).__name__}: {self.fields!r}"
            )
        if not self.fields:
            raise ConstraintDefinitionError("Unique(fields=()) names no column")
        for name in self.fields:
            if not isinstance(name, str):
                raise ConstraintDefinitionError(
                    f"Unique(fields={self.fields!r}): {name!r} is not a column name"
                )
            validate_identifier(name, kind="column", source="Unique")
        if len(set(self.fields)) != len(self.fields):
            raise ConstraintDefinitionError(
                f"Unique(fields={self.fields!r}) names a column twice"
            )
        if not isinstance(self.nulls_distinct, bool):
            raise ConstraintDefinitionError(
                f"Unique(fields={self.fields!r}): nulls_distinct is a bool, got "
                f"{self.nulls_distinct!r}"
            )


def unique_clause(columns: Sequence[str], nulls_distinct: bool = True) -> str:
    """The table-constraint body of a UNIQUE over ``columns``:
    ``UNIQUE ("a", "b")`` or ``UNIQUE NULLS NOT DISTINCT ("a", "b")``. The one
    spelling every producer (``hyper setup``, ``makemigrations``, the schema
    repair) writes, so what each emits is what the catalogue reads back."""
    nulls = "" if nulls_distinct else "NULLS NOT DISTINCT "
    return f"UNIQUE {nulls}({', '.join(qi(c) for c in columns)})"


_NULLIFYING_ACTIONS = frozenset({"SET NULL", "SET DEFAULT"})


def foreign_key_clause(
    columns: Sequence[str],
    target_table: str,
    target_columns: Sequence[str],
    on_delete: str | None = None,
    nullified: Sequence[str] = (),
) -> str:
    """The table-constraint body of a FOREIGN KEY: ``FOREIGN KEY ("a", "b")
    REFERENCES "t" ("x", "y") ON DELETE …``. The one spelling every producer
    (``hyper setup``, ``makemigrations``, a cycle-broken CREATE TABLE, the
    schema repair) writes.

    ``nullified`` names the columns a ``SET NULL`` / ``SET DEFAULT`` action
    writes — PostgreSQL 15's column list — when not all of them: a
    tenant-scoped key ``(tenant_id, team_id)`` nulls ``team_id`` alone, since
    nulling the row's organization would break its NOT NULL.
    """
    action = ""
    if on_delete:
        action = f" ON DELETE {on_delete}"
        if nullified and " ".join(on_delete.upper().split()) in _NULLIFYING_ACTIONS:
            action += f" ({', '.join(qi(c) for c in nullified)})"
    return (
        f"FOREIGN KEY ({', '.join(qi(c) for c in columns)}) REFERENCES "
        f"{qi(target_table)} ({', '.join(qi(c) for c in target_columns)}){action}"
    )


@dataclass(frozen=True, slots=True)
class CompiledCheck:
    """A CHECK constraint as its table's DDL states it."""

    table: str
    name: str
    condition_sql: str
    validate: bool = True
    derived: bool = False

    def clause(self) -> str:
        """The table-constraint clause a CREATE TABLE carries."""
        return f"CONSTRAINT {qi(self.name)} CHECK ({self.condition_sql})"


def render_sql_literal(value: BindValue) -> str:
    """The SQL literal that means exactly ``value``, or a refusal naming it.

    DDL takes no bind parameters, so a CHECK's values are written into its
    text. Each accepted type has one exact spelling; everything else raises
    :class:`ConstraintDefinitionError` rather than being approximated
    (``str()`` of an arbitrary object is not a SQL value). A negative number is
    parenthesised so that following a ``-`` operator it cannot become the
    ``--`` that starts a comment.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, enum.Enum):
        return render_sql_literal(value.value)
    if isinstance(value, int):
        return f"({value})" if value < 0 else str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ConstraintDefinitionError(
                f"non-finite float {value!r} has no exact numeric literal in a CHECK"
            )
        text = repr(value)
        return f"({text})" if value < 0 or text.startswith("-") else text
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            raise ConstraintDefinitionError(
                f"non-finite Decimal {value!r} has no exact numeric literal in a CHECK"
            )
        text = str(value)
        return f"({text})" if value.is_signed() else text
    if isinstance(value, str):
        return _string_literal(value)
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConstraintDefinitionError(
                f"naive datetime {value!r} names no instant; give it a timezone"
            )
        return f"{_string_literal(value.isoformat())}::timestamptz"
    if isinstance(value, datetime.date):
        return f"{_string_literal(value.isoformat())}::date"
    if isinstance(value, datetime.timedelta):
        # Whole seconds and microseconds, never days: a day of an interval
        # is a calendar day, which a session's time zone stretches across a
        # DST change; a timedelta's day is always 86,400 seconds.
        seconds, micros = divmod(value // datetime.timedelta(microseconds=1), 10**6)
        return f"(interval '{seconds} seconds {micros} microseconds')"
    if isinstance(value, uuid.UUID):
        return f"{_string_literal(str(value))}::uuid"
    if isinstance(value, (list, tuple)):
        if not value or all(item is None for item in value):
            raise ConstraintDefinitionError(
                "an empty or all-NULL list has no element type for an ARRAY literal"
            )
        return "ARRAY[" + ", ".join(render_sql_literal(item) for item in value) + "]"
    raise ConstraintDefinitionError(
        f"a {type(value).__name__} value has no exact SQL literal for a CHECK: {value!r}"
    )


def _string_literal(text: str) -> str:
    """A string literal that reads back as ``text`` under any server setting.

    A NUL cannot be stored in PostgreSQL text at all and is refused. Text with
    a backslash is written as an escape string (``E'...'``), whose meaning does
    not depend on ``standard_conforming_strings``; everything else is a plain
    quoted literal with ``'`` doubled.
    """
    if "\x00" in text:
        raise ConstraintDefinitionError(
            f"string {text!r} contains NUL, which PostgreSQL text cannot hold"
        )
    quoted = text.replace("'", "''")
    if "\\" in text:
        return "E'" + quoted.replace("\\", "\\\\") + "'"
    return "'" + quoted + "'"


def _refuse(where: str, message: str) -> ConstraintDefinitionError:
    return ConstraintDefinitionError(f"{where}: {message}")


def _check_expression(expr: Expression, columns: frozenset[str], where: str) -> None:
    """Refuse an ``F()`` expression a CHECK cannot hold.

    Column references must be the table's own columns (a CHECK sees one row of
    one table); values must be ones the literal renderer writes; the operators
    are the arithmetic ones ``Expression`` builds. Aggregates, subqueries and
    anything else are refused.
    """
    if isinstance(expr, F):
        if expr.name not in columns:
            raise _refuse(where, f"F({expr.name!r}) is not a column of the table")
        return
    if isinstance(expr, Value):
        render_sql_literal(expr.value)
        return
    if isinstance(expr, CombinedExpression):
        if expr.operator not in _ARITHMETIC_OPERATORS:
            raise _refuse(where, f"operator {expr.operator!r} is not allowed")
        _check_expression(expr.lhs, columns, where)
        _check_expression(expr.rhs, columns, where)
        return
    if isinstance(expr, NegatedExpression):
        _check_expression(expr.expression, columns, where)
        return
    raise _refuse(where, f"a {type(expr).__name__} expression cannot appear in a CHECK")


def _check_q(q: Q, columns: frozenset[str], where: str) -> None:
    """Walk a condition and refuse anything a single-row CHECK cannot state."""
    if q.connector not in _CONNECTORS:
        raise _refuse(where, f"connector {q.connector!r} has no SQL spelling")
    if not q.children:
        raise _refuse(where, "empty Q")
    lookups, _ = _get_registry_snapshots()
    for child in q.children:
        if isinstance(child, Q):
            _check_q(child, columns, where)
            continue
        key, value = child
        parts = split_lookup_key(key)
        if len(parts.column_path) != 1:
            raise _refuse(
                where, f"{key!r} spans a relation; a CHECK sees only its own row"
            )
        column = parts.column_path[0]
        if column not in columns:
            raise _refuse(where, f"{key!r}: {column!r} is not a column of the table")
        if lookups[parts.lookup].value_dependent:
            raise _refuse(where, f"lookup {parts.lookup!r} cannot appear in a CHECK")
        if isinstance(value, Expression):
            _check_expression(value, columns, where)
        elif parts.lookup == "in" and not isinstance(
            value, (list, tuple, set, frozenset)
        ):
            raise _refuse(
                where, f"{key!r} needs a list of values, not a {type(value).__name__}"
            )


def _render_node(node: WhereNode, where: str) -> str:
    """A WHERE tree as SQL with every bind value written as its literal."""
    if node.template:
        pieces = node.template.split("{}")
        if len(pieces) - 1 != len(node.bind_values):
            raise _refuse(where, f"cannot place values into {node.template!r}")
        sql = pieces[0] + "".join(
            render_sql_literal(value) + piece
            for value, piece in zip(node.bind_values, pieces[1:], strict=True)
        )
    else:
        parts = [_render_node(child, where) for child in node.children]
        if not parts:
            raise _refuse(where, "condition compiles to nothing")
        if node.connector not in _CONNECTORS:
            raise _refuse(where, f"connector {node.connector!r} has no SQL spelling")
        sql = (
            parts[0]
            if len(parts) == 1
            else "(" + f") {node.connector} (".join(parts) + ")"
        )
    if node.negated:
        sql = f"NOT ({sql})"
    return sql


def compile_condition(
    condition: Q,
    columns: frozenset[str],
    where: str,
    table_alias: str | None = None,
) -> str:
    """The SQL of a CHECK condition over ``columns``, values inlined.

    ``table_alias`` qualifies every column with that name — a trigger body
    states the condition over its ``new`` or ``old`` row this way; a CHECK
    leaves it bare.
    """
    _check_q(condition, columns, where)
    sql = _render_node(condition.to_node(table_alias), where)
    if _DO_TAG in sql:
        raise _refuse(where, f"condition contains the reserved text {_DO_TAG!r}")
    return sql


def compile_check(check: Check, table: str, columns: frozenset[str]) -> CompiledCheck:
    """A declared :class:`Check` on ``table`` as its DDL states it."""
    where = f"Check {check.name!r} on {table!r}"
    return CompiledCheck(
        table=table,
        name=check.name,
        condition_sql=compile_condition(check.condition, columns, where),
        validate=check.validate,
    )


def _derived_name(table: str, column: str, condition_sql: str, kind: str) -> str:
    digest = sha256_hex_truncated(
        f"{table}\x00{column}\x00{condition_sql}".encode(), _DIGEST_LEN
    )
    suffix = f"_{kind}_{digest}"
    stem = f"{table}_{column}"
    room = _MAX_NAME_BYTES - len(suffix)
    return stem[:room] + suffix


def is_derived_check_name(name: str) -> bool:
    """Whether a live constraint name has the shape of a derived constraint — an
    enum column's member set, a Field's declared bounds, the interval exclusion
    a ledger mixin derives for its table, or a hierarchy's no-self-parent
    check."""
    return _DERIVED_NAME_RE.search(name) is not None


def is_derived_exclude_name(name: str) -> bool:
    """Whether a live constraint name has the shape of the exclusion a ledger
    mixin derives for its table (:func:`derived_exclude_name`)."""
    return _DERIVED_EXCLUDE_RE.search(name) is not None


def acyclic_parent_check(table: str, parent: str, key: str) -> CompiledCheck:
    """The CHECK that no row of a hierarchy table is its own parent.

    ``parent`` names the row's parent by ``key`` (the primary key, or another
    unique column). A NULL parent — a root — passes, as a NULL passes every
    CHECK. The longer cycles one row cannot see are refused by the hierarchy
    guard trigger (:mod:`hyperdjango.hierarchy`); this constraint is the part
    of that invariant the table can state declaratively, and it holds even
    where triggers do not fire.
    """
    condition_sql = f"{qi(parent)} <> {qi(key)}"
    return CompiledCheck(
        table=table,
        name=_derived_name(table, parent, condition_sql, _ACYCLIC_KIND),
        condition_sql=condition_sql,
        derived=True,
    )


def enum_check(
    table: str, column: str, enum_cls: type[enum.Enum], column_type: str
) -> CompiledCheck | None:
    """The CHECK that holds ``column`` to the values of ``enum_cls``, or None.

    The accepted values are written as the column stores them: a str-valued
    enum on a text column as strings, an int-valued enum on an integer column
    as integers. An int-valued enum on a text column is refused: a member is
    read back by calling the enum on the stored value, and the text ``'20'``
    names no member of an int-valued enum, so such a column holds rows that
    can be written and never read. No check is derived for a ``Flag`` (any combination
    of members is a value), for an enum with no members, or for a column of
    any other type. A value that cannot be spelled in the column's type is
    refused by name. The values are sorted, so the order members are declared
    in does not change the constraint. A NULL passes a CHECK, so a nullable
    column's NULL is governed by its own NOT NULL, not by this constraint.
    """
    if issubclass(enum_cls, enum.Flag):
        return None
    values = [member.value for member in enum_cls]
    if not values:
        return None
    where = f"enum CHECK for {table}.{column} ({enum_cls.__name__})"
    if _TEXT_COLUMN_RE.match(column_type.strip()):
        accepted: list[str] = []
        for value in values:
            if isinstance(value, str):
                accepted.append(value)
            else:
                raise _refuse(
                    where,
                    f"value {value!r} is not text, and a {column_type} column "
                    "would read it back as text its enum does not accept",
                )
        condition = Q(**{f"{column}__in": sorted(set(accepted))})
    elif _INT_COLUMN_RE.match(column_type.strip()):
        numbers: list[int] = []
        for value in values:
            if not isinstance(value, int) or isinstance(value, bool):
                raise _refuse(
                    where, f"value {value!r} cannot be stored in a {column_type} column"
                )
            numbers.append(value)
        condition = Q(**{f"{column}__in": sorted(set(numbers))})
    else:
        return None
    condition_sql = compile_condition(condition, frozenset({column}), where)
    return CompiledCheck(
        table=table,
        name=_derived_name(table, column, condition_sql, _ENUM_KIND),
        condition_sql=condition_sql,
        derived=True,
    )


def _bound_literal_ok(value: object) -> bool:
    """Whether a declared bound is a number a CHECK can compare against."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, decimal.Decimal):
        return value.is_finite()
    return False


def field_bounds_check(
    table: str,
    column: str,
    column_type: str,
    *,
    is_text: bool,
    gt: object,
    ge: object,
    lt: object,
    le: object,
    min_length: int | None,
    max_length: int | None,
    allow_inf_nan: bool,
) -> CompiledCheck | None:
    """The CHECK that holds ``column`` to its ``Field(...)`` bounds, or None.

    The bounds are the ones the field's validator enforces
    (``hyperdjango.validation.core.model.fold_constraints``), so a value the
    validator refuses is refused by the table too — by a raw statement, a SQL
    console or another service that never runs the validator.

    Numeric bounds are derived on an integer or NUMERIC column, and on a
    floating column except where NaN makes the two disagree (see
    ``_FLOAT_COLUMN_RE``). Length bounds are derived on a text column of a
    ``str`` field as ``LENGTH(col)``, which counts characters exactly as
    ``len()`` does. A bound whose value is not a finite number is left to the
    validator. A NULL passes a CHECK, so a nullable column's NULL is its own
    NOT NULL's business. None when nothing applies.
    """
    kind = column_type.strip()
    lookups: dict[str, object] = {}
    exact = _EXACT_NUMERIC_COLUMN_RE.match(kind) is not None
    floating = _FLOAT_COLUMN_RE.match(kind) is not None
    if exact or floating:
        for lookup, bound in (("gt", gt), ("gte", ge)):
            if bound is not None and _bound_literal_ok(bound):
                lookups[f"{column}__{lookup}"] = bound
        if exact or not allow_inf_nan:
            for lookup, bound in (("lt", lt), ("lte", le)):
                if bound is not None and _bound_literal_ok(bound):
                    lookups[f"{column}__{lookup}"] = bound
    elif is_text and _TEXT_COLUMN_RE.match(kind):
        if min_length is not None and min_length > 0:
            lookups[f"{column}__length__gte"] = min_length
        if max_length is not None:
            lookups[f"{column}__length__lte"] = max_length
    if not lookups:
        return None
    where = f"Field bounds CHECK for {table}.{column}"
    condition_sql = compile_condition(Q(**lookups), frozenset({column}), where)
    return CompiledCheck(
        table=table,
        name=_derived_name(table, column, condition_sql, _FIELD_KIND),
        condition_sql=condition_sql,
        derived=True,
    )


def check_violation_count_sql(check: CompiledCheck) -> str:
    """How many existing rows the check would refuse (a NULL result passes)."""
    return (
        f"SELECT count(*) FROM {qi(check.table)} WHERE ({check.condition_sql}) IS FALSE"
    )


def add_check_not_valid_sql(check: CompiledCheck) -> str:
    """Add ``check`` without examining the rows already there.

    New writes are held to it from the moment it commits; the rows it would
    refuse are left for a ``VALIDATE CONSTRAINT`` to examine (or to refuse by
    name). A brief lock and no table scan.
    """
    return (
        f"ALTER TABLE {qi(check.table)} ADD CONSTRAINT {qi(check.name)} "
        f"CHECK ({check.condition_sql}) NOT VALID;"
    )


def row_label_sql(pk_columns: list[str]) -> str:
    """The SQL naming one row by its primary key, ``(3)`` or ``(7, 2)``.

    A refusal over existing rows names some of them this way, so an operator
    can find them; a table without a primary key names rows by ``ctid``.
    """
    if not pk_columns:
        return "ctid::text"
    labels = ", ".join(f"{qi(column)}::text" for column in pk_columns)
    return f"'(' || concat_ws(', ', {labels}) || ')'"


def add_check_sql(check: CompiledCheck) -> str:
    """Add ``check`` to its existing table, refusing loudly over violating rows.

    A validated check is added inside one block that first counts the rows it
    would refuse and, if there are any, raises naming the constraint, the
    table and that count — PostgreSQL's own refusal names neither the count
    nor any way to find the rows. ``#variable_conflict use_column`` keeps a
    column that happens to share the block's variable name a column. A check
    declared ``validate=False`` is added ``NOT VALID``: new writes are held to
    it, existing rows are not examined.
    """
    table = qi(check.table)
    name = qi(check.name)
    if not check.validate:
        return add_check_not_valid_sql(check)
    return (
        f"DO {_DO_TAG}\n"
        "#variable_conflict use_column\n"
        "DECLARE hyper_violating bigint;\n"
        "BEGIN\n"
        f"    {check_violation_count_sql(check)} INTO hyper_violating;\n"
        "    IF hyper_violating > 0 THEN\n"
        "        RAISE EXCEPTION 'check constraint % cannot be added to table %: "
        "% existing row(s) violate it', "
        f"{render_sql_literal(check.name)}, {render_sql_literal(check.table)}, "
        "hyper_violating USING ERRCODE = 'check_violation';\n"
        "    END IF;\n"
        f"    ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check.condition_sql});\n"
        "END\n"
        f"{_DO_TAG};"
    )


# ── Exclusion constraints ────────────────────────────────────────────────────

# The index methods an exclusion constraint is built on here. GiST is the one
# that indexes ranges and, through btree_gist, scalars — which a lifetime keyed
# by an id or a name needs both of.
_EXCLUDE_METHODS = frozenset({"gist"})
# The operators an element may be compared WITH. Written into the DDL, so a
# fixed allowlist: ``=`` for the key, ``&&`` for ranges that may not overlap,
# ``<>`` for "these must differ".
_EXCLUDE_OPERATORS = frozenset({"=", "&&", "<>"})
#: The extension that gives GiST its operator classes for plain scalar columns
#: (integers, text, timestamps). A range element needs nothing extra.
BTREE_GIST = "btree_gist"


@dataclass(frozen=True, slots=True)
class Exclude:
    """An exclusion constraint on the model's table.

    No two rows may match on every element at once: a row is refused when an
    existing row compares true to it under each element's operator. The shape
    this exists for is a lifetime that must not overlap another of the same
    thing::

        Exclude(
            "subs_one_period",
            expressions=[
                ("org_id", "="),
                (TsTzRange("starts_at", "ends_at"), "&&"),
            ],
            condition=Q(kind="period"),
        )

    ``expressions`` pairs a column name or a :class:`~hyperdjango.ranges.TsTzRange`
    with its operator (``=``, ``&&`` or ``<>``). ``condition`` is an optional
    ``Q`` over the table's columns — the constraint then holds only among rows
    that satisfy it (``EXCLUDE ... WHERE (...)``). ``using`` is the index
    method: GiST, which is what indexes a range. A scalar column compared with
    ``=`` needs the ``btree_gist`` extension, which ``hyper setup`` and the
    generated DDL create when a table carries such a constraint.

    Matched by name in a migration diff, like :class:`Check`; adding one to a
    table whose rows already overlap is refused, naming the overlapping rows.

    ``name=None`` asks for a derived name, ``<table>_interval_ledger_<8 hex>``
    over the table and the constraint's body. That is what a mixin declares,
    since the table a mixin's constraint lands on is not known where the mixin
    is written; a changed declaration is then a new name, and the additive
    repair drops the stale one once the new one is on — refused over rows
    that violate it, the old one stays, so the table is never without one.
    """

    name: str | None
    using: str = "gist"
    expressions: Sequence[tuple[str | TsTzRange, str]] = ()
    condition: Q | None = None

    def __post_init__(self) -> None:
        if self.name is not None:
            validate_identifier(self.name, kind="constraint", source="Exclude")
        if self.using not in _EXCLUDE_METHODS:
            raise ConstraintDefinitionError(
                f"Exclude {self.name!r}: index method {self.using!r} is not one "
                f"of {sorted(_EXCLUDE_METHODS)}"
            )
        if not self.expressions:
            raise ConstraintDefinitionError(
                f"Exclude {self.name!r}: expressions names no element"
            )
        for element in self.expressions:
            if not (isinstance(element, tuple) and len(element) == 2):
                raise ConstraintDefinitionError(
                    f"Exclude {self.name!r}: each element is (column or "
                    f"TsTzRange, operator), got {element!r}"
                )
            target, operator = element
            if operator not in _EXCLUDE_OPERATORS:
                raise ConstraintDefinitionError(
                    f"Exclude {self.name!r}: operator {operator!r} is not one of "
                    f"{sorted(_EXCLUDE_OPERATORS)}"
                )
            if isinstance(target, str):
                validate_identifier(target, kind="column", source="Exclude")
            elif not isinstance(target, TsTzRange):
                raise ConstraintDefinitionError(
                    f"Exclude {self.name!r}: element {target!r} is neither a "
                    f"column name nor a TsTzRange"
                )
        if self.condition is not None and not isinstance(self.condition, Q):
            raise ConstraintDefinitionError(
                f"Exclude {self.name!r}: condition must be a Q, got "
                f"{type(self.condition).__name__}"
            )


@dataclass(frozen=True, slots=True)
class CompiledExclude:
    """An exclusion constraint as its table's DDL states it.

    ``elements`` are ``(sql, operator)`` pairs, each SQL either a quoted column
    or a parenthesised range expression. ``row_label_sql`` renders a row's
    primary key as text, so a refusal to add the constraint over existing rows
    can name them. ``extensions`` are the ones the constraint needs installed.
    """

    table: str
    name: str
    using: str
    elements: tuple[tuple[str, str], ...]
    condition_sql: str | None
    row_label_sql: str
    extensions: tuple[str, ...] = ()
    derived: bool = False
    # An exclusion constraint cannot be added NOT VALID; the attribute is here
    # so the migration layer reads a check and an exclusion the same way.
    validate: bool = True

    def body(self) -> str:
        """``EXCLUDE USING ... (...) [WHERE (...)]`` — the part after the name."""
        elements = ", ".join(f"{sql} WITH {op}" for sql, op in self.elements)
        where = f" WHERE ({self.condition_sql})" if self.condition_sql else ""
        return f"EXCLUDE USING {self.using} ({elements}){where}"

    def clause(self) -> str:
        """The table-constraint clause a CREATE TABLE carries."""
        return f"CONSTRAINT {qi(self.name)} {self.body()}"


#: Either kind of table constraint ``Meta.constraints`` declares.
TableConstraint = Check | Exclude


def compile_exclude(
    exclude: Exclude,
    table: str,
    columns: frozenset[str],
    pk_columns: tuple[str, ...],
) -> CompiledExclude:
    """A declared :class:`Exclude` on ``table`` as its DDL states it.

    Every column an element or the condition reads must be the table's own.
    ``pk_columns`` name the rows a refused ADD reports.
    """
    where = f"Exclude {exclude.name!r} on {table!r}"
    elements: list[tuple[str, str]] = []
    needs_btree_gist = False
    for target, operator in exclude.expressions:
        if isinstance(target, TsTzRange):
            for column in target.columns:
                if column not in columns:
                    raise _refuse(where, f"{column!r} is not a column of the table")
            elements.append((f"({target.sql()})", operator))
        else:
            if target not in columns:
                raise _refuse(where, f"{target!r} is not a column of the table")
            elements.append((qi(target), operator))
            needs_btree_gist = True
    condition_sql = (
        compile_condition(exclude.condition, columns, where)
        if exclude.condition is not None
        else None
    )
    compiled = CompiledExclude(
        table=table,
        name=exclude.name or "",
        using=exclude.using,
        elements=tuple(elements),
        condition_sql=condition_sql,
        row_label_sql=row_label_sql([c for c in pk_columns if c in columns]),
        extensions=(BTREE_GIST,) if needs_btree_gist else (),
        derived=exclude.name is None,
    )
    if exclude.name is None:
        return replace(compiled, name=derived_exclude_name(table, compiled.body()))
    return compiled


def derived_exclude_name(table: str, body_sql: str) -> str:
    """The name of an exclusion constraint derived for ``table``.

    ``<table>_interval_ledger_<8 hex>``, the digest over the table and the
    constraint's body: the same declaration on the same table is always the
    same name, and a changed key is a new one.
    """
    return _derived_name(table, "interval", body_sql, _LEDGER_KIND)


def exclusion_violation_sql(exclude: CompiledExclude) -> str:
    """The pairs of existing rows ``exclude`` would refuse, and how many.

    One row: ``hyper_pairs`` (the count) and ``hyper_examples`` (up to five
    pairs, each row named by its primary key). A pair is two distinct rows
    that compare true on every element — exactly what the constraint forbids;
    a NULL compares true to nothing here, as in the constraint.
    """
    where = f" WHERE ({exclude.condition_sql})" if exclude.condition_sql else ""
    picked = ", ".join(
        f"{sql} AS hyper_e{i}" for i, (sql, _op) in enumerate(exclude.elements)
    )
    side = (
        f"(SELECT ctid AS hyper_ctid, {exclude.row_label_sql} AS hyper_row, "
        f"{picked} FROM {qi(exclude.table)}{where})"
    )
    matches = " AND ".join(
        f"a.hyper_e{i} {op} b.hyper_e{i}"
        for i, (_sql, op) in enumerate(exclude.elements)
    )
    return (
        "SELECT count(*) AS hyper_pairs, "
        "string_agg(pair, ', ') FILTER (WHERE rn <= 5) AS hyper_examples "
        "FROM (SELECT a.hyper_row || ' and ' || b.hyper_row AS pair, "
        "row_number() OVER () AS rn "
        f"FROM {side} a JOIN {side} b "
        f"ON a.hyper_ctid < b.hyper_ctid AND {matches}) hyper_overlaps"
    )


def add_exclude_sql(exclude: CompiledExclude) -> str:
    """Add ``exclude`` to its existing table, refusing loudly over violating rows.

    One block: install the extensions it needs, find the pairs of rows it would
    refuse and, if there are any, raise naming the constraint, the table, the
    count and up to five of the pairs by primary key — PostgreSQL's own refusal
    names one pair's values and nothing else. Otherwise add it. The extensions
    go into the search path's last schema, where every session of a shared
    database sees them (see :mod:`hyperdjango.extension_ddl`).
    """
    installs = "".join(
        f"    {install_extension_plpgsql(ext)}\n" for ext in exclude.extensions
    )
    return (
        f"DO {_DO_TAG}\n"
        "#variable_conflict use_column\n"
        "DECLARE hyper_violating bigint; hyper_examples text;\n"
        "BEGIN\n"
        f"{installs}"
        "    SELECT hyper_pairs, hyper_examples INTO hyper_violating, hyper_examples "
        f"FROM ({exclusion_violation_sql(exclude)}) hyper_found;\n"
        "    IF hyper_violating > 0 THEN\n"
        "        RAISE EXCEPTION 'exclusion constraint % cannot be added to table %: "
        "% pair(s) of existing rows violate it, e.g. %', "
        f"{render_sql_literal(exclude.name)}, {render_sql_literal(exclude.table)}, "
        "hyper_violating, hyper_examples USING ERRCODE = 'exclusion_violation';\n"
        "    END IF;\n"
        f"    ALTER TABLE {qi(exclude.table)} ADD CONSTRAINT {qi(exclude.name)} "
        f"{exclude.body()};\n"
        "END\n"
        f"{_DO_TAG};"
    )


def add_constraint_sql(constraint: CompiledCheck | CompiledExclude) -> str:
    """The statement that adds either kind of compiled table constraint."""
    if isinstance(constraint, CompiledExclude):
        return add_exclude_sql(constraint)
    return add_check_sql(constraint)
