"""
WhereNode — composable WHERE clause tree.

Separates SQL template structure from bind parameter values, enabling:
1. Composable mixin WHERE injection via tree nodes (not string concatenation)
2. Structural cache keys for compiled query caching
3. Independent param collection for cache hit fast-path

The tree holds SQL template fragments with {} placeholders for bind values.
During compilation, placeholders are renumbered to $1, $2, ... in order.

Architecture:
    WhereNode
      ├── template: str       # Leaf: "name = {}" or "is_deleted = FALSE"
      ├── bind_values: list   # Leaf: [value] or [low, high] or []
      ├── children: list      # Branch: child WhereNodes
      ├── connector: str      # Branch: "AND" or "OR"
      └── negated: bool       # Wraps output in NOT(...)

    compile(start_idx) flattens the tree:
      {} → $1, $2, $3... in declaration order
      bind_values collected in same order

    cache_key() returns structural fingerprint (excludes values)

Performance:
    compile() uses split/join (O(n) single-pass, not O(n*m) replace loop)
    collect_bind_values() uses in-place append (no intermediate list copies)
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _where_compile as _native_compile
from hyperdjango.immortal import pin_class, pin_constants

# SQL bind parameter value — any type pg.zig can serialize to PostgreSQL wire format.
# Covers: str, int, float, bool, None, bytes, list (→ PG array), dict (→ JSONB),
# datetime, date, Decimal, UUID, and enum values. Using object because the full
# union of 30+ pg.zig-supported OID types is impractical to enumerate.
type BindValue = object

# Sentinel param index used by Lookup.to_node() to generate templates.
# Chosen to never collide with real param indices (max realistic ~1000).
SENTINEL_IDX = 900_000


# Lookups where bind_params(value) returns [value] unchanged.
# Used by fast-path param collection to skip resolve_bind_params call.
PASSTHROUGH_SUFFIXES = frozenset(
    {"gt", "gte", "lt", "lte", "iexact", "regex", "iregex"}
)

# Lookups whose right-hand side is a multi-value collection whose CONTENTS
# select the SQL template (see value_shape codes 3/4/5/6 and InLookup.to_node).
# Such a value MUST be a re-readable sequence by the time it reaches the
# compiled-SQL cache key — see materialize_lookup_value().
MATERIALIZE_SUFFIXES = frozenset({"in", "range"})

# Sequence types value_shape() already inspects directly, plus the string types
# that must never be exploded into a list of characters.
_SEQUENCE_TYPES = (list, tuple, set, frozenset, str, bytes, bytearray)

# The three tables above are read on a per-request path and never rebound:
# every keyword condition of every filter() asks MATERIALIZE_SUFFIXES whether
# its right-hand side has to be made re-readable, every compiled-cache param
# collection asks PASSTHROUGH_SUFFIXES, and the isinstance behind the first of
# those reads the type tuple. Unpinned, that read measured twelve per cent of
# the machine's control at twenty-four threads — extra threads took work away.
pin_constants(
    globals(),
    ("PASSTHROUGH_SUFFIXES", "MATERIALIZE_SUFFIXES", "_SEQUENCE_TYPES", "SENTINEL_IDX"),
)


def materialize_lookup_value(key: str, value: object) -> object:
    """Return an ``__in``/``__range`` right-hand side as a re-readable list.

    A generator, ``dict_keys``, ``range``, ``map`` object — any iterable that is
    not one of the sequence types value_shape() inspects — is classified as a
    plain scalar (shape 4) by value_shape(), while InLookup.to_node() calls
    ``list(value)`` and then picks among four templates with different bind-param
    counts. That mismatch lets the compiled-SQL cache hand an empty iterator the
    template built for a previous, differently-shaped value (e.g. an
    ``= ANY($1) OR IS NULL`` statement with zero bind params). A one-shot
    iterator is also consumed twice on the slow path — once to build the
    template, once to collect the params — yielding an empty second read.

    Materializing once at the filter()/exclude()/Q entry point fixes both: every
    downstream consumer sees a list, so the shape is always computed on the same
    values the template is built from.

    Values that are NOT iterables (scalars, None, F() expressions, QuerySet and
    Subquery right-hand sides for ``col IN (SELECT ...)``) pass through
    untouched.
    """
    sep = key.rfind("__")
    if sep < 0 or key[sep + 2 :] not in MATERIALIZE_SUFFIXES:
        return value
    if isinstance(value, _SEQUENCE_TYPES) or not isinstance(value, Iterable):
        return value
    return list(value)


def value_shape(value: object) -> int:
    """Classify a filter value by how it affects SQL template shape.

    Returns an int that distinguishes values that produce different SQL:
    - None: IS NULL (no params) → 0
    - True: IS NULL for isnull lookup → 1
    - False: IS NOT NULL for isnull lookup → 2
    - Empty collection: FALSE for in lookup → 3
    - Non-empty collection, no None: `col = ANY($n)` → 4
    - Non-empty collection, some (not all) None: `(= ANY($n) OR IS NULL)` → 5
    - Non-empty collection, all None: `col IS NULL` (no params) → 6
    - Everything else (scalars): standard $N parameterized → 4

    ⚠ LOCKSTEP INVARIANT: this function and Zig's valueShape() (in
    zig/src/where_compiler.zig) MUST return identical shape codes for every
    value. They key two halves of the SAME compiled-SQL cache. The __in lookup
    (lookups.py InLookup.to_node/as_sql) emits three different SQL templates
    with different bind-param counts based on None content; codes 4/5/6 keep
    those three variants in distinct cache buckets so a cache hit never reuses a
    template with the wrong `OR IS NULL` demotion or the wrong param count.
    Change one function ⇒ change the other.

    Both halves only inspect list/tuple/set/frozenset. That is sufficient
    because materialize_lookup_value() converts every other __in/__range
    iterable to a list at the filter()/exclude()/Q entry point, so no
    contents-bearing value can reach either half in a shape neither inspects.
    """
    if value is None:
        return 0
    if value is True:
        return 1
    if value is False:
        return 2
    if isinstance(value, (list, tuple, set, frozenset)):
        n = len(value)
        if n == 0:
            return 3
        none_count = sum(1 for v in value if v is None)
        if none_count == 0:
            return 4
        if none_count == n:
            return 6
        return 5
    return 4


@dataclass(slots=True, init=False)
class WhereNode:
    """Composable WHERE clause node.

    Leaf nodes hold a single SQL condition template with {} placeholders.
    Branch nodes compose children with AND/OR connectors.

    Compilation flattens the tree: {} placeholders become $1, $2, $3...
    and bind values are collected in the same order.

    ``init=False`` with the constructor written out is a scaling requirement:
    ``@dataclass`` hands its generated ``__init__`` the two default factories
    as CLOSURE CELLS, and a node is built per condition per ``filter()``, so
    three shared cell reads sat in front of every WHERE clause the platform
    builds. A shared cell does not parallelise even when what it holds is
    immortal — ``scripts/bench_dataclass_init_shape_scaling.py`` prices it.
    """

    # Leaf node: single SQL condition
    template: str = ""
    bind_values: list[BindValue] = field(default_factory=list)

    # Branch node: composition
    children: list[WhereNode] = field(default_factory=list)
    connector: str = "AND"
    negated: bool = False

    def __init__(
        self,
        template: str = "",
        bind_values: list[BindValue] | None = None,
        children: list[WhereNode] | None = None,
        connector: str = "AND",
        negated: bool = False,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults. ``None`` for either list
        means "not given" — the fresh empty list the factory used to build.
        """
        self.template = template
        self.bind_values = [] if bind_values is None else bind_values
        self.children = [] if children is None else children
        self.connector = connector
        self.negated = negated

    @property
    def is_empty(self) -> bool:
        """True if this node produces no SQL."""
        return not self.template and not self.children

    def compile(self, start_idx: int = 1) -> tuple[str, list[BindValue], int]:
        """Flatten this node tree into (sql, params, next_idx).

        Replaces {} placeholders with $1, $2, ... in declaration order.
        Returns the SQL fragment, collected params, and next available index.

        Implementation: Native Zig single-pass walk via `_where_compile` FFI call,
        with cached interned attribute-name PyObjects. Verified parity with the
        prior Python implementation via 78 unit tests + 900 hypothesis-generated
        random trees + 8 SQL injection vectors. Thread-safe under Python 3.14t
        free-threading (8 threads × 1000 iterations, zero races).

        There is no limit on the size of a template, the number of children a
        branch may hold, or the length of the assembled clause — the native
        assembler grows to fit. Emitting a WHERE with fewer conditions than the
        tree holds would silently widen the result set, so a size that does not
        fit is never a reason to drop one. The single bound is nesting depth: a
        tree nested deeper than 512 levels raises RecursionError rather than risk
        the native stack. Real trees nest single digits deep.

        Performance: 2.2-3.5x faster than the equivalent Python walk at the
        micro-benchmark level — 195 ns for a one-condition leaf, 878 ns for a
        four-child tree with an OR sub-branch (scripts/bench_where_compile.py).
        Growable buffers cost 6-23% more per call than the fixed stack array
        they replaced; compile() is a couple of microseconds of a 500-3000 μs
        request, so that is not measurable end to end, and it buys a clause that
        is never silently trimmed.
        """
        return _native_compile(self, start_idx)

    def cache_key(self) -> tuple:
        """Structural fingerprint — excludes bind values.

        Two WhereNodes with the same cache_key produce identical SQL templates.
        """
        if self.children:
            return (
                self.connector,
                self.negated,
                tuple(c.cache_key() for c in self.children),
            )
        return (self.template, self.negated, len(self.bind_values))

    def collect_bind_values(
        self, target: list[BindValue] | None = None
    ) -> list[BindValue]:
        """Extract all bind values from tree in compilation order.

        Uses in-place append to a single target list to avoid O(n^2)
        intermediate list allocations from recursive extend() calls.
        """
        if target is None:
            target = []

        if self.template:
            target.extend(self.bind_values)
        else:
            for child in self.children:
                child.collect_bind_values(target)

        return target


# A WhereNode is built per condition per `filter()`, so several exist per
# request, and the tree's own walk asks `isinstance(value, (list, tuple, set,
# frozenset))` of every bind value — a check that answers False for the common
# scalar and walks that value's class MRO to say so. Pinning the class puts its
# type machinery and the constants its body declares out of reference-count
# reach for the life of the process.
pin_class(WhereNode)
