"""
PostgreSQL-specific extensions for HyperDjango.

Replaces django.contrib.postgres with native HyperDjango implementations.

Provides:
- Field types: ArrayField, HStoreField, JSONBField
- Full-text search: SearchVector, SearchQuery, SearchRank, SearchHeadline
- Trigram similarity: TrigramSimilarity, TrigramDistance, TrigramWordSimilarity, TrigramWordDistance
- Vector distance (pgvector): CosineDistance, L2Distance, MaxInnerProduct, L1Distance
- Array lookups: ArrayContains, ArrayContainedBy, ArrayOverlap, ArrayLength, ArrayIndex
- Aggregates: ArrayAgg, JSONBAgg, StringAgg, BitAnd, BitOr, BoolAnd, BoolOr
- Range types: IntegerRange, BigIntegerRange, DecimalRange, DateRange, DateTimeRange
- Constraints: an exclusion constraint is declared on the model,
  ``Meta.constraints = [Exclude(...)]`` (``hyperdjango.constraints.Exclude``),
  which ``hyper setup``, the migration diff and the additive repair all read
- Indexes: GinIndex, GistIndex, BrinIndex, HashIndex, SpGistIndex, BTreeIndex

Usage:
    from hyperdjango.postgres import (
        ArrayField, SearchVector, SearchQuery, SearchRank,
        TrigramSimilarity, ArrayAgg, StringAgg, IntegerRange,
        ArrayContains, ArrayOverlap, GinIndex, GistIndex,
    )
"""

import math
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar

from hyperdjango.expressions import ColumnScope, Expression
from hyperdjango.lookups import Lookup, register_lookup
from hyperdjango.sqlident import escape_sql_literal, qi, validate_identifier

# ---------------------------------------------------------------------------
# Field Types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ArrayField:
    """PostgreSQL array field -- stores typed arrays (int[], text[], etc.)."""

    base_type: str = "text"
    size: int | None = None
    default: list | None = None

    @property
    def db_type(self) -> str:
        type_map: dict[str, str] = {
            "int": "integer[]",
            "integer": "integer[]",
            "bigint": "bigint[]",
            "smallint": "smallint[]",
            "text": "text[]",
            "varchar": "varchar[]",
            "uuid": "uuid[]",
            "float": "double precision[]",
            "double precision": "double precision[]",
            "bool": "boolean[]",
            "boolean": "boolean[]",
            "date": "date[]",
            "timestamp": "timestamp[]",
            "timestamptz": "timestamptz[]",
            "numeric": "numeric[]",
            "inet": "inet[]",
            "cidr": "cidr[]",
            "jsonb": "jsonb[]",
        }
        return type_map.get(self.base_type, f"{self.base_type}[]")

    @property
    def create_sql(self) -> str:
        """SQL fragment for CREATE TABLE column definition."""
        sql = self.db_type
        if self.default is not None:
            escaped_values = [str(v).replace("'", "''") for v in self.default]
            sql += f" DEFAULT '{{{','.join(escaped_values)}}}'"
        return sql


@dataclass(slots=True)
class HStoreField:
    """PostgreSQL hstore field -- key/value text pairs."""

    default: dict[str, str] | None = None

    @property
    def db_type(self) -> str:
        return "hstore"


@dataclass(slots=True)
class JSONBField:
    """PostgreSQL jsonb field with GIN indexing support."""

    default: object = None

    @property
    def db_type(self) -> str:
        return "jsonb"


# ---------------------------------------------------------------------------
# Full-Text Search
# ---------------------------------------------------------------------------


def _validate_field_name(name: str) -> None:
    """Reject field names with dangerous characters — prevents SQL injection.

    Thin adapter over the shared identifier authority (kept because it has many
    call sites in this module).
    """
    validate_identifier(name, kind="column", source="postgres")


def _column_sql(field: str, qualified: str | None) -> str:
    """The column reference a search expression renders for ``field``.

    Bare (``"title"``) while the statement has one table; once the query
    compiler has bound the expression to the statement's tables
    (``Expression.qualify``) the reference it produced — ``"articles"."title"``
    beside a join, ``"t1"."name"`` for ``author__name`` — which came from the
    compiler's own qualifier and quoting.
    """
    if qualified is not None:
        return qualified
    _validate_field_name(field)
    return f'"{field}"'


_SEARCH_WEIGHTS = frozenset({"A", "B", "C", "D"})

# The full-text and trigram expressions name columns as strings, and render
# them bare. Beside a joined table (select_related, an ordering or a filter
# across a foreign key) a bare "title" or "id" is ambiguous, or silently reads
# the joined table's column of that name; so each takes part in
# Expression.qualify like F and the aggregates do, and names its columns
# through column_paths() so a traversal (SearchVector(["author__name"])) gets
# its join. ``qualified`` is set only by qualify().


