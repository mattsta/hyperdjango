"""
SQL expressions for the standalone ORM.

Provides F(), Value(), Q(), and aggregate functions (Count, Sum, Avg, Max, Min, StdDev, Variance)
that generate parameterized PostgreSQL SQL.

Usage:
    from hyperdjango.expressions import F, Value, Count, Sum, Avg, Max, Min, Q

    # F expressions reference columns
    qs.annotate(upper_price=F("price") * 1.1)
    qs.filter(stock__gt=F("reorder_level"))

    # Q objects for complex conditions (OR, AND, NOT)
    qs.filter(Q(name="alice") | Q(name="bob"))
    qs.filter(Q(age__gte=18) & ~Q(is_banned=True))
    qs.filter(Q(title__contains="python") | Q(category="python"), published=True)

    # Aggregates
    qs.annotate(num_books=Count("id"))
    qs.aggregate(total=Sum("price"), avg_price=Avg("price"))

    # Combined expressions
    qs.annotate(profit=F("revenue") - F("cost"))
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hyperdjango.exprcore import (  # noqa: F401  — intentional public re-export
    Col,
    ColumnScope,
    CombinedExpression,
    Expression,
    F,
    NegatedExpression,
    Subquery,
    Value,
    _wrap,
    merged_read_tables,
)
from hyperdjango.immortal import pin_class
from hyperdjango.lookups import KeySplitter, _is_subquery_value
from hyperdjango.lookups import resolve_bind_params as _resolve_bind_params
from hyperdjango.lookups import resolve_lookup as _resolve_lookup
from hyperdjango.lookups import resolve_lookup_node as _resolve_lookup_node
from hyperdjango.lookups import resolve_negated_node as _resolve_negated_node
from hyperdjango.sqlident import (
    qi,
    validate_qualified_column,
    validate_type,
)
from hyperdjango.where import PASSTHROUGH_SUFFIXES, WhereNode
from hyperdjango.where import value_shape as _value_shape


def _quote_agg_identifier(name: str, *, source: str) -> str:
    """Validate and quote a raw identifier interpolated into aggregate SQL.

    The aggregated column string and FILTER-clause keys are interpolated into
    the emitted SQL (unlike Expression operands, which are parameterized). They
    may be QUALIFIED (``table.column``), so each dot-separated part goes through
    the shared identifier authority — validated, then double-quoted, so a column
    named with a SQL keyword aggregates like any other.
    """
    validate_qualified_column(name, source=source)
    return ".".join(qi(part) for part in name.split("."))


class Aggregate(Expression):
    """Base class for SQL aggregate functions.

    Not a dataclass — subclasses set class-level attributes.

    Column-collision safety (why no alias-vs-column rejection lives here):
    an Aggregate never binds its OWN top-level alias. Its ``expression`` operand
    is rendered strictly INSIDE the function call (``COUNT(<col>)``), so it can
    only reference a column, never shadow one in the SELECT list. The alias is
    supplied by the caller: ``annotate(alias=Agg(...))`` already rejects an alias
    equal to a model column (query.py — a bare column plus ``AS alias`` would
    double-emit and clobber the real value), and ``aggregate(alias=Agg(...))``
    builds a SELECT of ONLY the aggregate expressions and returns a plain dict of
    those alias→value pairs (no model-column hydration), so a collision has
    nothing to clobber. Hence collision handling belongs at those call sites, not
    in ``as_sql`` — which only guards raw-identifier SQL-safety below.
    """

    function: str = ""
    allow_distinct: bool = False
    empty_result_set_value: Any = None

    def __init__(
        self,
        expression: str | Expression,
        *,
        distinct: bool = False,
        filter: Q | None = None,
        filter_expr: dict[str, Any] | None = None,
    ):
        """``filter`` restricts the rows the aggregate reads —
        ``Count("id", filter=Q(status="published") & ~Q(featured=True))`` is
        ``COUNT(id) FILTER (WHERE ...)`` — and takes everything a ``filter()``
        condition takes: any lookup, an ``F()`` on the right, a forward
        traversal, OR/AND/NOT, and under ``aggregate()`` a path across a
        reverse relation, compiled to a correlated EXISTS as ``filter()``
        compiles it. ``filter_expr`` is the equality-only mapping form of the
        same condition, ``Q(**filter_expr)``; one compiler reads both."""
        if filter is not None and not isinstance(filter, Q):
            raise TypeError(
                f"{type(self).__name__}(filter=...) takes a Q, got "
                f"{type(filter).__name__}"
            )
        if filter_expr:
            mapped = Q(**filter_expr)
            filter = mapped if filter is None else filter & mapped
        self.expression = expression
        self.distinct = distinct
        self.filter = filter
        # The FILTER condition compiled by the query compiler against the
        # statement it is part of (its joins, the columns a negation must
        # treat as NULL, the EXISTS a reverse traversal became). None compiles
        # ``filter`` against ``scope`` — the qualifying statement's columns —
        # or bare when the aggregate was never qualified.
        self.filter_node: WhereNode | None = None
        self.scope: ColumnScope | None = None

    def filter_paths(self) -> list[str]:
        """Every column path the FILTER condition names: each leaf key, and
        the columns an expression on a leaf's right names."""
        paths: list[str] = []
        if self.filter is not None:
            _q_paths(self.filter, paths)
        return paths

    def _filter_sql(self, start_idx: int) -> tuple[str, list[Any]]:
        node = self.filter_node
        if node is None:
            scope = self.scope
            if scope is None:
                node = self.filter.to_node(operand_casts=True)
            else:
                node = self.filter.to_node(
                    scope.table,
                    scope.join_aliases,
                    set(scope.annotation_aliases),
                    None,
                    None,
                    scope.split,
                    operand_casts=True,
                )
        sql, params, _ = node.compile(start_idx=start_idx)
        return sql, params

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        if isinstance(self.expression, Expression):
            # An aggregate's operand has nothing beside it to type a literal.
            inner_sql, params = self.expression.as_typed_sql(param_offset)
        elif self.expression == "*":
            inner_sql, params = "*", []
        else:
            # Plain column identifier interpolated RAW into the SQL — validate it
            # against the same forbidden-char set as annotate/alias kwargs so a
            # user-controlled aggregate column can't smuggle SQL. (Expression
            # operands above are parameterized/recursively validated instead.)
            inner_sql = _quote_agg_identifier(
                self.expression, source="aggregate column"
            )
            params = []

        distinct_str = "DISTINCT " if self.distinct else ""
        sql = f"{self.function}({distinct_str}{inner_sql})"

        if self.filter is not None:
            # Bound after the operand's own values, numbered on from them.
            filter_sql, filter_params = self._filter_sql(param_offset + len(params) + 1)
            if filter_sql:
                params.extend(filter_params)
                sql += f" FILTER (WHERE {filter_sql})"

        return sql, params

    def _qualify_column_name(self, name: str, scope: ColumnScope) -> str:
        # A caller-qualified ``table.column`` already names its table.
        if "." in name:
            return _quote_agg_identifier(name, source="aggregate column")
        return scope.column(name)

    def with_filter_node(self, node: WhereNode) -> Aggregate:
        """This aggregate with its FILTER condition compiled by the query
        compiler — the one place that knows the statement's joins, which
        columns can be NULL under a negation, and how a reverse traversal
        becomes an EXISTS against the outer row."""
        clone = type(self)(self.expression, distinct=self.distinct, filter=self.filter)
        clone.scope = self.scope
        clone.filter_node = node
        return clone

    def qualify(self, scope: ColumnScope) -> Expression:
        expression = self.expression
        if isinstance(expression, Expression):
            operand: str | Expression = expression.qualify(scope)
        elif expression == "*":
            operand = expression
        else:
            operand = Col(self._qualify_column_name(expression, scope))
        clone = type(self)(operand, distinct=self.distinct, filter=self.filter)
        clone.scope = scope
        clone.filter_node = self.filter_node
        return clone

    def operand_paths(self) -> list[str]:
        """The column paths the aggregated operand names."""
        expression = self.expression
        if isinstance(expression, Expression):
            return expression.column_paths()
        if expression == "*" or "." in expression:
            return []
        return [expression]

    def column_paths(self) -> list[str]:
        return self.operand_paths() + self.filter_paths()

    @property
    def default_alias(self) -> str:
        if isinstance(self.expression, Expression):
            col = self.expression.default_alias
        elif self.expression == "*":
            col = "all"
        else:
            col = self.expression.replace(".", "_")
        return f"{col}__{self.function.lower()}"

    @property
    def contains_aggregate(self) -> bool:
        return True

    def read_tables(self) -> list[str] | None:
        if isinstance(self.expression, Expression):
            return self.expression.read_tables()
        return []


