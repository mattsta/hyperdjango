"""
ORM lookups and transforms — extensible filter system for QuerySet.filter().

Lookups convert Django-style keyword arguments (e.g., name__icontains="alice")
into parameterized SQL WHERE clauses.

Transforms modify a column reference before a lookup is applied (e.g.,
created__year=2024 extracts the year from a timestamp before comparing).

Built-in lookups:
    exact, iexact, contains, icontains, startswith, istartswith,
    endswith, iendswith, gt, gte, lt, lte, in, range, isnull, regex, iregex

Built-in transforms:
    year, month, day, hour, minute, second, week_day, date,
    lower, upper, length, trim, len (a list field's element count)

Custom lookups and transforms can be registered via register_lookup()
and register_transform().

Usage:
    from hyperdjango.lookups import resolve_lookup

    # Returns (sql_fragment, params_list) for a single filter condition
    col_sql, lookup_sql, params = resolve_lookup("name__icontains", "alice")
    # -> ("name", "ILIKE $1", ["%alice%"])

    # With transforms:
    col_sql, lookup_sql, params = resolve_lookup("created__year", 2024)
    # -> ("EXTRACT(YEAR FROM created)", "= $1", [2024])
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hyperdjango.exprcore import ColumnScope, Expression, F, Subquery, Value
from hyperdjango.extensions import Registry
from hyperdjango.immortal import object_setattr, pin_class, pin_constants
from hyperdjango.sqlident import qi, validate_column_path
from hyperdjango.where import SENTINEL_IDX, WhereNode

# Comparison lookups that accept an F()/expression on the right-hand side and
# render it as an inline column reference instead of a bound value.
_F_RHS_OPS = frozendict({"exact": "=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="})


def _escape_like(value: str) -> str:
    """Escape LIKE/ILIKE metacharacters (% and _) in a value string."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------------------------------------------------------------------------
# Lookup registry
# ---------------------------------------------------------------------------

# Both registries mutate copy-on-write under their own lock and are read
# locklessly with a single attribute load, so a resolve on a request path pays
# nothing for the safety and can never see a half-written table. That replaced
# a version counter paired with a rebuilt snapshot tuple, which did the same job
# with three module globals and a rebuild step.
#
# Both are also read on a per-request path — every filter key is split against
# them, and every filter()/exclude() asks whether its lookup emits
# value-dependent SQL — so both declare themselves pinned. That pins the
# registry object, each published table, and that table's keys and values, so
# what a request pays for a probe is a load rather than a contended reference
# count on a value twenty-four threads share. See Registry._publish.
_lookup_registry: Registry[str, Lookup] = Registry(
    subject="lookup", call="register_lookup", pin=True
)
_transform_registry: Registry[str, Transform] = Registry(
    subject="transform", call="register_transform", pin=True
)


def _get_registry_snapshots() -> tuple[dict[str, Lookup], dict[str, Transform]]:
    """The live lookup and transform maps — lockless, zero allocation.

    Read-only: both are the dicts the registries published, not copies.

    For a caller that needs only ONE of the two, reach that registry directly:
    this builds a tuple per call, and on a per-request path that allocation is
    the whole cost of asking.
    """
    return _lookup_registry.snapshot(), _transform_registry.snapshot()


def register_lookup(name: str, lookup: Lookup, *, replace: bool = False):
    """Register a custom lookup by name.

    Duplicate policy: the same lookup object under the same name is a no-op,
    and a different one under a bound name — including a built-in such as
    ``exact`` or ``in`` — raises unless ``replace=True``.
    """
    _lookup_registry.register(name, lookup, replace=replace)


def register_transform(name: str, transform: Transform, *, replace: bool = False):
    """Register a custom transform by name.

    Duplicate policy: the same transform object under the same name is a no-op,
    and a different one under a bound name — including a built-in such as
    ``year`` or ``lower`` — raises unless ``replace=True``.
    """
    _transform_registry.register(name, transform, replace=replace)


# ---------------------------------------------------------------------------
# Lookup base class
# ---------------------------------------------------------------------------


class Lookup:
    """Base class for SQL lookups.

    A lookup takes a column reference and a value, producing a SQL condition
    fragment with parameterized placeholders.

    Supports two modes:
    - Full mode: as_sql() returns (sql_fragment, params) — for initial compilation
    - Bind-only mode: bind_params() returns just params — for cached SQL reuse
    """

    # True if this lookup's emitted SQL varies by the filter VALUE beyond the
    # structural shape codes in where.value_shape() (e.g. the pgvector lookups,
    # which format a per-call ::vector literal). Such lookups MUST skip the shape-keyed compiled-SQL fast cache.
    # A custom Lookup subclass that builds value-dependent SQL sets this True so
    # key_is_value_dependent() forces the slow path for it too.
    value_dependent: bool = False

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        """Generate SQL condition.

        Args:
            col: The qualified column reference (e.g., "users.name" or "LOWER(name)")
            param_idx: The next available parameter index (1-based for PostgreSQL)
            value: The filter value from the user

        Returns:
            (sql_fragment, params_list) — e.g., ("name = $1", [value])
        """
        raise NotImplementedError("Subclass must implement this method")

    def bind_params(self, value: Any) -> list[Any]:
        """Extract just the bind parameter values (no SQL generation).

        Used by compiled query cache — skip SQL string building on cache hit,
        only collect the parameter values in the same order as as_sql() would.

        Default: most lookups pass value through unchanged as a single param.
        Override in subclasses that transform the value (e.g., LIKE wrapping).
        """
        return [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        """Produce a WhereNode for this lookup.

        Calls as_sql() with a sentinel param index, then converts $SENTINEL
        placeholders to {} for the WhereNode template. This works for all
        lookup types including multi-param lookups (range, vector distance).
        """
        sql, params = self.as_sql(col, SENTINEL_IDX, value)
        template = sql
        for i in range(len(params)):
            template = template.replace(f"${SENTINEL_IDX + i}", "{}", 1)
        return WhereNode(template=template, bind_values=params)

    @property
    def negated_sql(self) -> str | None:
        """If set, used for exclude() instead of wrapping in NOT(...)."""
        return None


# ---------------------------------------------------------------------------
# Built-in lookups
# ---------------------------------------------------------------------------


class ExactLookup(Lookup):
    """Exact match: field=value -> col = $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        if value is None:
            return f"{col} IS NULL", []
        return f"{col} = ${param_idx}", [value]

    def bind_params(self, value: Any) -> list[Any]:
        return [] if value is None else [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        if value is None:
            return WhereNode(template=f"{col} IS NULL")
        return WhereNode(template=f"{col} = {{}}", bind_values=[value])


class IExactLookup(Lookup):
    """Case-insensitive exact match: field__iexact=value -> UPPER(col) = UPPER($N)"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"UPPER({col}) = UPPER(${param_idx})", [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"UPPER({col}) = UPPER({{}})", bind_values=[value])


class ContainsLookup(Lookup):
    """Case-sensitive substring match: field__contains=value -> col LIKE '%value%' ESCAPE '\\'"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} LIKE ${param_idx} ESCAPE '\\'", [f"%{_escape_like(str(value))}%"]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"%{_escape_like(str(value))}%"]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(
            template=f"{col} LIKE {{}} ESCAPE '\\'",
            bind_values=[f"%{_escape_like(str(value))}%"],
        )


class IContainsLookup(Lookup):
    """Case-insensitive substring match: field__icontains=value -> col ILIKE '%value%' ESCAPE '\\'"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ILIKE ${param_idx} ESCAPE '\\'", [
            f"%{_escape_like(str(value))}%"
        ]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"%{_escape_like(str(value))}%"]