@dataclass(slots=True)
class SearchVector(Expression):
    """PostgreSQL full-text search vector — ORM Expression.

    Generates: to_tsvector('config', COALESCE("field", '')) || ...
    No bind parameters (field names + config are structural).

    Usage:
        vector = SearchVector(["title", "body"], config="english")
        qs.annotate(rank=SearchRank(vector, query))
    """

    fields: list[str]
    config: str = "english"
    weight: str | None = None
    qualified: tuple[str, ...] | None = None
    #: One weight per field (``""`` for none), in place of the one ``weight``
    #: for all of them — what a :class:`SearchSpec` with ``weights`` renders.
    field_weights: tuple[str, ...] = ()

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        if not self.fields:
            raise ValueError("SearchVector requires at least one field")
        if self.field_weights and len(self.field_weights) != len(self.fields):
            raise ValueError("SearchVector.field_weights needs one entry per field")
        escaped_config = self.config.replace("'", "''")
        parts: list[str] = []
        qualified = self.qualified
        for i, f in enumerate(self.fields):
            col = _column_sql(f, None if qualified is None else qualified[i])
            expr = f"to_tsvector('{escaped_config}', COALESCE({col}, ''))"
            weight = self.field_weights[i] if self.field_weights else self.weight
            if weight:
                # Weight must be A, B, C, or D
                if weight not in _SEARCH_WEIGHTS:
                    raise ValueError(f"Invalid weight: {weight!r} (must be A/B/C/D)")
                expr = f"setweight({expr}, '{weight}')"
            parts.append(expr)
        return " || ".join(parts), []

    @property
    def default_alias(self) -> str:
        return "search_vector"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=tuple(scope.column(f) for f in self.fields))

    def column_paths(self) -> list[str]:
        return list(self.fields)

    @property
    def contains_aggregate(self) -> bool:
        return False


_TSQUERY_FUNC_MAP: frozendict[str, str] = frozendict(
    {
        "plain": "plainto_tsquery",
        "phrase": "phraseto_tsquery",
        "raw": "to_tsquery",
        "websearch": "websearch_to_tsquery",
    }
)


@dataclass(slots=True)
class SearchQuery(Expression):
    """PostgreSQL full-text search query — ORM Expression.

    Generates: plainto_tsquery('config', $N)
    The query text is a bind parameter (safe from injection).

    Usage:
        query = SearchQuery("python tutorial", search_type="websearch")
    """

    query: str
    config: str = "english"
    search_type: str = "plain"

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        escaped_config = self.config.replace("'", "''")
        func = _TSQUERY_FUNC_MAP.get(self.search_type, "plainto_tsquery")
        return f"{func}('{escaped_config}', ${param_offset + 1})", [self.query]

    @property
    def default_alias(self) -> str:
        return "search_query"

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class SearchRank(Expression):
    """PostgreSQL ts_rank — ORM Expression.

    Composes SearchVector + SearchQuery with proper parameter tracking.

    Usage:
        rank = SearchRank(
            SearchVector(["title", "body"]),
            SearchQuery("python"),
        )
        results = await Article.objects.annotate(rank=rank).order_by("-rank").all()
    """

    vector: SearchVector
    query: SearchQuery
    weights: list[float] | None = None
    normalization: int = 0

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        vector_sql, vector_params = self.vector.as_sql(param_offset)
        query_sql, query_params = self.query.as_sql(param_offset + len(vector_params))
        all_params = vector_params + query_params

        rank_args = []
        if self.weights:
            # Coerce to float before interpolation. The type hint is list[float]
            # but Python does not enforce it; a str element would otherwise embed
            # raw into the SQL array literal (injection). float() rejects anything
            # non-numeric with a clear ValueError.
            weights_sql = "'{" + ",".join(str(float(w)) for w in self.weights) + "}'"
            rank_args.append(weights_sql)
        rank_args.append(vector_sql)
        rank_args.append(query_sql)
        if self.normalization:
            # Coerce to int for the same reason (declared int, not enforced).
            rank_args.append(str(int(self.normalization)))

        return f"ts_rank({', '.join(rank_args)})", all_params

    @property
    def default_alias(self) -> str:
        return "search_rank"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, vector=self.vector.qualify(scope))

    def column_paths(self) -> list[str]:
        return self.vector.column_paths()

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class SearchHeadline(Expression):
    """PostgreSQL ts_headline — highlighted search results, ORM Expression.

    Usage:
        headline = SearchHeadline("body", query, start_sel="<mark>", stop_sel="</mark>")
        results = await Article.objects.annotate(snippet=headline).all()
    """

    field: str
    query: SearchQuery
    config: str = "english"
    start_sel: str = "<b>"
    stop_sel: str = "</b>"
    max_words: int = 35
    min_words: int = 15
    max_fragments: int = 0
    qualified: str | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        escaped_config = self.config.replace("'", "''")
        escaped_start = self.start_sel.replace("'", "''")
        escaped_stop = self.stop_sel.replace("'", "''")
        # Enforce int types to prevent injection via options string
        max_w = int(self.max_words)
        min_w = int(self.min_words)
        max_f = int(self.max_fragments)
        options = (
            f"StartSel={escaped_start}, StopSel={escaped_stop}, "
            f"MaxWords={max_w}, MinWords={min_w}, "
            f"MaxFragments={max_f}"
        )
        query_sql, query_params = self.query.as_sql(param_offset)
        return (
            f"ts_headline('{escaped_config}', {col}, {query_sql}, '{options}')",
            query_params,
        )

    @property
    def default_alias(self) -> str:
        return "search_headline"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class SearchMatch(Expression):
    """PostgreSQL full-text match: vector @@ query — ORM Expression.

    Use in WHERE clauses via where_raw() or as a filter expression.

    Usage:
        match = SearchMatch(
            SearchVector(["title", "body"]),
            SearchQuery("python web"),
        )
        # Get SQL for where_raw:
        sql, params = match.as_sql(param_offset=0)
    """

    vector: SearchVector
    query: SearchQuery

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        vector_sql, vector_params = self.vector.as_sql(param_offset)
        query_sql, query_params = self.query.as_sql(param_offset + len(vector_params))
        return f"({vector_sql}) @@ ({query_sql})", vector_params + query_params

    @property
    def default_alias(self) -> str:
        return "search_match"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, vector=self.vector.qualify(scope))

    def column_paths(self) -> list[str]:
        return self.vector.column_paths()

    @property
    def contains_aggregate(self) -> bool:
        return False