def _q_paths(q: Q, paths: list[str]) -> None:
    """Append every column path a condition tree names to ``paths``."""
    for child in q.children:
        if isinstance(child, Q):
            _q_paths(child, paths)
            continue
        key, value = child
        if key == EXISTS_KEY:
            continue
        paths.append(key)
        if isinstance(value, Expression):
            paths.extend(value.column_paths())


class Count(Aggregate):
    """COUNT aggregate."""

    function = "COUNT"
    allow_distinct = True
    empty_result_set_value = 0


class Sum(Aggregate):
    """SUM aggregate."""

    function = "SUM"
    allow_distinct = True


class Avg(Aggregate):
    """AVG aggregate."""

    function = "AVG"
    allow_distinct = True


class Max(Aggregate):
    """MAX aggregate."""

    function = "MAX"


class Min(Aggregate):
    """MIN aggregate."""

    function = "MIN"


class StdDev(Aggregate):
    """STDDEV aggregate."""

    function = "STDDEV"


class Variance(Aggregate):
    """VARIANCE aggregate."""

    function = "VARIANCE"


class Coalesce(Expression):
    """COALESCE function — returns first non-NULL argument."""

    def __init__(self, *expressions: Expression | Any):
        self.expressions = [_wrap(e) for e in expressions]

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        parts = []
        all_params = []
        offset = param_offset
        for expr in self.expressions:
            # A literal argument is typed only by the others: COALESCE of two
            # literals, or of NULL and one, is text unless each is cast.
            sql, params = expr.as_typed_sql(offset)
            parts.append(sql)
            all_params.extend(params)
            offset += len(params)
        return f"COALESCE({', '.join(parts)})", all_params

    @property
    def default_alias(self) -> str:
        return "coalesce"

    @property
    def contains_aggregate(self) -> bool:
        return any(e.contains_aggregate for e in self.expressions)

    def read_tables(self) -> list[str] | None:
        return merged_read_tables(*self.expressions)

    def qualify(self, scope: ColumnScope) -> Expression:
        return Coalesce(*(e.qualify(scope) for e in self.expressions))

    def column_paths(self) -> list[str]:
        return [p for e in self.expressions for p in e.column_paths()]