class StartsWithLookup(Lookup):
    """Case-sensitive prefix match: field__startswith=value -> col LIKE 'value%' ESCAPE '\\'"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} LIKE ${param_idx} ESCAPE '\\'", [f"{_escape_like(str(value))}%"]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"{_escape_like(str(value))}%"]


class IStartsWithLookup(Lookup):
    """Case-insensitive prefix match."""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ILIKE ${param_idx} ESCAPE '\\'", [f"{_escape_like(str(value))}%"]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"{_escape_like(str(value))}%"]


class EndsWithLookup(Lookup):
    """Case-sensitive suffix match: field__endswith=value -> col LIKE '%value' ESCAPE '\\'"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} LIKE ${param_idx} ESCAPE '\\'", [f"%{_escape_like(str(value))}"]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"%{_escape_like(str(value))}"]


class IEndsWithLookup(Lookup):
    """Case-insensitive suffix match."""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ILIKE ${param_idx} ESCAPE '\\'", [f"%{_escape_like(str(value))}"]

    def bind_params(self, value: Any) -> list[Any]:
        return [f"%{_escape_like(str(value))}"]


class GtLookup(Lookup):
    """Greater than: field__gt=value -> col > $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} > ${param_idx}", [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"{col} > {{}}", bind_values=[value])


class GteLookup(Lookup):
    """Greater than or equal: field__gte=value -> col >= $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} >= ${param_idx}", [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"{col} >= {{}}", bind_values=[value])


class LtLookup(Lookup):
    """Less than: field__lt=value -> col < $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} < ${param_idx}", [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"{col} < {{}}", bind_values=[value])


class LteLookup(Lookup):
    """Less than or equal: field__lte=value -> col <= $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} <= ${param_idx}", [value]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"{col} <= {{}}", bind_values=[value])


class InLookup(Lookup):
    """Membership test: field__in=[1,2,3] -> col = ANY($N)

    Passes the list as a single parameter — pg.zig converts Python lists
    to PostgreSQL array literals ({1,2,3}) natively.

    When the values list contains None, PostgreSQL's ``col = ANY(array)`` does
    NOT match NULL (NULL comparison is unknown). We split into
    ``(col = ANY(non_null_array)) OR col IS NULL`` so semantics match Python's
    ``in`` operator and ``exclude(field__in=[..., None])`` correctly excludes
    NULL rows via De Morgan's law.
    """

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        if not isinstance(value, (list, tuple, set, frozenset)):
            raise TypeError(
                f"__in lookup requires a list/tuple/set, got {type(value).__name__}"
            )
        items = list(value)
        if not items:
            return "FALSE", []
        non_null = [v for v in items if v is not None]
        has_null = len(non_null) != len(items)
        if has_null and non_null:
            return (
                f"({col} = ANY(${param_idx}) OR {col} IS NULL)",
                [non_null],
            )
        if has_null:  # list of only Nones
            return f"{col} IS NULL", []
        return f"{col} = ANY(${param_idx})", [non_null]

    def bind_params(self, value: Any) -> list[Any]:
        items = list(value)
        non_null = [v for v in items if v is not None]
        if not non_null:
            return []
        return [non_null]

    def to_node(self, col: str, value: Any) -> WhereNode:
        items = list(value)
        if not items:
            return WhereNode(template="FALSE")
        non_null = [v for v in items if v is not None]
        has_null = len(non_null) != len(items)
        if has_null and non_null:
            return WhereNode(
                template=f"({col} = ANY({{}}) OR {col} IS NULL)",
                bind_values=[non_null],
            )
        if has_null:
            return WhereNode(template=f"{col} IS NULL")
        return WhereNode(template=f"{col} = ANY({{}})", bind_values=[non_null])


class RangeLookup(Lookup):
    """Range test: field__range=(low, high) -> col BETWEEN $N AND $M"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise TypeError(
                f"__range lookup requires a 2-element tuple/list, got {value!r}"
            )
        return f"{col} BETWEEN ${param_idx} AND ${param_idx + 1}", [value[0], value[1]]

    def bind_params(self, value: Any) -> list[Any]:
        return [value[0], value[1]]

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(
            template=f"{col} BETWEEN {{}} AND {{}}", bind_values=[value[0], value[1]]
        )


class IsNullLookup(Lookup):
    """Null check: field__isnull=True -> col IS NULL, field__isnull=False -> col IS NOT NULL"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        if value:
            return f"{col} IS NULL", []
        else:
            return f"{col} IS NOT NULL", []

    def bind_params(self, value: Any) -> list[Any]:
        return []  # No bind params — IS NULL/IS NOT NULL are literal SQL

    def to_node(self, col: str, value: Any) -> WhereNode:
        return WhereNode(template=f"{col} IS NULL" if value else f"{col} IS NOT NULL")