#: The lowest ``SearchSpec.trigram_threshold``: pg_trgm's default
#: ``pg_trgm.word_similarity_threshold``. The fuzzy match is served by a
#: trigram index only through the ``%>`` operator, and that operator applies
#: the server's threshold before any other condition is read; a declared
#: threshold below it would quietly return only the rows at or above the
#: server's, so it is refused instead.
TRIGRAM_THRESHOLD_FLOOR = 0.6

#: The operator class of the GIN index each trigram column of a
#: :class:`SearchSpec` gets: it serves ``%>`` (word similarity).
TRIGRAM_OPCLASS = "gin_trgm_ops"


def _threshold_sql(threshold: float) -> str:
    """A validated threshold as a SQL literal (its shortest exact text)."""
    return repr(float(threshold))


@dataclass(frozen=True, slots=True)
class SearchSpec:
    """A model's search, declared once: ``Meta.search``.

    PostgreSQL uses an expression index only for a query that states the
    identical expression. Written twice — an index in ``Meta.indexes`` and a
    ``to_tsvector(...)`` in a handler — the two drift (a ``COALESCE`` on one
    side, a different concatenation on the other) and every search becomes a
    sequential scan with nothing to say so. Declared here, the GIN index
    ``hyper setup`` creates (``idx_<table>_search``) and the match
    ``QuerySet.search()`` filters by are rendered from the one
    :class:`SearchVector` this spec builds, so they cannot differ::

        class Post(Model):
            class Meta:
                search = SearchSpec(fields=("title", "text"), weights={"title": "A"})

        hits = Post.objects.search(q).order_by("-rank", "-id")

    ``fields`` are text columns of the model; ``weights`` optionally gives a
    field a rank weight (A–D); ``config`` is the text-search configuration.

    **Fuzzy (trigram) part.** ``trigram=("title",)`` names the columns a
    misspelt search should still find. Each gets a pg_trgm GIN index
    (``idx_<table>_trgm_<column>``, ``gin_trgm_ops``), and a plain-mode
    ``search()`` matches a row when the full-text document matches OR a word
    of a trigram column is at least ``trigram_threshold`` similar to the
    search text (``word_similarity``, rendered as the ``%>`` operator the
    index serves). The metric is word similarity, not whole-string
    ``similarity``: a short search against a long title scores the title's
    length against it — ``similarity('login', 'Login page returns 500
    error')`` is 0.21, below pg_trgm's own 0.3 default for an exact word —
    while ``word_similarity`` scores the best-matching stretch of the title:
    1.0 for the word, 0.7 for ``pasword`` against ``password``, 0 for an
    unrelated title. ``trigram_threshold`` is at least 0.6
    (:data:`TRIGRAM_THRESHOLD_FLOOR`).

    The rank ``search()`` annotates is then ``ts_rank`` plus the best word
    similarity of the trigram columns that reach the threshold (below it,
    0). Both parts read on the same scale — ``ts_rank`` of one weight-A hit
    is 0.61, of a body hit 0.06, a word similarity 0.6–1.0 — so a word
    present in the title scores both parts and comes first, a misspelling
    of a title word next, and a word found only in the body after them.
    Summed, a fuzzy hit is ordered among the full-text hits rather than
    behind every one of them (full-text first would bury a near-certain
    title correction under every passing mention in a body); the part below
    the threshold counts 0 so an unrelated title's stray trigrams cannot
    reorder the full-text hits. The other modes (``websearch``,
    ``phrase``, ``raw``) are query languages — a ``-word`` exclusion, a
    phrase — that a trigram match cannot honour, so they stay exact
    full-text matches.
    """

    fields: tuple[str, ...]
    config: str = "english"
    weights: dict[str, str] = field(default_factory=dict)
    trigram: tuple[str, ...] = ()
    trigram_threshold: float = TRIGRAM_THRESHOLD_FLOOR

    def __post_init__(self) -> None:
        if not self.fields:
            raise ValueError("SearchSpec needs at least one field")
        for name in self.fields:
            _validate_field_name(name)
        if len(set(self.fields)) != len(self.fields):
            raise ValueError(f"SearchSpec names a field twice: {self.fields!r}")
        # A text search configuration, optionally schema-qualified
        # (pg_catalog.english); each part by the one identifier rule.
        config_parts = self.config.split(".")
        if len(config_parts) > 2:
            raise ValueError(f"SearchSpec config {self.config!r} is not a config name")
        for part in config_parts:
            validate_identifier(
                part,
                kind="search_config",
                source=f"SearchSpec config {self.config!r}",
                lowercase=True,
            )
        for name, weight in self.weights.items():
            if name not in self.fields:
                raise ValueError(f"SearchSpec weights {name!r}, not one of its fields")
            if weight not in _SEARCH_WEIGHTS:
                raise ValueError(f"SearchSpec weight {weight!r} is not A, B, C or D")
        if isinstance(self.trigram, str):
            raise TypeError(
                f"SearchSpec trigram is a tuple of column names, got the string "
                f"{self.trigram!r} (write trigram=({self.trigram!r},))"
            )
        for name in self.trigram:
            _validate_field_name(name)
        if len(set(self.trigram)) != len(self.trigram):
            raise ValueError(
                f"SearchSpec trigram names a field twice: {self.trigram!r}"
            )
        threshold = self.trigram_threshold
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise TypeError(
                f"SearchSpec trigram_threshold is a number, got "
                f"{type(threshold).__name__}"
            )
        if not (TRIGRAM_THRESHOLD_FLOOR <= threshold <= 1.0):
            raise ValueError(
                f"SearchSpec trigram_threshold {threshold!r} is outside "
                f"[{TRIGRAM_THRESHOLD_FLOOR}, 1.0]: the trigram index is read "
                f"through pg_trgm's %> operator, which first applies "
                f"pg_trgm.word_similarity_threshold (default "
                f"{TRIGRAM_THRESHOLD_FLOOR}), so a lower threshold could not be "
                f"honoured"
            )

    def vector(self) -> SearchVector:
        """The document vector the index holds and every query compares."""
        return SearchVector(
            list(self.fields),
            config=self.config,
            field_weights=tuple(self.weights.get(f, "") for f in self.fields)
            if self.weights
            else (),
        )

    def index_expression(self) -> str:
        """The GIN index's expression — the vector over the bare columns."""
        return f"({self.vector().as_sql()[0]})"

    def index_name(self, table: str) -> str:
        """The full-text GIN index's name."""
        return f"idx_{table}_search"

    def trigram_index_name(self, table: str, column: str) -> str:
        """The name of the trigram GIN index on ``column``."""
        return f"idx_{table}_trgm_{column}"

    def query(self, text: str, mode: str = "plain") -> SearchQuery:
        """``text`` as a tsquery in this spec's configuration."""
        if mode not in _TSQUERY_FUNC_MAP:
            raise ValueError(
                f"search mode {mode!r} is not one of {sorted(_TSQUERY_FUNC_MAP)}"
            )
        return SearchQuery(text, config=self.config, search_type=mode)

    def fuzzy(self, mode: str) -> bool:
        """Whether a search in ``mode`` includes the trigram part."""
        return bool(self.trigram) and mode == "plain"

    def matches(self, text: str, mode: str = "plain") -> SearchCondition:
        """The rows matching ``text`` — a condition ``filter()`` takes."""
        return SearchCondition(self, self.query(text, mode), self.fuzzy(mode))

    def rank(self, text: str, mode: str = "plain") -> SearchRank:
        """How well a row's document matches ``text`` (``ts_rank``)."""
        return SearchRank(self.vector(), self.query(text, mode))

    def score(self, text: str, mode: str = "plain") -> SearchRank | SearchScore:
        """The rank ``search()`` orders by: :meth:`rank`, plus the trigram
        part's word similarity when the search is fuzzy."""
        if not self.fuzzy(mode):
            return self.rank(text, mode)
        return SearchScore(
            self.rank(text, mode), self.trigram, float(self.trigram_threshold)
        )