class _Extremum(Expression):
    """``GREATEST(...)`` / ``LEAST(...)`` over two or more expressions.

    PostgreSQL ignores NULL arguments and answers NULL only when every
    argument is NULL. A literal argument is typed only by the others, as in
    :class:`Coalesce`, so each is rendered typed.
    """

    function: str = ""

    def __init__(self, *expressions: Expression | Any):
        if len(expressions) < 2:
            raise ValueError(
                f"{type(self).__name__} compares two or more expressions, "
                f"got {len(expressions)}"
            )
        self.expressions = [_wrap(e) for e in expressions]

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        parts = []
        all_params = []
        offset = param_offset
        for expr in self.expressions:
            sql, params = expr.as_typed_sql(offset)
            parts.append(sql)
            all_params.extend(params)
            offset += len(params)
        return f"{self.function}({', '.join(parts)})", all_params

    @property
    def default_alias(self) -> str:
        return self.function.lower()

    @property
    def contains_aggregate(self) -> bool:
        return any(e.contains_aggregate for e in self.expressions)

    def read_tables(self) -> list[str] | None:
        return merged_read_tables(*self.expressions)

    def qualify(self, scope: ColumnScope) -> Expression:
        return type(self)(*(e.qualify(scope) for e in self.expressions))

    def column_paths(self) -> list[str]:
        return [p for e in self.expressions for p in e.column_paths()]


class Greatest(_Extremum):
    """GREATEST — the largest non-NULL argument.

    ``update(vote_count=Greatest(F("vote_count") - 1, 0))`` decrements a tally
    without letting it pass below zero, in the one statement.
    """

    function = "GREATEST"


class Least(_Extremum):
    """LEAST — the smallest non-NULL argument."""

    function = "LEAST"


# Allowlisted base SQL/Postgres type names for Cast(..., output_type=...).
def _validate_cast_type(output_type: str) -> None:
    """Reject a Cast output_type that isn't a recognized SQL type (injection gate)."""

    validate_type(output_type, source="Cast")