class RegexLookup(Lookup):
    """PostgreSQL regex match: field__regex=pattern -> col ~ $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ~ ${param_idx}", [value]


class IRegexLookup(Lookup):
    """Case-insensitive regex match: field__iregex=pattern -> col ~* $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ~* ${param_idx}", [value]


# ---------------------------------------------------------------------------
# pgvector distance lookups
# ---------------------------------------------------------------------------


class L2DistanceLookup(Lookup):
    """Vector L2 (Euclidean) distance lookup.

    Usage: filter(embedding__l2_distance=(query_vector, 1.5))
    SQL: embedding <-> $1 < $2
    """

    value_dependent = True

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        vector, threshold = value
        vec_str = _format_vector(vector)
        return f"{col} <-> ${param_idx}::vector < ${param_idx + 1}", [
            vec_str,
            threshold,
        ]

    def bind_params(self, value: Any) -> list[Any]:
        # Mirror as_sql: the vector is bound FORMATTED as a pgvector literal, and
        # the threshold is a second param. The inherited default [value] returns a
        # single unformatted tuple, breaking the count/format on cache-hit.
        vector, threshold = value
        return [_format_vector(vector), threshold]


class CosineDistanceLookup(Lookup):
    """Vector cosine distance lookup.

    Usage: filter(embedding__cosine_distance=(query_vector, 0.2))
    SQL: embedding <=> $1 < $2
    """

    value_dependent = True

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        vector, threshold = value
        vec_str = _format_vector(vector)
        return f"{col} <=> ${param_idx}::vector < ${param_idx + 1}", [
            vec_str,
            threshold,
        ]

    def bind_params(self, value: Any) -> list[Any]:
        vector, threshold = value
        return [_format_vector(vector), threshold]


class InnerProductLookup(Lookup):
    """Vector negative inner product lookup.

    Usage: filter(embedding__inner_product=(query_vector, -0.8))
    SQL: embedding <#> $1 < $2
    Note: pgvector <#> returns NEGATIVE inner product, so smaller = more similar.
    """

    value_dependent = True

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        vector, threshold = value
        vec_str = _format_vector(vector)
        return f"{col} <#> ${param_idx}::vector < ${param_idx + 1}", [
            vec_str,
            threshold,
        ]

    def bind_params(self, value: Any) -> list[Any]:
        vector, threshold = value
        return [_format_vector(vector), threshold]


#: Names that are not lookups, with what to write instead. A condition can
#: only keep or drop rows; "the k nearest" is an ORDER BY and a LIMIT, which
#: no WHERE term can express, so a nearest-neighbour search is an ordering by
#: a distance expression. The refusal of a key that uses one of these names
#: carries the replacement (see ``query._refuse_past_column``).
RETIRED_LOOKUPS: frozendict[str, str] = frozendict(
    {
        "nearest": (
            "a nearest-neighbour search is an ordering, not a condition: "
            'annotate(distance=CosineDistance("<column>", vector)).order_by('
            '"distance").limit(k) (hyperdjango.postgres: CosineDistance, '
            "L2Distance, MaxInnerProduct, L1Distance — the one matching the "
            "column's index opclass)"
        ),
    }
)


def _format_vector(vector: list[float] | str) -> str:
    """Format a vector for PostgreSQL pgvector."""
    if isinstance(vector, str):
        return vector
    return "[" + ",".join(str(float(v)) for v in vector) + "]"


# ---------------------------------------------------------------------------
# Transform base class
# ---------------------------------------------------------------------------


class Transform:
    """Base class for SQL transforms.

    A transform modifies a column reference before a lookup is applied.
    For example, EXTRACT(YEAR FROM col) or LOWER(col).
    """

    def as_sql(self, col: str) -> str:
        """Transform the column reference.

        Args:
            col: The column reference to transform

        Returns:
            Transformed SQL column expression
        """
        raise NotImplementedError("Subclass must implement this method")


# ---------------------------------------------------------------------------
# Built-in transforms — date/time
# ---------------------------------------------------------------------------


class ExtractTransform(Transform):
    """EXTRACT(field FROM col) — extracts a date/time component."""

    def __init__(self, field: str):
        self.field = field

    def as_sql(self, col: str) -> str:
        return f"EXTRACT({self.field} FROM {col})"


class DateTransform(Transform):
    """col::date — cast timestamp to date."""

    def as_sql(self, col: str) -> str:
        return f"{col}::date"


# ---------------------------------------------------------------------------
# Built-in transforms — text
# ---------------------------------------------------------------------------


class LowerTransform(Transform):
    """LOWER(col) — lowercase text."""

    def as_sql(self, col: str) -> str:
        return f"LOWER({col})"


class UpperTransform(Transform):
    """UPPER(col) — uppercase text."""

    def as_sql(self, col: str) -> str:
        return f"UPPER({col})"


class LengthTransform(Transform):
    """LENGTH(col) — string length."""

    def as_sql(self, col: str) -> str:
        return f"LENGTH({col})"


class TrimTransform(Transform):
    """TRIM(col) — strip whitespace."""

    def as_sql(self, col: str) -> str:
        return f"TRIM({col})"


# ---------------------------------------------------------------------------
# Built-in transforms — arrays
# ---------------------------------------------------------------------------


class ListLenTransform(Transform):
    """jsonb_array_length(col) — how many elements a ``list[...]`` field
    holds (a model's list fields are JSONB arrays; 0 for an empty list, NULL
    for a NULL column). ``tags__len__gte=1`` in a filter or a ``Check``
    states a bound on a list's size in the database. A native PostgreSQL
    array column (``postgres.ArrayField``) has ``array_len`` instead."""

    def as_sql(self, col: str) -> str:
        # json-field: the ORM's ``__len`` transform for list fields, a bound on a document's size (a Check on its shape); it reads no fact out of the document, and no shipped query filters on it
        return f"jsonb_array_length({col})"


# ---------------------------------------------------------------------------
# Register all built-in lookups and transforms
# ---------------------------------------------------------------------------