@dataclass(slots=True)
class SearchScore(Expression):
    """A fuzzy search's rank: ``ts_rank`` plus the best word similarity of
    the trigram columns that reach the threshold (see :class:`SearchSpec`).

    The search text is bound once, as the rank's own query parameter, and
    every word similarity names that same parameter.
    """

    rank: SearchRank
    trigram: tuple[str, ...]
    threshold: float
    qualified: tuple[str, ...] | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        rank_sql, params = self.rank.as_sql(param_offset)
        # The query text is the rank's last (and only) bound value.
        text_ref = f"${param_offset + len(params)}"
        threshold = _threshold_sql(self.threshold)
        parts: list[str] = []
        qualified = self.qualified
        for i, column in enumerate(self.trigram):
            col = _column_sql(column, None if qualified is None else qualified[i])
            similar = f"word_similarity({text_ref}, {col})"
            parts.append(
                f"CASE WHEN {similar} >= {threshold} THEN {similar} ELSE 0 END"
            )
        fuzzy = parts[0] if len(parts) == 1 else f"GREATEST({', '.join(parts)})"
        return f"({rank_sql} + {fuzzy})", params

    @property
    def default_alias(self) -> str:
        return "search_score"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(
            self,
            rank=self.rank.qualify(scope),
            qualified=tuple(scope.column(c) for c in self.trigram),
        )

    def column_paths(self) -> list[str]:
        return [*self.rank.column_paths(), *self.trigram]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class SearchCondition:
    """The match of a :class:`SearchSpec`, given to ``filter()`` or
    ``exclude()`` as a positional argument: ``<vector> @@ <tsquery>``, and
    when ``fuzzy``, OR ``<column> %> <text>`` with the declared threshold for
    each trigram column.

    Every column is qualified by the queried table and each part is the
    expression its index holds, so the planner can serve the whole condition
    from the indexes (a BitmapOr of the full-text and trigram indexes).
    """

    spec: SearchSpec
    query: SearchQuery
    fuzzy: bool = False

    def template(self, table: str) -> str:
        """The condition as a ``where_raw`` template (one ``{idx}`` per
        entry of :attr:`values`)."""
        vector = replace(
            self.spec.vector(),
            qualified=tuple(f"{qi(table)}.{qi(f)}" for f in self.spec.fields),
        )
        query_sql, _ = self.query.as_sql(0)
        match = f"({vector.as_sql()[0]}) @@ {query_sql.replace('$1', '{idx}')}"
        if not self.fuzzy:
            return match
        threshold = _threshold_sql(self.spec.trigram_threshold)
        arms = [match]
        for column in self.spec.trigram:
            col = f"{qi(table)}.{qi(column)}"
            # ``%>`` is what the trigram index serves; the explicit bound holds
            # the declared threshold when it is above the server's.
            arms.append(
                f"({col} %> {{idx}} AND word_similarity({{idx}}, {col}) >= {threshold})"
            )
        return "(" + " OR ".join(arms) + ")"

    @property
    def values(self) -> tuple[str, ...]:
        count = 1 + 2 * len(self.spec.trigram) if self.fuzzy else 1
        return (self.query.query,) * count