class Cast(Expression):
    """CAST expression — type conversion."""

    def __init__(self, expression: Expression | Any, output_type: str):
        _validate_cast_type(output_type)
        self.expression = _wrap(expression)
        self.output_type = output_type

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        inner_sql, params = self.expression.as_sql(param_offset)
        return f"CAST({inner_sql} AS {self.output_type})", params

    @property
    def default_alias(self) -> str:
        return (
            f"{self.expression.default_alias}__{self.output_type.split('(')[0].lower()}"
        )

    @property
    def contains_aggregate(self) -> bool:
        return self.expression.contains_aggregate

    def read_tables(self) -> list[str] | None:
        return self.expression.read_tables()

    def qualify(self, scope: ColumnScope) -> Expression:
        return Cast(self.expression.qualify(scope), self.output_type)

    def column_paths(self) -> list[str]:
        return self.expression.column_paths()


class Case(Expression):
    """CASE/WHEN SQL expression."""

    def __init__(self, *whens: When, default: Expression | Any = None):
        self.whens = list(whens)
        self.default = _wrap(default) if default is not None else None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        parts = ["CASE"]
        all_params = []
        offset = param_offset

        for when in self.whens:
            when_sql, when_params = when.as_sql(offset)
            parts.append(when_sql)
            all_params.extend(when_params)
            offset += len(when_params)

        if self.default is not None:
            # A branch's result is typed only by the other branches: all
            # literals, and CASE resolves to text.
            default_sql, default_params = self.default.as_typed_sql(offset)
            parts.append(f"ELSE {default_sql}")
            all_params.extend(default_params)

        parts.append("END")
        return " ".join(parts), all_params

    @property
    def default_alias(self) -> str:
        return "case"

    @property
    def contains_aggregate(self) -> bool:
        agg = any(w.then.contains_aggregate for w in self.whens)
        if self.default:
            agg = agg or self.default.contains_aggregate
        return agg

    def read_tables(self) -> list[str] | None:
        parts: list[Expression] = [w.then for w in self.whens]
        if self.default is not None:
            parts.append(self.default)
        tables = merged_read_tables(*parts)
        for when in self.whens:
            for value in when.condition.values():
                if tables is None:
                    return None
                if isinstance(value, Expression):
                    found = value.read_tables()
                elif _is_subquery_value(value):
                    # A QuerySet on the right of an ``__in`` condition.
                    found = value._get_involved_tables()
                else:
                    continue
                tables = None if found is None else [*tables, *found]
        return tables

    def qualify(self, scope: ColumnScope) -> Expression:
        return Case(
            *(w.qualify(scope) for w in self.whens),
            default=None if self.default is None else self.default.qualify(scope),
        )

    def column_paths(self) -> list[str]:
        paths = [p for w in self.whens for p in w.column_paths()]
        if self.default is not None:
            paths.extend(self.default.column_paths())
        return paths


class When:
    """A single WHEN clause for a CASE expression."""

    def __init__(self, then: Expression | Any = None, **condition):
        # A When() with no conditions silently becomes `WHEN TRUE THEN ...`
        # which is almost always a bug. Require at least one lookup kwarg so
        # misuse fails at construction, not at SQL compile.
        if not condition:
            raise TypeError(
                "When() requires at least one lookup keyword argument "
                "(e.g. When(field__exact=x, then=...))"
            )
        self.condition = condition
        self.then = _wrap(then) if then is not None else Value(None)
        # The statement's columns, once ``qualify`` has bound this clause to
        # them; None compiles the condition columns bare.
        self.scope: ColumnScope | None = None

    def qualify(self, scope: ColumnScope) -> When:
        clause = When(then=self.then.qualify(scope), **self.condition)
        clause.scope = scope
        return clause

    def column_paths(self) -> list[str]:
        # Each condition's whole key: where its column path ends and its
        # transforms begin is the model's to say (a column may be named
        # ``year``), and every reader of these paths walks the model and skips
        # a trailing transform or lookup itself. A column an F() on the right
        # names is read too, so its traversal is joined like the left's.
        paths = list(self.condition)
        for value in self.condition.values():
            if isinstance(value, Expression):
                paths.extend(value.column_paths())
        paths.extend(self.then.column_paths())
        return paths

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        all_params = []
        offset = param_offset
        cond_parts = []
        scope = self.scope

        for key, value in self.condition.items():
            # Delegate to the full lookup registry for correct SQL generation
            # This handles all lookups: exact, gt, gte, lt, lte, contains,
            # icontains, startswith, endswith, in, range, isnull, regex, etc.
            param_idx = offset + len(all_params) + 1
            if scope is None:
                condition_sql, new_params = _resolve_when_lookup(key, value, param_idx)
            else:
                condition_sql, new_params = _resolve_lookup(
                    key,
                    value,
                    param_idx,
                    scope.table,
                    scope.join_aliases,
                    set(scope.annotation_aliases),
                    scope.split,
                )
            all_params.extend(new_params)
            cond_parts.append(condition_sql)

        then_sql, then_params = self.then.as_typed_sql(offset + len(all_params))
        all_params.extend(then_params)

        condition_sql = " AND ".join(cond_parts) if cond_parts else "TRUE"
        return f"WHEN {condition_sql} THEN {then_sql}", all_params