# Lookups
_BUILTIN_LOOKUPS: frozendict[str, Lookup] = frozendict(
    {
        "exact": ExactLookup(),
        "iexact": IExactLookup(),
        "contains": ContainsLookup(),
        "icontains": IContainsLookup(),
        "startswith": StartsWithLookup(),
        "istartswith": IStartsWithLookup(),
        "endswith": EndsWithLookup(),
        "iendswith": IEndsWithLookup(),
        "gt": GtLookup(),
        "gte": GteLookup(),
        "lt": LtLookup(),
        "lte": LteLookup(),
        "in": InLookup(),
        "range": RangeLookup(),
        "isnull": IsNullLookup(),
        "regex": RegexLookup(),
        "iregex": IRegexLookup(),
        # pgvector distance lookups
        "l2_distance": L2DistanceLookup(),
        "cosine_distance": CosineDistanceLookup(),
        "inner_product": InnerProductLookup(),
    }
)

_BUILTIN_TRANSFORMS: frozendict[str, Transform] = frozendict(
    {
        "year": ExtractTransform("YEAR"),
        "month": ExtractTransform("MONTH"),
        "day": ExtractTransform("DAY"),
        "hour": ExtractTransform("HOUR"),
        "minute": ExtractTransform("MINUTE"),
        "second": ExtractTransform("SECOND"),
        "week_day": ExtractTransform("DOW"),
        "date": DateTransform(),
        "lower": LowerTransform(),
        "upper": UpperTransform(),
        "length": LengthTransform(),
        "trim": TrimTransform(),
        "len": ListLenTransform(),
    }
)

# Initialize registries with builtins. Seeded rather than registered: these are
# what the two registries MEAN before anyone extends them, and they are what a
# later conflicting registration is refused against.
_lookup_registry.seed(_BUILTIN_LOOKUPS)
_transform_registry.seed(_BUILTIN_TRANSFORMS)

# Lookups whose emitted SQL depends on the filter VALUE — the pgvector lookups
# format the vector into a per-call ::vector literal. The compiled-SQL fast
# cache keys on structural SHAPE only, so a queryset using one of these must
# skip the cache. Mirrors the __in-subquery / Exists slow-path forcing (see
# query.py).
#
# This hardcoded set is a FALLBACK/fast-path for the three builtins; the general
# mechanism is the ``Lookup.value_dependent`` class attribute — any registered
# lookup (builtin or user-registered) that sets it True also forces the slow
# path via key_is_value_dependent() below.
_VALUE_DEPENDENT_LOOKUPS: frozenset[str] = frozenset(
    ("l2_distance", "cosine_distance", "inner_product")
)


def key_is_value_dependent(key: str) -> bool:
    """True if `key`'s lookup suffix emits value-dependent SQL.

    Used by QuerySet.filter()/exclude() to force the compiled-SQL slow path so
    value-dependent SQL is never served from a shape-keyed cache entry. Consults
    both the hardcoded builtin set AND the registered lookup's ``value_dependent``
    flag, so a user-registered value-dependent lookup is honoured too.

    Every keyword condition of every ``filter()`` runs this, so it asks the
    lookup registry directly rather than through ``_get_registry_snapshots``:
    the transform half of that pair is not consulted here, and building the
    pair to throw one of them away was an allocation per condition.
    """
    sep = key.rfind("__")
    if sep < 0:
        return False
    suffix = key[sep + 2 :]
    if suffix in _VALUE_DEPENDENT_LOOKUPS:
        return True
    lookup = _lookup_registry.get(suffix)
    return lookup is not None and lookup.value_dependent


# ---------------------------------------------------------------------------
# Lookup resolution — the main entry point
# ---------------------------------------------------------------------------


def resolve_lookup(
    key: str,
    value: Any,
    param_idx: int = 1,
    table_alias: str | None = None,
    join_aliases: dict[str, str] | None = None,
    annotation_aliases: set[str] | None = None,
    split: KeySplitter | None = None,
) -> tuple[str, list[Any]]:
    """Resolve a Django-style filter key into a SQL condition.

    Handles:
    - Simple column: name="Alice" -> name = $1
    - Lookup: age__gte=18 -> age >= $1
    - Transform + lookup: created__year=2024 -> EXTRACT(YEAR FROM created) = $1
    - Transform chain: name__lower__contains="alice" -> LOWER(name) LIKE $1
    - FK span: author__name="Alice" -> t1.name = $1 (if join_aliases provided)

    Args:
        key: The filter keyword (e.g., "name", "age__gte", "created__year__gte")
        value: The filter value
        param_idx: Next available parameter index (1-based)
        table_alias: Main table name for qualification
        join_aliases: Dict of FK path -> table alias
        annotation_aliases: Set of annotation alias names (don't qualify these)
        split: The model-aware key splitter (see ``split_lookup_key``)

    Returns:
        (sql_condition, params_list)
    """
    key_parts = _split(key, split)

    # Versioned snapshots — no dict copy on hot path (rebuilt only on registry change)
    lookups, xforms = _get_registry_snapshots()
    lookup_name = key_parts.lookup

    # Qualify column with table alias
    col_sql = _qualify_column(
        "__".join(key_parts.column_path),
        table_alias,
        join_aliases or {},
        annotation_aliases or set(),
    )

    # Apply transforms
    for transform_name in key_parts.transforms:
        col_sql = xforms[transform_name].as_sql(col_sql)

    # F()/expression RHS → inline column reference (not a bound value).
    if _is_expression(value):
        op = _F_RHS_OPS.get(lookup_name)
        if op is None:
            raise NotImplementedError(
                f"F()/expression on the right-hand side of a filter is only "
                f"supported for comparison lookups {sorted(_F_RHS_OPS)}, "
                f"not {lookup_name!r}."
            )
        rhs = _qualified_rhs(value, table_alias, join_aliases, split)
        rhs_sql, rhs_params = _rhs_sql(rhs, param_idx - 1, operand_casts=True)
        return f"{col_sql} {op} {rhs_sql}", rhs_params

    # __in with a QuerySet/Subquery → col IN (SELECT ...) subselect.
    if lookup_name == "in" and _is_subquery_value(value):
        if hasattr(value, "_build_select"):
            sub_sql, sub_params = value._build_select()
        else:
            sub_sql, sub_params = value.queryset._build_select()

        def _shift(m, offset=param_idx - 1):
            return f"${int(m.group(1)) + offset}"

        sub_sql = re.sub(r"\$(\d+)", _shift, sub_sql)
        return f"{col_sql} IN ({sub_sql})", list(sub_params)

    # Apply lookup
    lookup = lookups[lookup_name]
    condition_sql, params = lookup.as_sql(col_sql, param_idx, value)

    return condition_sql, params