# ---------------------------------------------------------------------------
# Trigram Similarity (pg_trgm extension)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TrigramSimilarity(Expression):
    """PostgreSQL pg_trgm similarity score (0.0 to 1.0) �� ORM Expression.

    Usage:
        results = await Article.objects.annotate(
            sim=TrigramSimilarity("title", "pythn"),
        ).filter(sim__gt=0.15).order_by("-sim").all()
    """

    field: str
    value: str
    qualified: str | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        return f"similarity({col}, ${param_offset + 1})", [self.value]

    @property
    def default_alias(self) -> str:
        return f"{self.field}_similarity"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class TrigramDistance(Expression):
    """PostgreSQL pg_trgm distance (1 - similarity) — ORM Expression."""

    field: str
    value: str
    qualified: str | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        return f"({col} <-> ${param_offset + 1})", [self.value]

    @property
    def default_alias(self) -> str:
        return f"{self.field}_distance"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class TrigramWordSimilarity(Expression):
    """PostgreSQL pg_trgm word_similarity — best match within text, ORM Expression."""

    field: str
    value: str
    qualified: str | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        return f"word_similarity(${param_offset + 1}, {col})", [self.value]

    @property
    def default_alias(self) -> str:
        return f"{self.field}_word_similarity"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class TrigramWordDistance(Expression):
    """PostgreSQL pg_trgm word distance (1 - word_similarity) — ORM Expression."""

    field: str
    value: str
    qualified: str | None = None

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        return f"(${param_offset + 1} <<-> {col})", [self.value]

    @property
    def default_alias(self) -> str:
        return f"{self.field}_word_distance"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# Vector distance (pgvector extension)
# ---------------------------------------------------------------------------

#: pgvector's largest ``vector`` dimension (``VECTOR_MAX_DIM``): a longer query
#: vector can never be compared with a column and is refused before it is
#: formatted or sent.
VECTOR_MAX_DIMENSIONS = 16000


def _vector_literal(vector: list[float] | tuple[float, ...], source: str) -> str:
    """pgvector's text form of ``vector``, bound as one parameter.

    Refused by name: a vector that is empty, longer than pgvector allows, or
    holds a non-number or a non-finite number (pgvector refuses NaN and
    infinity, so the statement would fail at the server with no hint of which
    argument was wrong). ``repr`` of a float is its shortest exact text, so
    the server parses the same float the caller holds.
    """
    if not isinstance(vector, (list, tuple)):
        raise TypeError(
            f"{source}: the query vector is a list or tuple of floats, got "
            f"{type(vector).__name__}"
        )
    size = len(vector)
    if size == 0 or size > VECTOR_MAX_DIMENSIONS:
        raise ValueError(
            f"{source}: the query vector has {size} dimensions; pgvector takes "
            f"1 to {VECTOR_MAX_DIMENSIONS}"
        )
    parts: list[str] = []
    for v in vector:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise TypeError(
                f"{source}: vector components are numbers, got {type(v).__name__}"
            )
        f = float(v)
        if not math.isfinite(f):
            raise ValueError(f"{source}: vector components are finite, got {f!r}")
        parts.append(repr(f))
    return "[" + ",".join(parts) + "]"


# Each distance renders exactly the operator of one pgvector operator class,
# so ordering by it (``annotate(d=CosineDistance(...)).order_by("d")``) is the
# ordering an HNSW or IVFFlat index built with that class serves: a
# ``VectorField(index_ops="vector_cosine_ops")`` column is searched through its
# index by ``CosineDistance``, a ``vector_l2_ops`` one by ``L2Distance``. The
# query vector is one bound parameter, so every query vector shares one
# statement and one compiled-SQL cache entry.


@dataclass(slots=True)
class _VectorDistance(Expression):
    field: str
    vector: list[float] | tuple[float, ...]
    qualified: str | None = None
    #: The query vector's pgvector text, formatted and checked once; a
    #: qualified copy (``qualify``) carries it rather than formatting again.
    literal: str = field(default="", repr=False)

    operator: ClassVar[str] = ""
    opclass: ClassVar[str] = ""
    alias_suffix: ClassVar[str] = ""

    def __post_init__(self) -> None:
        if not self.literal:
            _validate_field_name(self.field.replace("__", "_"))
            self.literal = _vector_literal(self.vector, type(self).__name__)

    def as_sql(self, param_offset: int = 0) -> tuple[str, list[object]]:
        col = _column_sql(self.field, self.qualified)
        return (
            f"({col} {self.operator} ${param_offset + 1}::vector)",
            [self.literal],
        )

    @property
    def default_alias(self) -> str:
        return f"{self.field.replace('__', '_')}_{self.alias_suffix}"

    def qualify(self, scope: ColumnScope) -> Expression:
        return replace(self, qualified=scope.column(self.field))

    def column_paths(self) -> list[str]:
        return [self.field]

    @property
    def contains_aggregate(self) -> bool:
        return False


@dataclass(slots=True)
class CosineDistance(_VectorDistance):
    """Cosine distance ``col <=> vector`` (0 identical .. 2 opposite).

    Served by an index built with ``vector_cosine_ops`` (VectorField's default)::

        nearest = await Article.objects.annotate(
            distance=CosineDistance("embedding", query_vec),
        ).order_by("distance").limit(10).all()
    """

    operator: ClassVar[str] = "<=>"
    opclass: ClassVar[str] = "vector_cosine_ops"
    alias_suffix: ClassVar[str] = "cosine_distance"


