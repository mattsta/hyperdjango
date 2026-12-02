"""The expression classes the filter compiler has to recognise.

``lookups`` compiles a filter key and value into a ``WhereNode``, and to do
that it has to know whether the value it was handed is an expression —
``F("views") + 1`` inlines into the SQL, a ``Subquery`` becomes
``col IN (SELECT ...)``, anything else is a bind parameter. ``expressions``
builds those expression objects out of the lookup registry, so the two
modules each need something from the other and the recognition used to be
done through an import inside the compile functions, on every filter that
missed the compiled-SQL cache.

The recognition needs only the base class and the two concrete shapes it
distinguishes, and none of those needs the lookup registry. They live here,
below both: ``lookups`` names them at the top of the module, ``expressions``
imports them and builds the rest of the algebra on top, and the cycle is
gone rather than deferred. ``hyperdjango.expressions`` re-exports every name
in this module, so application code keeps importing from there.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hyperdjango.immortal import object_setattr
from hyperdjango.pgtypes import literal_pg_type, operand_pg_type
from hyperdjango.sqlident import qi, validate_column_path, validate_type

if TYPE_CHECKING:
    from hyperdjango.lookups import LookupKeyParts


class Expression:
    """Base class for SQL expressions."""

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        """Generate SQL string and parameter list."""
        raise NotImplementedError("Subclass must implement this method")

    def as_typed_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        """``as_sql`` for a place where nothing beside it types a literal.

        A bound parameter reaches the server untyped and takes its type from
        what stands beside it. Compared with a column, or inlined into a CHECK
        as a literal, it has one; as a SELECT item, a CASE branch, a COALESCE
        argument or an aggregate's operand it has none and is read as text. The
        expressions that put their parts in such a place render them through
        this, which casts every literal it reaches to its own type (see
        ``Value``); an expression holding no literal renders as ``as_sql``.
        """
        return self.as_sql(param_offset)

    def as_operand_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        """``as_sql`` for an expression whose literals stand beside a column.

        The right-hand side of a query's comparison (``price__gt=F("min_price")
        + 1.5``) and a literal operand of arithmetic over a column. Untyped, the
        server infers such a literal's type from the column, and the inference
        fails: ``1.5`` beside an integer column is read as an integer and
        refused, and ``$1`` beside a date matches several operators and is
        refused as ambiguous. A literal here is cast as an operand
        (``pgtypes.operand_pg_type``). The CHECK compiler, which writes
        literals into DDL text, never asks for this.
        """
        return self.as_sql(param_offset)

    @property
    def default_alias(self) -> str:
        """Default column alias when used without explicit name."""
        raise NotImplementedError("Subclass must implement this method")

    @property
    def contains_aggregate(self) -> bool:
        """True if this expression contains an aggregate function."""
        return False

    def read_tables(self) -> list[str] | None:
        """Tables this expression's subqueries read; None when unknown.

        An expression that embeds a query (``Subquery``, ``Exists``) reads that
        query's tables, and one that nests other expressions reads theirs. The
        query-result cache versions a cached result by every table its query
        reads, so an annotation's subquery tables are part of its key.
        """
        return []

    def qualify(self, scope: ColumnScope) -> Expression:
        """This expression with every column it names bound to its table.

        An expression renders the column names it was given as bare
        identifiers, which is right while the statement has one table. Beside
        a joined table a bare ``id`` is ambiguous, and a name only the joined
        table has silently reads the joined table's column. ``scope`` maps a
        column path to the reference the statement means — the base table's
        column, or the joined alias's for a path that traverses. An
        expression that names no column is its own qualified form.
        """
        return self

    def column_paths(self) -> list[str]:
        """The column paths this expression names (a traversal needs its join)."""
        return []

    def __add__(self, other):
        return CombinedExpression(self, "+", _wrap(other))

    def __radd__(self, other):
        return CombinedExpression(_wrap(other), "+", self)

    def __sub__(self, other):
        return CombinedExpression(self, "-", _wrap(other))

    def __rsub__(self, other):
        return CombinedExpression(_wrap(other), "-", self)

    def __mul__(self, other):
        return CombinedExpression(self, "*", _wrap(other))

    def __rmul__(self, other):
        return CombinedExpression(_wrap(other), "*", self)

    def __truediv__(self, other):
        return CombinedExpression(self, "/", _wrap(other))

    def __rtruediv__(self, other):
        return CombinedExpression(_wrap(other), "/", self)

    def __mod__(self, other):
        return CombinedExpression(self, "%", _wrap(other))

    def __neg__(self):
        return NegatedExpression(self)


def _wrap(val: Any) -> Expression:
    """Wrap a raw Python value as a Value expression."""
    if isinstance(val, Expression):
        return val
    return Value(val)


@dataclass(slots=True)
class F(Expression):
    """Reference to a database column."""

    name: str

    def __post_init__(self):
        # F.name is emitted raw as a column reference — validate it as a column
        # identifier path so an injection string can never reach SQL text.
        validate_column_path(self.name, source="F")

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        # Double-quoted through the one platform quoting authority, like every
        # other column reference the ORM emits: a column named with a SQL
        # keyword (``order``, ``user``, ``end``) is an ordinary domain name and
        # has to survive being written into an expression.
        return qi(self.name), []

    @property
    def default_alias(self) -> str:
        return self.name.replace("__", "_")

    @property
    def contains_aggregate(self) -> bool:
        return False

    def qualify(self, scope: ColumnScope) -> Expression:
        return Col(scope.column(self.name))

    def column_paths(self) -> list[str]:
        return [self.name]


@dataclass(slots=True)
class Value(Expression):
    """A literal SQL value, bound as a parameter.

    Where nothing beside it types it (``as_typed_sql``: a SELECT item, a CASE
    branch, a COALESCE argument, an aggregate's operand) it is cast to the type
    its Python value maps to (``pgtypes.literal_pg_type``), so it comes back as
    what was put in: ``Value(1)`` an int, ``Value(Decimal("1.50"))`` a
    Decimal, ``Value(True)`` a bool. Compared with a column, and in a CHECK or
    an UPDATE's SET, it takes the column's type. As an operand of arithmetic
    over a column (``as_operand_sql``) it is cast as an operand
    (``pgtypes.operand_pg_type``: ``1.5`` to DOUBLE PRECISION, ``1`` to
    INTEGER, which date arithmetic takes). ``output_type`` names the SQL type
    explicitly (validated like ``Cast``'s) and is cast to everywhere.
    """

    value: Any
    output_type: str | None = None

    def __post_init__(self) -> None:
        if self.output_type is not None:
            validate_type(self.output_type, source="Value")

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        return self._render(param_offset, self.output_type)

    def as_typed_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        cast = self.output_type
        if cast is None and self.value is not None:
            cast = literal_pg_type(self.value)
        return self._render(param_offset, cast)

    def as_operand_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        cast = self.output_type
        if cast is None and self.value is not None:
            cast = operand_pg_type(self.value)
        return self._render(param_offset, cast)

    def _render(self, param_offset: int, cast: str | None) -> tuple[str, list[Any]]:
        if self.value is None:
            return ("NULL", []) if cast is None else (f"NULL::{cast}", [])
        marker = f"${param_offset + 1}"
        return (marker if cast is None else f"{marker}::{cast}"), [self.value]

    @property
    def default_alias(self) -> str:
        return "value"

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class CombinedExpression(Expression):
    """Two expressions combined with an operator."""

    lhs: Expression
    operator: str
    rhs: Expression

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        lhs_sql, lhs_params = self.lhs.as_sql(param_offset)
        rhs_sql, rhs_params = self.rhs.as_sql(param_offset + len(lhs_params))
        sql = f"({lhs_sql} {self.operator} {rhs_sql})"
        return sql, lhs_params + rhs_params

    def as_typed_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        # Two literals have nothing but themselves to be typed by, so each
        # takes its own type. A literal beside anything else is an operand of
        # that expression and is typed as one (``as_operand_sql``): so
        # ``F("price") * 1.5`` over an integer column is float arithmetic, and
        # ``F("pub") + 1`` over a date column is the date a day later (the
        # literal's own BIGINT would leave ``date + bigint``, which has no
        # operator).
        if isinstance(self.lhs, Value) and isinstance(self.rhs, Value):
            lhs_sql, lhs_params = self.lhs.as_typed_sql(param_offset)
            rhs_sql, rhs_params = self.rhs.as_typed_sql(param_offset + len(lhs_params))
        else:
            lhs_sql, lhs_params = _typed_operand(self.lhs, param_offset)
            rhs_sql, rhs_params = _typed_operand(
                self.rhs, param_offset + len(lhs_params)
            )
        sql = f"({lhs_sql} {self.operator} {rhs_sql})"
        return sql, lhs_params + rhs_params

    def as_operand_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        lhs_sql, lhs_params = self.lhs.as_operand_sql(param_offset)
        rhs_sql, rhs_params = self.rhs.as_operand_sql(param_offset + len(lhs_params))
        sql = f"({lhs_sql} {self.operator} {rhs_sql})"
        return sql, lhs_params + rhs_params

    @property
    def default_alias(self) -> str:
        return f"{self.lhs.default_alias}_{self.operator}_{self.rhs.default_alias}"

    @property
    def contains_aggregate(self) -> bool:
        return self.lhs.contains_aggregate or self.rhs.contains_aggregate

    def read_tables(self) -> list[str] | None:
        return merged_read_tables(self.lhs, self.rhs)

    def qualify(self, scope: ColumnScope) -> Expression:
        return CombinedExpression(
            self.lhs.qualify(scope), self.operator, self.rhs.qualify(scope)
        )

    def column_paths(self) -> list[str]:
        return [*self.lhs.column_paths(), *self.rhs.column_paths()]


def _typed_operand(expr: Expression, param_offset: int) -> tuple[str, list[Any]]:
    """One side of arithmetic that nothing outside types: a literal is typed as
    an operand of the other side, anything else as a whole."""
    if isinstance(expr, Value):
        return expr.as_operand_sql(param_offset)
    return expr.as_typed_sql(param_offset)


class NegatedExpression(Expression):
    """Unary negation: -expr -> (-expr)."""

    def __init__(self, expression: Expression):
        self.expression = expression

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        inner_sql, params = self.expression.as_sql(param_offset)
        return f"(-{inner_sql})", params

    def as_typed_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        inner_sql, params = self.expression.as_typed_sql(param_offset)
        return f"(-{inner_sql})", params

    def as_operand_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        inner_sql, params = self.expression.as_operand_sql(param_offset)
        return f"(-{inner_sql})", params

    @property
    def default_alias(self) -> str:
        return f"neg_{self.expression.default_alias}"

    @property
    def contains_aggregate(self) -> bool:
        return self.expression.contains_aggregate

    def read_tables(self) -> list[str] | None:
        return self.expression.read_tables()

    def qualify(self, scope: ColumnScope) -> Expression:
        return NegatedExpression(self.expression.qualify(scope))

    def column_paths(self) -> list[str]:
        return self.expression.column_paths()


class Subquery(Expression):
    """Wrap a QuerySet as a subquery expression."""

    def __init__(self, queryset):
        self.queryset = queryset

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        sql, params = self.queryset._build_select()
        if param_offset > 0 and params:

            def _rewrite(m):
                n = int(m.group(1))
                return f"${n + param_offset}"

            sql = re.sub(r"\$(\d+)", _rewrite, sql)
        return f"({sql})", params

    @property
    def default_alias(self) -> str:
        return "subquery"

    @property
    def contains_aggregate(self) -> bool:
        return False

    def read_tables(self) -> list[str] | None:
        return self.queryset._get_involved_tables()


def merged_read_tables(*expressions: Expression) -> list[str] | None:
    """The tables several nested expressions read, or None if any is unknown."""
    tables: list[str] = []
    for expression in expressions:
        found = expression.read_tables()
        if found is None:
            return None
        tables.extend(found)
    return tables


@dataclass(frozen=True, slots=True, init=False)
class ColumnScope:
    """How a column path an expression names becomes SQL in one statement.

    ``column(path)`` maps a path to its reference — ``"books"."id"`` for a
    column of the base table, ``"t1"."name"`` for ``author__name`` when
    ``author`` is joined as ``t1``, an annotation alias unchanged. The query
    compiler builds the scope (it owns the join aliases and the quoting
    authority) and hands it to ``Expression.qualify``; the table and aliases
    are kept for the expressions that compile lookups (``When``), and so is
    ``split``, the statement's model-aware reading of a filter key
    (``lookups.split_lookup_key``), so a condition's column is the one its
    model names.

    ``column`` is a METHOD of the statement's scope, which carries what the
    reading needs as its own fields: ``query.ModelColumnScope`` (an
    annotation or an aggregate over a model) and ``lookups.RhsColumnScope``
    (a filter's right-hand side). It used to be a ``functools.partial`` the
    compiler built per statement; on 3.15 every call of a partial takes a
    reference on its function, args and keywords, and a per-statement
    callable is an allocation the scope already makes
    (docs/performance-ramp.md rule 18).
    """

    table: str
    join_aliases: dict[str, str]
    annotation_aliases: frozenset[str]
    split: Callable[[str], LookupKeyParts] | None

    def __init__(
        self,
        table: str,
        join_aliases: dict[str, str],
        annotation_aliases: frozenset[str],
        split: Callable[[str], LookupKeyParts] | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: a
        generated frozen constructor reads a closure cell per construction."""
        object_setattr(self, "table", table)
        object_setattr(self, "join_aliases", join_aliases)
        object_setattr(self, "annotation_aliases", annotation_aliases)
        object_setattr(self, "split", split)

    def column(self, path: str) -> str:
        """The reference ``path`` has in this statement — each statement's
        scope class says how it reads one."""
        raise NotImplementedError(
            f"{type(self).__name__} reads no column: a statement's scope is a "
            f"ModelColumnScope or an RhsColumnScope"
        )


@dataclass(slots=True)
class Col(Expression):
    """A column reference already qualified and quoted by a ``ColumnScope``.

    Built only by ``qualify``; its SQL came from the query compiler's quoting
    authority, never from caller text.
    """

    sql: str

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        return self.sql, []

    @property
    def default_alias(self) -> str:
        return "col"