def _resolve_when_lookup(key: str, value: Any, param_idx: int) -> tuple[str, list[Any]]:
    """Resolve a When condition using the full lookup registry.

    Supports all registered lookups and transforms, matching QuerySet.filter() behavior.
    """
    return _resolve_lookup(key, value, param_idx)


# ---------------------------------------------------------------------------
# Correlated subquery expressions — Exists / NotExists / OuterRef
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class OuterRef:
    """Placeholder for a reference to the outer query's column in a
    correlated subquery.

    Used inside an `Exists(...)` / `NotExists(...)` inner queryset to
    reference a column on the outer query's table. The outer table
    name is resolved at outer-query compile time:

        # "Forums that have no active 'hidden' status event"
        Forum.objects.exclude(
            Exists(
                StatusEvent.objects.filter(
                    entity_type="forum",
                    entity_id=OuterRef("id"),   # → hn_forums.id
                    status="hidden",
                    ended_at=None,
                )
            )
        )

    Only valid as a filter value inside an inner queryset that is
    wrapped in Exists/NotExists. Using it anywhere else raises
    ``TypeError`` at compile time.
    """

    field: str

    def __repr__(self) -> str:
        return f"OuterRef({self.field!r})"


class Exists(Expression):
    """Correlated `EXISTS (subquery)` expression for filter/exclude.

    Wraps a QuerySet as a correlated EXISTS clause. Use inside
    ``.filter(...)`` to require the subquery return at least one row,
    or inside ``.exclude(...)`` for `NOT EXISTS` semantics. The inner
    queryset may reference the outer query's columns via ``OuterRef``.

    Example — "forums that have at least one active post"::

        Forum.objects.filter(
            Exists(
                Post.objects.filter(
                    forum_id=OuterRef("id"),
                    is_deleted=False,
                )
            )
        )

    Example — "forums that do NOT have an active 'hidden' status"::

        Forum.objects.exclude(
            Exists(
                StatusEvent.objects.filter(
                    entity_type="forum",
                    entity_id=OuterRef("id"),
                    status="hidden",
                    ended_at=None,
                )
            )
        )

    Compilation is handled by ``QuerySet._compile_exists_filter``
    at the outer query's ``_build_where_tree`` time, where the
    outer table name is known and OuterRef values can be resolved
    to fully-qualified column references.
    """

    def __init__(self, queryset):
        self.queryset = queryset

    def __invert__(self) -> NotExists:
        return NotExists(self.queryset)

    @property
    def negated(self) -> bool:
        """True for ``NOT EXISTS``."""
        return False

    def structural_key(self) -> tuple:
        """What the compiled SQL of this condition depends on, for a cache key.

        The inner query answers: its own SELECT key and where its ``OuterRef``
        values stand (see ``QuerySet._exists_structural_key``).
        """
        return self.queryset._exists_structural_key(self.negated)

    def collect_params(self, target: list[Any]) -> None:
        """Append the values this condition binds, in compiled ``$N`` order."""
        self.queryset._append_exists_params(target)

    def read_tables(self) -> list[str] | None:
        return self.queryset._get_involved_tables()

    @property
    def default_alias(self) -> str:
        return "exists"

    @property
    def contains_aggregate(self) -> bool:
        return False

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        # Direct as_sql() without outer-table context is only valid
        # when no OuterRef values are present in the inner query.
        # The outer-query compile path calls _compile_with_outer()
        # instead, which handles OuterRef substitution.
        sql, params = self.queryset._build_select()
        if param_offset > 0 and params:

            def _rewrite(m):
                n = int(m.group(1))
                return f"${n + param_offset}"

            sql = re.sub(r"\$(\d+)", _rewrite, sql)
        return f"EXISTS ({sql})", params