@dataclass(slots=True)
class L2Distance(_VectorDistance):
    """Euclidean distance ``col <-> vector``; index opclass ``vector_l2_ops``."""

    operator: ClassVar[str] = "<->"
    opclass: ClassVar[str] = "vector_l2_ops"
    alias_suffix: ClassVar[str] = "l2_distance"


@dataclass(slots=True)
class MaxInnerProduct(_VectorDistance):
    """NEGATIVE inner product ``col <#> vector``; index opclass ``vector_ip_ops``.

    pgvector negates the inner product so that ascending order is most similar
    first, like the other distances; the similarity is ``-value``.
    """

    operator: ClassVar[str] = "<#>"
    opclass: ClassVar[str] = "vector_ip_ops"
    alias_suffix: ClassVar[str] = "max_inner_product"


@dataclass(slots=True)
class L1Distance(_VectorDistance):
    """Taxicab distance ``col <+> vector``; index opclass ``vector_l1_ops``
    (HNSW only, pgvector 0.7 and later)."""

    operator: ClassVar[str] = "<+>"
    opclass: ClassVar[str] = "vector_l1_ops"
    alias_suffix: ClassVar[str] = "l1_distance"


# ---------------------------------------------------------------------------
# Array Lookups
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ArrayContains:
    """Array contains lookup: @> operator.

    Usage: filter(tags__contains=[1, 2])  ->  tags @> ARRAY[1, 2]
    """

    column: str
    values: list

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} @> ${{param}}"


@dataclass(slots=True)
class ArrayContainedBy:
    """Array contained-by lookup: <@ operator.

    Usage: filter(tags__contained_by=[1, 2, 3])  ->  tags <@ ARRAY[1, 2, 3]
    """

    column: str
    values: list

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} <@ ${{param}}"


@dataclass(slots=True)
class ArrayOverlap:
    """Array overlap lookup: && operator.

    Usage: filter(tags__overlap=[1, 2])  ->  tags && ARRAY[1, 2]
    """

    column: str
    values: list

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} && ${{param}}"


@dataclass(slots=True)
class ArrayLength:
    """Array length function.

    Usage: annotate(tag_count=ArrayLength("tags"))  ->  array_length(tags, 1)
    """

    column: str
    dimension: int = 1

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"array_length({self.column}, {self.dimension})"


@dataclass(slots=True)
class ArrayIndex:
    """Array index access.

    Usage: annotate(first_tag=ArrayIndex("tags", 1))  ->  tags[1]
    Note: PostgreSQL arrays are 1-indexed.
    """

    column: str
    index: int

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column}[{self.index}]"


@dataclass(slots=True)
class ArrayRemove:
    """PostgreSQL array_remove -- remove all occurrences of a value."""

    column: str
    value: object

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"array_remove({self.column}, ${{param}})"


@dataclass(slots=True)
class ArrayAppend:
    """PostgreSQL array_append -- add element to end."""

    column: str
    value: object

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"array_append({self.column}, ${{param}})"


@dataclass(slots=True)
class ArrayPrepend:
    """PostgreSQL array_prepend -- add element to beginning."""

    column: str
    value: object

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"array_prepend(${{param}}, {self.column})"


@dataclass(slots=True)
class ArrayCat:
    """PostgreSQL array_cat -- concatenate two arrays."""

    column: str
    other_column: str

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        _validate_field_name(self.other_column)
        return f'array_cat("{self.column}", "{self.other_column}")'


@dataclass(slots=True)
class ArrayPosition:
    """PostgreSQL array_position -- find index of value in array."""

    column: str
    value: object

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"array_position({self.column}, ${{param}})"


@dataclass(slots=True)
class Unnest:
    """PostgreSQL unnest -- expand array to rows."""

    column: str

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"unnest({self.column})"


# ---------------------------------------------------------------------------
# Aggregate Functions
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ArrayAgg:
    """PostgreSQL array_agg() aggregate."""

    field: str
    distinct: bool = False
    ordering: str | None = None
    filter_condition: str | None = None
    default: list | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        expr = f"DISTINCT {self.field}" if self.distinct else self.field
        if self.ordering:
            expr = f"{expr} ORDER BY {self.ordering}"  # sql-raw: developer-supplied ORDER BY expression
        sql = f"array_agg({expr})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"  # sql-raw: developer-supplied WHERE expression
        if self.default is not None:
            # Render the array literal, then escape it as a single SQL string
            # literal so a value carrying a quote can't break out (mirrors
            # StringAgg's escape_sql_literal discipline — ArrayAgg had drifted).
            inner = ",".join(str(v) for v in self.default)
            default_str = "'" + escape_sql_literal("{" + inner + "}") + "'"
            sql = f"COALESCE({sql}, {default_str})"
        return sql


@dataclass(slots=True)
class JSONBAgg:
    """PostgreSQL jsonb_agg() aggregate."""

    field: str
    distinct: bool = False
    ordering: str | None = None
    filter_condition: str | None = None
    default: str | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        expr = f"DISTINCT {self.field}" if self.distinct else self.field
        if self.ordering:
            expr = f"{expr} ORDER BY {self.ordering}"  # sql-raw: developer-supplied ORDER BY expression
        sql = f"jsonb_agg({expr})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"  # sql-raw: developer-supplied WHERE expression
        if self.default is not None:
            # Escape the default JSON literal so a quote can't break out of the
            # string (mirrors StringAgg; JSONBAgg had drifted to a raw embed).
            sql = f"COALESCE({sql}, '{escape_sql_literal(self.default)}'::jsonb)"
        return sql