def resolve_exclude(
    key: str,
    value: Any,
    param_idx: int = 1,
    table_alias: str | None = None,
    join_aliases: dict[str, str] | None = None,
    annotation_aliases: set[str] | None = None,
    nullable_columns: set[str] | None = None,
    split: KeySplitter | None = None,
) -> tuple[str, list[Any]]:
    """Like resolve_lookup but wraps in NOT(...), with Django-style NULL demotion.

    A negated value comparison on a NULLABLE column emits
    ``(NOT (<cond>) OR <col> IS NULL)`` so NULL rows survive the exclude
    (matching ``resolve_negated_node``). Demotion applies only when the column
    is in ``nullable_columns``; with no set (direct call, no model context) the
    condition is negated directly. ``isnull`` / NULL-aware ``in`` / F()-RHS /
    subquery lookups are always negated directly.
    """
    condition_sql, params = resolve_lookup(
        key,
        value,
        param_idx,
        table_alias,
        join_aliases,
        annotation_aliases,
        split,
    )

    if nullable_columns:
        try:
            col_name, col_base, _, lookup_name, _ = _parse_lookup(
                key, table_alias, join_aliases, annotation_aliases, split
            )
        except ValueError:
            col_name = col_base = None
            lookup_name = "exact"
        if (
            col_name in nullable_columns
            and not _skip_null_demotion(lookup_name, value)
            and not _is_expression(value)
            and not (lookup_name == "in" and _is_subquery_value(value))
        ):
            return f"(NOT ({condition_sql}) OR {col_base} IS NULL)", params

    return f"NOT ({condition_sql})", params