class NotExists(Exists):
    """`NOT EXISTS (subquery)` — the negated counterpart of ``Exists``.

    Usually constructed via ``~Exists(...)`` or by passing an
    ``Exists`` to ``.exclude()``. Both forms produce identical SQL.
    """

    def __invert__(self) -> Exists:
        return Exists(self.queryset)

    @property
    def negated(self) -> bool:
        return True

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[Any]]:
        sql, params = super().as_sql(param_offset)
        # super() returned "EXISTS (...)" — swap to "NOT EXISTS (...)"
        return "NOT " + sql, params


# ---------------------------------------------------------------------------
# Q objects — composable AND / OR / NOT conditions
# ---------------------------------------------------------------------------

#: The key a correlated ``Exists`` condition is stored under, in a queryset's
#: filter list and as a Q leaf. ``filter()`` stores a positional ``Exists``
#: this way, and rewrites a condition across a reverse relation
#: (``author.filter(book__title=...)``) into one. No column can be named this:
#: every column path is a bare identifier that does not start with ``__``.
EXISTS_KEY = "__exists__"


def _compile_exists_leaf(
    exists_compiler: Callable[..., WhereNode] | None,
    value: Exists,
    *,
    negate: bool,
) -> WhereNode:
    """Compile one ``(EXISTS_KEY, Exists)`` Q leaf through the query compiler."""
    if exists_compiler is None:
        raise TypeError(
            "A Q holding a condition across a reverse relation compiles only "
            "inside a queryset, which knows the outer table it correlates to."
        )
    return exists_compiler(value, negate=negate)


_AND = "AND"
_OR = "OR"
# The connectors a condition tree compiles to. Each is joined between the
# children's SQL as written, so a connector belongs here only when PostgreSQL
# spells it that way between two booleans. XOR is not one: PostgreSQL has no
# boolean XOR, so a tree carrying it compiled to text the server refuses with a
# syntax error — at query time, far from the code that built the condition.
_VALID_CONNECTORS = frozenset({_AND, _OR})


def _refuse_connector(connector: str) -> ValueError:
    """The refusal of a connector with no SQL spelling, named at construction."""
    if connector.upper() == "XOR":
        return ValueError(
            "Q connector 'XOR' has no SQL spelling: PostgreSQL has no boolean "
            "XOR. Write exclusive-or as (a & ~b) | (~a & b)."
        )
    return ValueError(
        f"Q connector must be one of {sorted(_VALID_CONNECTORS)}, got {connector!r}"
    )