@dataclass(slots=True)
class StringAgg:
    """PostgreSQL string_agg() aggregate."""

    field: str
    delimiter: str = ", "
    distinct: bool = False
    ordering: str | None = None
    filter_condition: str | None = None
    default: str | None = None

    def as_sql(self) -> str:

        _validate_field_name(self.field)
        expr = f"DISTINCT {self.field}" if self.distinct else self.field
        # ordering/filter_condition are raw SQL expression fragments by contract
        # (e.g. "created ASC", "active = true") — the sanctioned developer hatch.
        if self.ordering:
            expr = f"{expr} ORDER BY {self.ordering}"  # sql-raw: developer-supplied ORDER BY expression
        # delimiter/default are quoted string LITERALS — escape ' so they can't
        # break out of the literal.
        sql = f"string_agg({expr}, '{escape_sql_literal(self.delimiter)}')"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"  # sql-raw: developer-supplied WHERE expression
        if self.default is not None:
            sql = f"COALESCE({sql}, '{escape_sql_literal(self.default)}')"
        return sql


@dataclass(slots=True)
class BitAnd:
    """PostgreSQL bit_and() aggregate."""

    field: str
    filter_condition: str | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        sql = f"bit_and({self.field})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"
        return sql


@dataclass(slots=True)
class BitOr:
    """PostgreSQL bit_or() aggregate."""

    field: str
    filter_condition: str | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        sql = f"bit_or({self.field})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"
        return sql


@dataclass(slots=True)
class BoolAnd:
    """PostgreSQL bool_and() aggregate."""

    field: str
    filter_condition: str | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        sql = f"bool_and({self.field})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"
        return sql


@dataclass(slots=True)
class BoolOr:
    """PostgreSQL bool_or() aggregate."""

    field: str
    filter_condition: str | None = None

    def as_sql(self) -> str:
        _validate_field_name(self.field)
        sql = f"bool_or({self.field})"
        if self.filter_condition:
            sql = f"{sql} FILTER (WHERE {self.filter_condition})"
        return sql


# ---------------------------------------------------------------------------
# Range Types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class IntegerRange:
    """PostgreSQL int4range."""

    lower: int | None = None
    upper: int | None = None
    bounds: str = "[)"

    def as_sql(self) -> str:
        lower_str = str(self.lower) if self.lower is not None else "NULL"
        upper_str = str(self.upper) if self.upper is not None else "NULL"
        return f"int4range({lower_str}, {upper_str}, '{self.bounds}')"

    @property
    def db_type(self) -> str:
        return "int4range"

    def contains(self, value: int) -> str:
        return f"int4range({self.lower}, {self.upper}, '{self.bounds}') @> {value}"


@dataclass(slots=True)
class BigIntegerRange:
    """PostgreSQL int8range."""

    lower: int | None = None
    upper: int | None = None
    bounds: str = "[)"

    def as_sql(self) -> str:
        lower_str = str(self.lower) if self.lower is not None else "NULL"
        upper_str = str(self.upper) if self.upper is not None else "NULL"
        return f"int8range({lower_str}, {upper_str}, '{self.bounds}')"

    @property
    def db_type(self) -> str:
        return "int8range"


@dataclass(slots=True)
class DecimalRange:
    """PostgreSQL numrange."""

    lower: float | None = None
    upper: float | None = None
    bounds: str = "[)"

    def as_sql(self) -> str:
        lower_str = str(self.lower) if self.lower is not None else "NULL"
        upper_str = str(self.upper) if self.upper is not None else "NULL"
        return f"numrange({lower_str}, {upper_str}, '{self.bounds}')"

    @property
    def db_type(self) -> str:
        return "numrange"


@dataclass(slots=True)
class DateRange:
    """PostgreSQL daterange."""

    lower: object = None
    upper: object = None
    bounds: str = "[)"

    def as_sql(self) -> str:
        lower_str = f"'{self.lower}'" if self.lower is not None else "NULL"
        upper_str = f"'{self.upper}'" if self.upper is not None else "NULL"
        return f"daterange({lower_str}, {upper_str}, '{self.bounds}')"

    @property
    def db_type(self) -> str:
        return "daterange"


@dataclass(slots=True)
class DateTimeRange:
    """PostgreSQL tstzrange (timestamp with time zone range)."""

    lower: object = None
    upper: object = None
    bounds: str = "[)"

    def as_sql(self) -> str:
        lower_str = f"'{self.lower}'" if self.lower is not None else "NULL"
        upper_str = f"'{self.upper}'" if self.upper is not None else "NULL"
        return f"tstzrange({lower_str}, {upper_str}, '{self.bounds}')"

    @property
    def db_type(self) -> str:
        return "tstzrange"


# ---------------------------------------------------------------------------
# Range Lookups
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RangeContains:
    """Range contains element: range @> element."""

    column: str
    value: object

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} @> ${{param}}"


@dataclass(slots=True)
class RangeContainedBy:
    """Range contained by another range: range <@ range."""

    column: str
    other: str

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} <@ ${{param}}"


@dataclass(slots=True)
class RangeOverlap:
    """Range overlap: range && range."""

    column: str
    other: str

    def as_sql(self) -> str:
        _validate_field_name(self.column)
        return f"{self.column} && ${{param}}"


@dataclass(slots=True)
class RangeFullyLessThan:
    """Strictly left of: range << range."""

    column: str
    other: str

    def as_sql(self) -> str:
        return f"{self.column} << ${{param}}"