@dataclass(frozen=True, slots=True, init=False)
class LookupKeyParts:
    """A filter key split into the three things it names.

    ``column_path`` is the segments that address a column, in the order the
    caller wrote them: ``("email",)`` for ``email__icontains`` and
    ``("author", "email")`` for a relation-spanning ``author__email``, which
    names a column of the model at the far end of the hop.

    ``transforms`` is the transform names that apply to that column, in
    application order, and ``lookup`` is the terminal comparison — ``"exact"``
    when the key names none, which is what a bare ``name="x"`` means.
    """

    column_path: tuple[str, ...]
    transforms: tuple[str, ...]
    lookup: str

    def __init__(
        self, column_path: tuple[str, ...], transforms: tuple[str, ...], lookup: str
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        One is built per condition of every ``filter()`` and again per leaf of
        every WHERE tree compiled, and the generated constructor of a frozen
        class reads a shared closure cell per field — a read that does not
        parallelise however immortal the object inside it is.
        """
        object_setattr(self, "column_path", column_path)
        object_setattr(self, "transforms", transforms)
        object_setattr(self, "lookup", lookup)


# Allocating an instance of a heap type takes a reference on the TYPE, so an
# unpinned class is one reference count every thread writes twice per record.
pin_class(LookupKeyParts)


def split_lookup_key(key: str, column_parts: int = 1) -> LookupKeyParts:
    """Split a filter key into its column path, transforms and lookup.

    The one definition of what a filter key MEANS, consulted by everything that
    has to know: the two resolvers that build SQL from a key, and the
    filter()/exclude()/Q entry point, which has to know which column a
    condition addresses before the value is bound so a custom field can
    translate it into the form its column stores. Two readings of a key that
    could disagree is a condition compiled against one column and bound with a
    value prepared for another.

    Field names are resolved before transforms and lookups. The first
    ``column_parts`` parts name the column, whatever else those words may
    mean: a column called ``year``, ``date`` or ``range`` is filterable
    (``year__gte=2000`` compares that column), because a transform or a
    lookup applies TO a column and so can never come first. A key that
    crosses foreign keys names more than one column part —
    ``author__year`` on a book is the author's ``year`` column, not
    ``EXTRACT(YEAR FROM author)`` — and only the query compiler, which knows
    the models, can count them; it passes that count (see
    ``query.model_key_splitter``). Without one, the first part alone is the
    column. After the column, a part counts as the lookup only in final
    position and as a transform when one is registered under its name; any
    other part extends the column path.

    Both registries are read through their published snapshot, so a lookup or
    transform someone registered is understood here exactly as the resolvers
    understand it.
    """
    parts = key.split("__")
    lookups, xforms = _get_registry_snapshots()

    col_parts: list[str] = parts[:column_parts]
    transform_names: list[str] = []
    lookup_name = "exact"

    last = len(parts) - 1
    i = column_parts
    while i <= last:
        part = parts[i]
        if part in lookups and i == last:
            lookup_name = part
            break
        if part in xforms:
            transform_names.append(part)
        else:
            col_parts.append(part)
        i += 1

    if not col_parts or not col_parts[0]:
        raise ValueError(f"Cannot resolve filter key: {key!r}")

    return LookupKeyParts(
        column_path=tuple(col_parts),
        transforms=tuple(transform_names),
        lookup=lookup_name,
    )


#: A key splitter that knows the models: ``split(key)`` → the key's parts,
#: with every column part a foreign-key traversal names counted as one. Each
#: model's is built once with its class (``TableMeta.key_splitter``, from
#: ``query.model_key_splitter``) and the query compiler hands it to every
#: resolver below; ``None`` splits with the model-free rule.
type KeySplitter = Callable[[str], LookupKeyParts]


def _split(key: str, split: KeySplitter | None) -> LookupKeyParts:
    return split_lookup_key(key) if split is None else split(key)


def _parse_lookup(
    key: str,
    table_alias: str | None,
    join_aliases: dict[str, str] | None,
    annotation_aliases: set[str] | None,
    split: KeySplitter | None = None,
) -> tuple[str, str, str, str, Lookup]:
    """Parse a filter key into its column and lookup components.

    Returns ``(col_name, col_base, col_sql, lookup_name, lookup)`` where:
      - ``col_name`` is the raw, unqualified column path (e.g. ``country``) —
        used to test membership in the nullable-columns set.
      - ``col_base`` is the qualified column BEFORE any transforms — used as
        the target of the ``IS NULL`` demotion in exclude()/~Q().
      - ``col_sql`` is the column AFTER transforms (e.g. ``LOWER(col)``).
      - ``lookup_name`` / ``lookup`` identify the terminal comparison.
    """
    key_parts = _split(key, split)
    lookups, xforms = _get_registry_snapshots()

    col_name = "__".join(key_parts.column_path)
    col_base = _qualify_column(
        col_name, table_alias, join_aliases or {}, annotation_aliases or set()
    )
    col_sql = col_base
    for transform_name in key_parts.transforms:
        col_sql = xforms[transform_name].as_sql(col_sql)

    return col_name, col_base, col_sql, key_parts.lookup, lookups[key_parts.lookup]


def _is_expression(value: Any) -> bool:
    """True if ``value`` is an ORM Expression (F, CombinedExpression, ...)."""
    # Subquery is an Expression but is handled by the __in subquery path, not
    # the F()-inline path.
    return isinstance(value, Expression) and not isinstance(value, Subquery)


def _is_subquery_value(value: Any) -> bool:
    """True if ``value`` is a QuerySet or Subquery usable as ``col IN (SELECT ...)``."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return False
    if isinstance(value, Subquery):
        return True
    # Duck-type a QuerySet without importing query.py (circular).
    return hasattr(value, "_build_select")


def _qualified_rhs(
    value: Expression,
    table_alias: str | None,
    join_aliases: dict[str, str] | None,
    split: KeySplitter | None = None,
) -> Expression:
    """An F()/expression right-hand side bound to the statement's tables.

    The right-hand side names columns bare (``F("author__min_price")``,
    ``F("a") + 1``). Beside a joined table a bare name is ambiguous or reads
    the wrong table, and a traversal names a column of the joined alias, so
    every column is bound through the same qualifier the left-hand side uses —
    the traversal's join having been added for it (the query compiler counts
    a right-hand side's column paths among its filter keys).

    ``split`` is the statement's model-aware reading of a key, which a
    ``When`` inside the right-hand side (``filter(x=Case(When(pk=1, ...)))``)
    compiles its conditions with — the reading ``filter()`` gives the same
    key, so ``pk`` is the primary-key column there too, with or without a
    join. Without a table alias or a splitter the statement has one table,
    nothing to read by the model, and the expression renders as written.
    """
    if not table_alias and split is None:
        return value
    return value.qualify(
        RhsColumnScope(table_alias or "", join_aliases or {}, frozenset(), split)
    )


def _rhs_column(
    col: str,
    *,
    table_alias: str | None,
    join_aliases: dict[str, str],
    split: KeySplitter | None,
) -> str:
    """The reference a column path on a filter's right-hand side has.

    ``_qualify_column`` with the statement's reading of a ``pk`` alias:
    ``filter(parent_id=F("pk"))`` and ``F("author__pk") + 1`` name the
    primary-key column they stand for, exactly as the same path on the
    left-hand side does — the model-aware splitter rewrites the alias (and
    refuses a composite key by name). Rendered as written, ``pk`` is a column
    the table does not have. A path with no ``pk`` segment is read as written,
    so every other right-hand side compiles exactly as before.
    """
    if split is not None and "pk" in col.split("__"):
        col = "__".join(split(col).column_path)
    return _qualify_column(col, table_alias, join_aliases, set())


@dataclass(frozen=True, slots=True, init=False)
class RhsColumnScope(ColumnScope):
    """The scope a filter's right-hand side expression binds its columns in.

    ``column`` is ``_rhs_column`` over the statement's own table, joins and
    splitter — the fields the scope already carries — so the statement
    builds no callable to carry them (docs/performance-ramp.md rule 18). An
    empty ``table`` reads as no alias, exactly as ``None`` does.
    """

    def column(self, path: str) -> str:
        return _rhs_column(
            path,
            table_alias=self.table,
            join_aliases=self.join_aliases,
            split=self.split,
        )


# Built per statement that has an expression right-hand side (rule 7).
pin_class(RhsColumnScope)


def _rhs_sql(
    rhs: Expression, param_offset: int, operand_casts: bool
) -> tuple[str, list[Any]]:
    """An expression right-hand side's SQL, its literals typed as operands.

    With ``operand_casts`` a literal inside the expression's arithmetic is
    rendered as an operand of the column it meets (``as_operand_sql``).
    Untyped, ``price__gt=F("min_price") + 1.5`` over integer columns read
    ``1.5`` as an integer and was refused, and ``due__gt=F("pub") + 1`` over
    date columns was refused as an ambiguous ``date + unknown``. A bare
    ``Value`` is compared with the left-hand column and takes its type from
    it, as a plain value does. Without ``operand_casts`` — the CHECK
    compiler, which writes each literal into the DDL text itself — the
    expression renders exactly as written.
    """
    if operand_casts and not isinstance(rhs, Value):
        return rhs.as_operand_sql(param_offset)
    return rhs.as_sql(param_offset)


def _render_expression_rhs(
    value: Any,
    table_alias: str | None,
    join_aliases: dict[str, str] | None,
    operand_casts: bool,
    split: KeySplitter | None = None,
) -> tuple[str, list[Any]]:
    """Render an F()/expression right-hand side as SQL + bind values.

    A bare F() is qualified against the current table/join aliases so it
    resolves to a real column reference. Composite expressions are rendered
    via ``_rhs_sql`` with ``$SENTINEL`` markers converted to ``{}``
    placeholders.
    """
    if isinstance(value, F):
        col = _rhs_column(
            value.name,
            table_alias=table_alias,
            join_aliases=join_aliases or {},
            split=split,
        )
        return col, []

    value = _qualified_rhs(value, table_alias, join_aliases, split)
    # ``Expression.as_sql`` takes the number of parameters already placed and
    # numbers its first one ``offset + 1`` (``resolve_lookup`` passes
    # ``param_idx - 1`` for the same reason), so the markers it writes start
    # at ``$SENTINEL_IDX`` only when handed ``SENTINEL_IDX - 1``.
    sql, params = _rhs_sql(value, SENTINEL_IDX - 1, operand_casts)
    for i in range(len(params)):
        sql = sql.replace(f"${SENTINEL_IDX + i}", "{}", 1)
    return sql, params


def _expression_rhs_node(
    col_sql: str,
    lookup_name: str,
    value: Any,
    table_alias: str | None,
    join_aliases: dict[str, str] | None,
    operand_casts: bool,
    split: KeySplitter | None = None,
) -> WhereNode:
    """Build a WhereNode comparing ``col_sql`` to an F()/expression RHS."""
    op = _F_RHS_OPS.get(lookup_name)
    if op is None:
        raise NotImplementedError(
            f"F()/expression on the right-hand side of a filter is only "
            f"supported for comparison lookups {sorted(_F_RHS_OPS)}, "
            f"not {lookup_name!r}."
        )
    rhs_sql, rhs_params = _render_expression_rhs(
        value, table_alias, join_aliases, operand_casts, split
    )
    return WhereNode(template=f"{col_sql} {op} {rhs_sql}", bind_values=rhs_params)


def _in_subquery_node(col_sql: str, value: Any) -> WhereNode:
    """Build ``col IN (SELECT ...)`` from a QuerySet/Subquery ``__in`` value."""
    if hasattr(value, "_build_select"):
        sub_sql, sub_params = value._build_select()
    else:  # Subquery
        sub_sql, sub_params = value.queryset._build_select()
    # Convert the subquery's $N markers to {} placeholders so the outer
    # WhereNode.compile() renumbers them contiguously with the outer params.
    template = re.sub(r"\$\d+", "{}", sub_sql)
    return WhereNode(
        template=f"{col_sql} IN ({template})", bind_values=list(sub_params)
    )


def resolve_lookup_node(
    key: str,
    value: Any,
    table_alias: str | None = None,
    join_aliases: dict[str, str] | None = None,
    annotation_aliases: set[str] | None = None,
    split: KeySplitter | None = None,
    operand_casts: bool = False,
) -> WhereNode:
    """Resolve a filter key into a WhereNode (no param indexing needed).

    Like resolve_lookup() but produces a WhereNode instead of (sql, params).
    The WhereNode holds a template with {} placeholders and bind values.
    Param indexing ($N) happens later during WhereNode.compile().

    Handles F()/expression right-hand sides (rendered inline as a column
    reference) and ``__in`` values that are a QuerySet/Subquery (compiled to
    a ``col IN (SELECT ...)`` subselect). ``operand_casts`` types the literals
    of an expression right-hand side as operands (see ``_rhs_sql``); the query
    compiler asks for it, the CHECK compiler does not.
    """
    _col_name, _col_base, col_sql, lookup_name, lookup = _parse_lookup(
        key, table_alias, join_aliases, annotation_aliases, split
    )

    if lookup_name == "in" and _is_subquery_value(value):
        return _in_subquery_node(col_sql, value)

    if _is_expression(value):
        return _expression_rhs_node(
            col_sql,
            lookup_name,
            value,
            table_alias,
            join_aliases,
            operand_casts,
            split,
        )

    return lookup.to_node(col_sql, value)


def _skip_null_demotion(lookup_name: str, value: Any) -> bool:
    """True when negating this leaf must NOT add an ``OR col IS NULL`` clause.

    Demotion re-includes NULL rows that 3-valued logic would drop from a bare
    ``NOT (...)``. It is WRONG when the positive predicate is already TRUE (not
    UNKNOWN) for NULL rows, i.e.:
      - ``isnull`` — negation is a complete IS NULL / IS NOT NULL.
      - ``exact`` with value ``None`` — this compiles to ``col IS NULL``.
      - ``in`` with an empty list (``FALSE``) or a list containing ``None``
        (already ``... OR col IS NULL``).

    The ``in`` right-hand side is always a list/tuple/set/frozenset here: every
    other iterable is materialized at the filter()/exclude()/Q entry point (see
    ``where.materialize_lookup_value``). A non-collection RHS is a QuerySet or
    Subquery subselect, and both callers bypass demotion for those before
    reaching this function, so it must not suppress demotion on its own.
    """
    if lookup_name == "isnull":
        return True
    if lookup_name == "exact" and value is None:
        return True
    if lookup_name == "in" and isinstance(value, (list, tuple, set, frozenset)):
        return not value or None in value
    return False


def resolve_negated_node(
    key: str,
    value: Any,
    table_alias: str | None = None,
    join_aliases: dict[str, str] | None = None,
    annotation_aliases: set[str] | None = None,
    nullable_columns: set[str] | None = None,
    split: KeySplitter | None = None,
    operand_casts: bool = False,
) -> WhereNode:
    """Resolve a single negated leaf (exclude()/~Q()) into a WhereNode.

    Mirrors Django's isnull demotion: a negated value comparison on a NULLABLE
    column emits ``(NOT (<cond>) OR <col> IS NULL)`` so that rows where the
    column is NULL are still returned (Postgres 3-valued logic would otherwise
    drop them from a bare ``NOT (...)``).

    Demotion applies only when ``col_name`` is in ``nullable_columns``; when the
    set is None (direct call with no model context) or the column is known
    non-nullable, the leaf is negated directly. ``isnull`` lookups and NULL-aware
    ``in`` lists are also negated directly (see ``_skip_null_demotion``).
    """
    col_name, col_base, col_sql, lookup_name, lookup = _parse_lookup(
        key, table_alias, join_aliases, annotation_aliases, split
    )

    # Subquery __in / F()-expression RHS: negate directly, no NULL demotion
    # (their NULL semantics are not a simple column-IS-NULL re-inclusion).
    if lookup_name == "in" and _is_subquery_value(value):
        node = _in_subquery_node(col_sql, value)
        node.negated = True
        return node
    if _is_expression(value):
        node = _expression_rhs_node(
            col_sql,
            lookup_name,
            value,
            table_alias,
            join_aliases,
            operand_casts,
            split,
        )
        node.negated = True
        return node

    positive = lookup.to_node(col_sql, value)

    demote = (
        nullable_columns is not None
        and col_name in nullable_columns
        and not _skip_null_demotion(lookup_name, value)
    )
    if not demote:
        positive.negated = True
        return positive

    positive.negated = True
    null_leaf = WhereNode(template=f"{col_base} IS NULL")
    return WhereNode(connector="OR", children=[positive, null_leaf])


def resolve_exclude_node(
    key: str,
    value: Any,
    table_alias: str | None = None,
    join_aliases: dict[str, str] | None = None,
    annotation_aliases: set[str] | None = None,
    nullable_columns: set[str] | None = None,
    split: KeySplitter | None = None,
    operand_casts: bool = False,
) -> WhereNode:
    """Like resolve_lookup_node but negated (with NULL demotion) for exclude()."""
    return resolve_negated_node(
        key,
        value,
        table_alias,
        join_aliases,
        annotation_aliases,
        nullable_columns,
        split,
        operand_casts,
    )


def resolve_bind_params(key: str, value: Any) -> list[Any]:
    """Extract bind parameter values for a filter key WITHOUT building SQL.

    Fast path for compiled query cache hits — skips all column qualification,
    transform application, and SQL string formatting. Only resolves which
    Lookup class handles this key and calls its bind_params() method.

    Uses rfind to extract lookup name without allocating a split list.
    """
    lookups, _ = _get_registry_snapshots()

    # Find lookup name: last segment after final "__" if it's a known lookup
    sep = key.rfind("__")
    if sep >= 0:
        suffix = key[sep + 2 :]
        if suffix in lookups:
            return lookups[suffix].bind_params(value)

    return lookups["exact"].bind_params(value)


# ---------------------------------------------------------------------------
# Column qualification helper
# ---------------------------------------------------------------------------


def _validate_column_path(col: str) -> None:
    """Reject SQL-unsafe filter/exclude/Q column references (SQL-injection gate).

    Every filter key (``field__lookup``) is split on ``__``; resolve_lookup /
    _parse_lookup strip the recognized lookup/transform suffixes, so only the
    FIELD-PATH portion (e.g. ``author__name`` from ``author__name__icontains``)
    reaches _qualify_column. Each ``__``-separated segment must be a bare
    identifier — letters, digits, or underscore — with no whitespace, quotes,
    parens, operators, comment markers (``--`` / ``/*``), ``;``, ``,``, ``|`` or
    ``*``. This is the SINGLE choke point through which filter(), exclude() AND
    Q() column references flow (via resolve_lookup / _parse_lookup / the *_node
    resolvers), so validating here blocks a crafted key such as
    ``filter(**{"id IS NULL OR 1=1 --__isnull": True})`` from ever reaching SQL,
    while leaving legitimate multi-segment lookups (``author__name__icontains``,
    ``created__year__gte``, ``data__key``) untouched.
    """

    validate_column_path(col, source="filter")


def _qualify_column(
    col: str,
    table_alias: str | None,
    join_aliases: dict[str, str],
    annotation_aliases: set[str] | frozenset[str],
) -> str:
    """Qualify a column name with the correct table alias.

    Handles FK-spanning paths like "author__name" -> "t1.name"
    """
    # SQL-injection gate: validate every user-supplied field path before it is
    # interpolated raw into SQL. Registered annotation aliases are exempt — they
    # were already validated at annotate()/alias() time and are legitimate
    # filter targets (HAVING) that need no re-check.
    if col not in annotation_aliases:
        _validate_column_path(col)

    # Every table and column name emitted here is double-quoted through the one
    # platform quoting authority. Unquoted, a column PostgreSQL reads as a
    # keyword — `order`, `user`, `group`, `end`, `case` are all ordinary domain
    # words — turns the statement into a parse error naming a word the developer
    # will not connect back to their model. This is the ONE place the query
    # compiler turns a field path into a column reference, so quoting here
    # covers WHERE, ORDER BY, GROUP BY and values() at once. It runs on the
    # compile path only: a compiled-SQL cache hit never reaches it. An
    # annotation alias is left alone — it names a SELECT output, not a column,
    # and it was emitted unquoted where it was defined.
    if not table_alias:
        return col if col in annotation_aliases else qi(col)

    # Don't qualify annotation aliases
    if col in annotation_aliases:
        return col

    if "__" in col:
        # Check if it's a FK path: author__name -> t1.name
        parts = col.split("__")
        # Try progressively longer prefixes
        for i in range(len(parts) - 1, 0, -1):
            prefix = "__".join(parts[:i])
            if prefix in join_aliases:
                remainder = parts[i]
                return f"{qi(join_aliases[prefix])}.{qi(remainder)}"
        # Not a join path — treat as plain column
        return f"{qi(table_alias)}.{qi(col)}"
    else:
        return f"{qi(table_alias)}.{qi(col)}"


# ---------------------------------------------------------------------------
# Public API for listing available lookups/transforms
# ---------------------------------------------------------------------------


def get_lookup(name: str) -> Lookup | None:
    """Get a registered lookup by name."""
    return _lookup_registry.get(name)


def get_transform(name: str) -> Transform | None:
    """Get a registered transform by name."""
    return _transform_registry.get(name)


def list_lookups() -> list[str]:
    """List all registered lookup names."""
    return sorted(_lookup_registry.names())


def list_transforms() -> list[str]:
    """List all registered transform names."""
    return sorted(_transform_registry.names())


# The two tables a key parse reads before it reaches either registry, pinned.
# ``key_is_value_dependent`` asks the first about every keyword condition of
# every filter(), and the F()-right-hand-side operator table is read once per
# resolved comparison. Both are decided at import and never rebound; the
# registries themselves are pinned by their own declaration above.
pin_constants(globals(), ("_VALUE_DEPENDENT_LOOKUPS", "_F_RHS_OPS"))