class Q:
    """Composable query condition for AND, OR, and NOT combinations.

    Usage:
        Q(name="alice")                           # Simple filter
        Q(name="alice") | Q(name="bob")           # OR
        Q(age__gte=18) & Q(is_active=True)        # AND
        ~Q(is_banned=True)                        # NOT
        (Q(a=1) | Q(b=2)) & Q(c=3)               # Nested
        Q(author__name__icontains="alice")        # FK spanning

    In QuerySet.filter():
        qs.filter(Q(name="a") | Q(name="b"))
        qs.filter(Q(a=1) | Q(b=2), c=3)  # positional Q + keyword AND
    """

    def __init__(
        self, *args: Q, _connector: str = _AND, _negated: bool = False, **kwargs: Any
    ):
        # The connector is joined into the SQL as written, so only the ones
        # PostgreSQL spells between two booleans are accepted — which also keeps
        # a caller-supplied string from reaching the statement.
        if _connector not in _VALID_CONNECTORS:
            raise _refuse_connector(_connector)
        self.children: list[Q | tuple[str, Any]] = []
        self.connector = _connector
        self.negated = _negated

        # Positional Q args are child nodes
        for arg in args:
            if not isinstance(arg, Q):
                raise TypeError(
                    f"Positional arguments to Q() must be Q instances, got {type(arg).__name__}"
                )
            self.children.append(arg)

        # Keyword args become leaf conditions
        for key, value in kwargs.items():
            self.children.append((key, value))

    def __or__(self, other: Q) -> Q:
        if not isinstance(other, Q):
            return NotImplemented
        node = Q(_connector=_OR)
        node.children = [self, other]
        return node

    def __and__(self, other: Q) -> Q:
        if not isinstance(other, Q):
            return NotImplemented
        node = Q(_connector=_AND)
        node.children = [self, other]
        return node

    def __invert__(self) -> Q:
        node = Q(_connector=self.connector, _negated=not self.negated)
        node.children = list(self.children)
        return node

    def __repr__(self) -> str:
        prefix = "NOT " if self.negated else ""
        parts = []
        for child in self.children:
            if isinstance(child, Q):
                parts.append(repr(child))
            else:
                parts.append(f"{child[0]}={child[1]!r}")
        return f"{prefix}Q({f' {self.connector} '.join(parts)})"

    def resolve(
        self,
        params: list[Any],
        table_alias: str | None = None,
        join_aliases: dict[str, str] | None = None,
        annotation_aliases: set[str] | None = None,
        split: KeySplitter | None = None,
    ) -> str:
        """Resolve this Q tree into a SQL WHERE fragment.

        Appends parameter values to the provided params list and returns
        the SQL condition string with $N placeholders.

        Args:
            params: Mutable list to append parameter values to
            table_alias: Main table alias for column qualification
            join_aliases: FK path → table alias mapping
            annotation_aliases: Set of annotation alias names
            split: The model-aware key splitter (``lookups.split_lookup_key``)

        Returns:
            SQL condition string (e.g., "(name = $1 OR age > $2)")
        """
        if not self.children:
            return ""

        parts: list[str] = []

        for child in self.children:
            if isinstance(child, Q):
                # Recursive: resolve child Q node
                child_sql = child.resolve(
                    params, table_alias, join_aliases, annotation_aliases, split
                )
                if child_sql:
                    parts.append(child_sql)
            else:
                # Leaf: (key, value) tuple → resolve via lookup system
                key, value = child
                if key == EXISTS_KEY:
                    raise TypeError(
                        "Q.resolve() cannot compile a condition across a reverse "
                        "relation; it needs the outer query's table. Filter the "
                        "queryset with the Q instead."
                    )
                param_idx = len(params) + 1
                condition_sql, new_params = _resolve_lookup(
                    key,
                    value,
                    param_idx,
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    split,
                )
                params.extend(new_params)
                parts.append(condition_sql)

        if not parts:
            return ""

        sql = parts[0] if len(parts) == 1 else f"({f' {self.connector} '.join(parts)})"

        if self.negated:
            sql = f"NOT ({sql})"

        return sql

    def to_node(
        self,
        table_alias: str | None = None,
        join_aliases: dict[str, str] | None = None,
        annotation_aliases: set[str] | None = None,
        nullable_columns: set[str] | None = None,
        exists_compiler: Callable[..., WhereNode] | None = None,
        split: KeySplitter | None = None,
        operand_casts: bool = False,
    ) -> WhereNode:
        """Convert this Q tree into a WhereNode tree.

        Like resolve() but produces composable WhereNodes instead of SQL strings.
        No param indexing needed — that happens during WhereNode.compile().

        ``nullable_columns`` is the set of the model's nullable column names; it
        drives the exclude()/~Q() NULL demotion (see below). When omitted (a
        direct call with no model context), no demotion is applied.

        ``exists_compiler`` compiles an ``(EXISTS_KEY, Exists)`` leaf — the form
        a condition across a reverse relation takes once ``filter()`` has
        rewritten it — against the outer query's table; the second argument
        asks for ``NOT EXISTS``. The query compiler passes it; a Q with no such
        leaf never calls it.

        ``split`` is the model-aware reading of a leaf key the query compiler
        passes (``lookups.split_lookup_key``), so ``author__year`` names the
        author's ``year`` column rather than a transform of ``author``.

        ``operand_casts`` types each literal inside an expression right-hand
        side as an operand of the column it meets (``lookups._rhs_sql``). The
        query compiler asks for it; the CHECK compiler, which writes literals
        into DDL text, calls this with the default and gets the text as written.
        """
        if not self.children:
            return WhereNode()

        # A negated Q that reduces to a SINGLE leaf condition gets Django-style
        # NULL demotion: `(NOT (<cond>) OR <col> IS NULL)`. This makes
        # `~Q(col=x)` / `exclude(col=x)` on a NULLABLE column still return rows
        # where the column IS NULL (Postgres 3-valued logic). Multi-leaf groups
        # negate as a whole — `NOT(a AND b)` — with no per-leaf demotion, so
        # `~Q(a=1, b=2)` matches raw `NOT(a=1 AND b=2)`.
        if (
            self.negated
            and len(self.children) == 1
            and not isinstance(self.children[0], Q)
        ):
            key, value = self.children[0]
            if key == EXISTS_KEY:
                # An EXISTS is never NULL, so its negation needs no demotion.
                return _compile_exists_leaf(exists_compiler, value, negate=True)
            return _resolve_negated_node(
                key,
                value,
                table_alias,
                join_aliases,
                annotation_aliases,
                nullable_columns,
                split,
                operand_casts,
            )

        node = WhereNode(connector=self.connector, negated=self.negated)

        for child in self.children:
            if isinstance(child, Q):
                child_node = child.to_node(
                    table_alias,
                    join_aliases,
                    annotation_aliases,
                    nullable_columns,
                    exists_compiler,
                    split,
                    operand_casts,
                )
                if not child_node.is_empty:
                    node.children.append(child_node)
            else:
                key, value = child
                if key == EXISTS_KEY:
                    child_node = _compile_exists_leaf(
                        exists_compiler, value, negate=False
                    )
                else:
                    child_node = _resolve_lookup_node(
                        key,
                        value,
                        table_alias,
                        join_aliases,
                        annotation_aliases,
                        split,
                        operand_casts,
                    )
                node.children.append(child_node)

        return node

    def _structural_key(self) -> tuple:
        """Structural fingerprint for cache key — no tree allocation.

        Returns nested tuples of (connector, negated, children_keys) where
        leaf children contribute (key, value_shape) to distinguish None/True/False/empty.
        """
        return (
            self.connector,
            self.negated,
            tuple(
                child._structural_key()
                if isinstance(child, Q)
                else (child[0], child[1].structural_key())
                if child[0] == EXISTS_KEY
                else (child[0], _value_shape(child[1]))
                for child in self.children
            ),
        )

    _PASSTHROUGH_SUFFIXES = PASSTHROUGH_SUFFIXES

    def _collect_bind_params(self, target: list[object]) -> None:
        """Collect bind param values into target list — no tree allocation.

        Walks the Q tree and calls resolve_bind_params() for each leaf.
        Inlines passthrough lookups (exact non-None, gt, gte, lt, lte, etc.)
        as direct append — same optimization as QuerySet._collect_where_params().
        """
        _passthrough = self._PASSTHROUGH_SUFFIXES
        for child in self.children:
            if isinstance(child, Q):
                child._collect_bind_params(target)
            else:
                key, value = child
                if value is not None:
                    sep = key.rfind("__")
                    if sep < 0 or key[sep + 2 :] in _passthrough:
                        target.append(value)
                    elif key == EXISTS_KEY:
                        value.collect_params(target)
                    else:
                        target.extend(_resolve_bind_params(key, value))
                else:
                    target.extend(_resolve_bind_params(key, value))


# Every expression class a query can build. `filter()` and `annotate()` accept
# these positionally and ask `isinstance` of what they were handed — several
# checks per call, most of them answering False, and a False answer walks the
# argument's whole class MRO. They are also the objects a query builds per
# request: one `Q` per composed condition, one `F` per atomic update, one
# `Value`/`Count`/`Sum` per annotation. The list is every class this module
# declares, because the query compiler type-tests against all of them.
for _expression_class in (
    Expression,
    F,
    Col,
    ColumnScope,
    Value,
    CombinedExpression,
    NegatedExpression,
    Aggregate,
    Count,
    Sum,
    Avg,
    Max,
    Min,
    StdDev,
    Variance,
    Coalesce,
    _Extremum,
    Greatest,
    Least,
    Cast,
    Case,
    When,
    Subquery,
    OuterRef,
    Exists,
    NotExists,
    Q,
):
    pin_class(_expression_class)

del _expression_class