@dataclass(slots=True)
class RangeFullyGreaterThan:
    """Strictly right of: range >> range."""

    column: str
    other: str

    def as_sql(self) -> str:
        return f"{self.column} >> ${{param}}"


@dataclass(slots=True)
class RangeAdjacentTo:
    """Adjacent to: range -|- range."""

    column: str
    other: str

    def as_sql(self) -> str:
        return f"{self.column} -|- ${{param}}"


# ---------------------------------------------------------------------------
# Indexes
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GinIndex:
    """PostgreSQL GIN index -- for arrays, JSONB, full-text search."""

    name: str
    fields: list[str]
    opclass: str | None = None
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        if self.opclass:
            cols = ", ".join(f'"{f}" {self.opclass}' for f in self.fields)
        else:
            cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = f'CREATE INDEX "{self.name}" ON "{table}" USING GIN ({cols})'
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


@dataclass(slots=True)
class GistIndex:
    """PostgreSQL GiST index -- for geometric, full-text, range types."""

    name: str
    fields: list[str]
    opclass: str | None = None
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        if self.opclass:
            cols = ", ".join(f'"{f}" {self.opclass}' for f in self.fields)
        else:
            cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = f'CREATE INDEX "{self.name}" ON "{table}" USING GiST ({cols})'
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


@dataclass(slots=True)
class BrinIndex:
    """PostgreSQL BRIN index -- for large naturally-ordered tables."""

    name: str
    fields: list[str]
    pages_per_range: int = 128
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = (
            f'CREATE INDEX "{self.name}" ON "{table}" USING BRIN ({cols}) '
            f"WITH (pages_per_range = {self.pages_per_range})"
        )
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


@dataclass(slots=True)
class HashIndex:
    """PostgreSQL hash index -- for exact-match equality lookups."""

    name: str
    fields: list[str]
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = f'CREATE INDEX "{self.name}" ON "{table}" USING HASH ({cols})'
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


@dataclass(slots=True)
class SpGistIndex:
    """PostgreSQL SP-GiST index -- for partitioned search trees."""

    name: str
    fields: list[str]
    opclass: str | None = None
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        if self.opclass:
            cols = ", ".join(f'"{f}" {self.opclass}' for f in self.fields)
        else:
            cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = f'CREATE INDEX "{self.name}" ON "{table}" USING SPGiST ({cols})'
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


@dataclass(slots=True)
class BTreeIndex:
    """PostgreSQL B-Tree index -- standard index with opclass support."""

    name: str
    fields: list[str]
    opclass: str | None = None
    condition: str | None = None

    def as_sql(self, table: str) -> str:
        if self.opclass:
            cols = ", ".join(f'"{f}" {self.opclass}' for f in self.fields)
        else:
            cols = ", ".join(f'"{f}"' for f in self.fields)
        sql = f'CREATE INDEX "{self.name}" ON "{table}" USING BTREE ({cols})'
        if self.condition:
            sql += f" WHERE ({self.condition})"
        return sql


# ---------------------------------------------------------------------------
# ORM Lookup Registration -- integrate with hyperdjango.lookups
# ---------------------------------------------------------------------------


class ArrayContainsLookup(Lookup):
    """Array @> operator: field__array_contains=[1,2] -> col @> $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} @> ${param_idx}", [value]


class ArrayContainedByLookup(Lookup):
    """Array <@ operator: field__array_contained_by=[1,2,3] -> col <@ $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} <@ ${param_idx}", [value]


class ArrayOverlapLookup(Lookup):
    """Array && operator: field__array_overlap=[1,2] -> col && $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} && ${param_idx}", [value]


class ArrayLenLookup(Lookup):
    """Array length: field__array_len=3 -> array_length(col, 1) = $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"array_length({col}, 1) = ${param_idx}", [value]


class TrigramSimilarLookup(Lookup):
    """Trigram similarity: field__trigram_similar='val' -> col % $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} % ${param_idx}", [value]


class TrigramWordSimilarLookup(Lookup):
    """Trigram word similarity: field__trigram_word_similar='val' -> $N %> col"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"${param_idx} %> {col}", [value]


class SearchLookup(Lookup):
    """Full-text search: field__search='query' -> to_tsvector(col) @@ plainto_tsquery($N)"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"to_tsvector({col}) @@ plainto_tsquery(${param_idx})", [value]


class HasKeyLookup(Lookup):
    """JSONB/HStore has key: field__has_key='k' -> col ? $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ? ${param_idx}", [value]


class HasKeysLookup(Lookup):
    """JSONB/HStore has all keys: field__has_keys=['a','b'] -> col ?& $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ?& ${param_idx}", [value]


class HasAnyKeysLookup(Lookup):
    """JSONB/HStore has any keys: field__has_any_keys=['a','b'] -> col ?| $N"""

    def as_sql(self, col: str, param_idx: int, value: Any) -> tuple[str, list[Any]]:
        return f"{col} ?| ${param_idx}", [value]


# Register PostgreSQL-specific lookups
register_lookup("array_contains", ArrayContainsLookup())
register_lookup("array_contained_by", ArrayContainedByLookup())
register_lookup("array_overlap", ArrayOverlapLookup())
register_lookup("array_len", ArrayLenLookup())
register_lookup("trigram_similar", TrigramSimilarLookup())
register_lookup("trigram_word_similar", TrigramWordSimilarLookup())
register_lookup("search", SearchLookup())
register_lookup("has_key", HasKeyLookup())
register_lookup("has_keys", HasKeysLookup())
register_lookup("has_any_keys", HasAnyKeysLookup())
