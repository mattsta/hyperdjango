"""The WHERE-tree build reads only pinned tables through specialised loads.

# hyper-test: unit

Run: uv run hyper-test where_tree_shape

What was wrong
--------------
``QuerySet._build_where_tree`` runs before every SELECT, UPDATE, DELETE and
COUNT reaches the compiled-SQL cache, and it measured under two times one
thread at twenty-four threads on a model with NO filters — twelve to
twenty-eight per cent of the machine's own control. The single-table overlay
built on top of it could not scale past that floor. ``scripts/
bench_where_tree_bisect.py`` cut the build into its constituents and named
three shared touches, each an object every server thread reads:

* the nullable-column table, keyed by ``id(model)`` with ordinary frozensets
  as answers, read on EVERY build whether or not anything was negated —
  11–25 % of control at twenty-four threads;
* the identifier-quoting memo ``qi()`` consults per qualified column, whose
  stored strings were ordinary — 8–33 %;
* the key-parts record ``split_lookup_key`` builds per condition: a frozen
  dataclass whose generated constructor reads a closure cell per field, on an
  unpinned class every allocation takes a reference on — 24–49 %.

And one staticmethod reached through ``self`` (the reverse-relation resolver,
per reverse prefetch), which the interpreter never specialises.

What this proves
----------------
* SPECIALISATION: after the build is warmed on every shape it takes (empty,
  filtered, negated with and without NULL demotion, a ``Q`` holding a ``~Q``,
  an ``F()`` right-hand side), every attribute and global load the build path
  ran on every round settled on a specialised form — judged instruction by
  instruction from the disassembly, over the functions the build calls. The
  one class of load that cannot specialise is named in
  :data:`GENERIC_BY_DESIGN` with the reason.
* PINS: the tables the build reads answer ``is_immortal`` — the nullable
  table, every key and answer in it, the quoting memo and every entry in it,
  the key-parts class, the lookup and transform tables — and the pin ceilings
  are honoured: an answer published past its ceiling is stored ordinary.
* SHAPE: the nullable table is string-keyed and is not consulted by a tree of
  plain filter() conditions; an unannotated queryset's build tests its
  annotation mapping for emptiness and never copies or iterates it (that
  mapping is the manager's shared empty dict, carried by every clone);
  ``reverse_relation`` is a module function and ``QuerySet`` carries no
  attribute of that name.
* ANSWERS: every shape compiles to the literal SQL and parameters it compiled
  to before the change (captured from the previous tree), including both NULL
  demotions that depend on the nullable answer now being fetched lazily.

Reverting a fix fails this: key the nullable table by ``id(model)`` again and
the string-key, pinned-answer and lazy-fetch checks fail; take ``immortal``
out of ``sqlident._store_quoted`` and the memo checks fail; copy the
annotation keys unconditionally again and every shape of check 5b fails; restore the
generated constructor or drop ``pin_class(LookupKeyParts)`` and the key-parts
checks fail; put ``reverse_relation`` on ``QuerySet`` as a staticmethod and its two checks
fail.

Measured peak RSS: 70 MB. One interpreter, no database — every tree is built
and compiled in memory.
"""

import dis
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType, FunctionType

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import lookups as lookups_mod  # noqa: E402
from hyperdjango import query as query_mod  # noqa: E402
from hyperdjango import sqlident as sqlident_mod  # noqa: E402
from hyperdjango.exprcore import F  # noqa: E402
from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.extensions import Registry  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field  # noqa: E402
from hyperdjango.query import QuerySet  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.where import WhereNode  # noqa: E402

#: Rounds of the shape mix driven under instruction monitoring. An instruction
#: that ran at least this many times ran on every round and is judged.
MONITOR_ROUNDS = 8

#: Builds of the mix before the forms are read — well past every adaptive
#: counter's warm-up.
WARM_ROUNDS = 400

#: Every form the adaptive interpreter settles a load on when it succeeds.
SPECIALISED_FORMS: frozenset[str] = frozenset(
    {
        "LOAD_ATTR_INSTANCE_VALUE",
        "LOAD_ATTR_WITH_HINT",
        "LOAD_ATTR_SLOT",
        "LOAD_ATTR_CLASS",
        "LOAD_ATTR_CLASS_WITH_METACLASS_CHECK",
        "LOAD_ATTR_PROPERTY",
        "LOAD_ATTR_GETATTRIBUTE_OVERRIDDEN",
        "LOAD_ATTR_METHOD_WITH_VALUES",
        "LOAD_ATTR_METHOD_NO_DICT",
        "LOAD_ATTR_METHOD_LAZY_DICT",
        "LOAD_ATTR_NONDESCRIPTOR_WITH_VALUES",
        "LOAD_ATTR_NONDESCRIPTOR_NO_DICT",
        "LOAD_ATTR_MODULE",
        "LOAD_GLOBAL_MODULE",
        "LOAD_GLOBAL_BUILTIN",
    }
)

#: Loads that stay generic by construction, with why that is not a shared lock.
#: Keyed by the attribute name the instruction loads.
GENERIC_BY_DESIGN: dict[str, str] = {
    # ``self._model._meta``: a class attribute whose value is an instance of a
    # mutable class. The specialiser declines a class-attribute load of such a
    # value (its type could grow a ``__get__``), so it stays ``LOAD_ATTR`` —
    # but a load off a TYPE resolves through the lock-free type cache, not the
    # per-object critical section, and the value is pinned by
    # ``models._pin_table_meta``. The ``meta_table`` arm of the bisect prices
    # it at control.
    "_meta": "class attribute off a model class, read through the type cache",
}


class WtBook(TimestampMixin):
    class Meta:
        table = "wt_book"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    note: str | None = Field(default=None)


# ---------------------------------------------------------------------------
# The shapes the build takes, and what each compiles to
# ---------------------------------------------------------------------------
#: (label, queryset factory, literal compiled SQL, literal params). The
#: literals were captured from the tree as it stood before this change.
SHAPES: tuple[tuple[str, object, str, list[object]], ...] = (
    ("empty", lambda: WtBook.objects.filter(), "", []),
    (
        "two conditions",
        lambda: WtBook.objects.filter(score__gte=1, title="t"),
        '"score" >= $1 AND "title" = $2',
        [1, "t"],
    ),
    (
        "exclude on a nullable column (demoted)",
        lambda: WtBook.objects.exclude(note="x"),
        '(NOT ("note" = $1) OR "note" IS NULL)',
        ["x"],
    ),
    (
        "exclude on a NOT NULL column (not demoted)",
        lambda: WtBook.objects.exclude(score=3),
        'NOT ("score" = $1)',
        [3],
    ),
    (
        "Q holding a ~Q (demoted inside the Q)",
        lambda: WtBook.objects.filter(Q(score__gt=1) | ~Q(note="y")),
        '("score" > $1 OR (NOT ("note" = $2) OR "note" IS NULL))',
        [1, "y"],
    ),
    (
        "F() right-hand side",
        lambda: WtBook.objects.filter(score__gt=F("ratio")),
        '"score" > "ratio"',
        [],
    ),
    (
        "transform lookups, isnull and a NULL-aware exclude __in",
        lambda: WtBook.objects.filter(title__icontains="a", note__isnull=True).exclude(
            title__in=["a", None]
        ),
        '"title" ILIKE $1 ESCAPE \'\\\' AND "note" IS NULL AND '
        'NOT (("title" = ANY($2) OR "title" IS NULL))',
        ["%a%", ["a"]],
    ),
)

#: The functions the build calls, judged instruction by instruction.
BUILD_PATH: tuple[tuple[str, FunctionType], ...] = (
    ("QuerySet._build_where_tree", QuerySet._build_where_tree),
    ("QuerySet._partition_having_conditions", QuerySet._partition_having_conditions),
    (
        "QuerySet._aggregate_annotation_aliases",
        QuerySet._aggregate_annotation_aliases,
    ),
    ("QuerySet._build_condition_tree", QuerySet._build_condition_tree),
    ("QuerySet._nullable_columns", QuerySet._nullable_columns),
    ("resolve_lookup_node", lookups_mod.resolve_lookup_node),
    ("resolve_exclude_node", lookups_mod.resolve_exclude_node),
    ("resolve_negated_node", lookups_mod.resolve_negated_node),
    ("_parse_lookup", lookups_mod._parse_lookup),
    ("split_lookup_key", lookups_mod.split_lookup_key),
    ("_get_registry_snapshots", lookups_mod._get_registry_snapshots),
    ("_qualify_column", lookups_mod._qualify_column),
    ("_validate_column_path", lookups_mod._validate_column_path),
    ("_is_expression", lookups_mod._is_expression),
    ("_is_subquery_value", lookups_mod._is_subquery_value),
    ("_skip_null_demotion", lookups_mod._skip_null_demotion),
    ("_expression_rhs_node", lookups_mod._expression_rhs_node),
    ("_render_expression_rhs", lookups_mod._render_expression_rhs),
    ("LookupKeyParts.__init__", lookups_mod.LookupKeyParts.__init__),
    ("ExactLookup.to_node", lookups_mod.ExactLookup.to_node),
    ("GteLookup.to_node", lookups_mod.GteLookup.to_node),
    ("GtLookup.to_node", lookups_mod.GtLookup.to_node),
    ("Registry.snapshot", Registry.snapshot),
    ("WhereNode.__init__", WhereNode.__init__),
    ("qi", sqlident_mod.qi),
    ("validate_column_path", sqlident_mod.validate_column_path),
    ("validate_identifier", sqlident_mod.validate_identifier),
)


@dataclass(frozen=True, slots=True)
class Load:
    """One judged load and the form its instruction settled on."""

    function: str
    name: str
    opname: str
    offset: int
    runs: int


@dataclass(slots=True)
class ExecutionCounts:
    """How often each instruction of each watched code object ran."""

    counts: dict[tuple[CodeType, int], int] = field(default_factory=dict)

    def record(self, code: CodeType, offset: int) -> None:
        key = (code, offset)
        self.counts[key] = self.counts.get(key, 0) + 1


def _code_of(func: FunctionType) -> CodeType:
    return func.__code__


def _drive_shapes() -> None:
    for _label, make, _sql, _params in SHAPES:
        make()._build_where_tree()


def _monitor() -> ExecutionCounts:
    """Count every instruction of the build path over MONITOR_ROUNDS rounds."""
    executed = ExecutionCounts()
    watched = {_code_of(func) for _label, func in BUILD_PATH}
    tool = sys.monitoring.OPTIMIZER_ID
    events = sys.monitoring.events

    def on_instruction(code: CodeType, offset: int) -> object:
        if code in watched:
            executed.record(code, offset)
            return None
        return sys.monitoring.DISABLE

    sys.monitoring.use_tool_id(tool, "where-tree-shape")
    try:
        sys.monitoring.register_callback(tool, events.INSTRUCTION, on_instruction)
        for code in watched:
            sys.monitoring.set_local_events(tool, code, events.INSTRUCTION)
        for _ in range(MONITOR_ROUNDS):
            _drive_shapes()
        for code in watched:
            sys.monitoring.set_local_events(tool, code, 0)
        sys.monitoring.register_callback(tool, events.INSTRUCTION, None)
    finally:
        sys.monitoring.free_tool_id(tool)
    return executed


def _judged_loads(executed: ExecutionCounts) -> tuple[Load, ...]:
    out: list[Load] = []
    for label, func in BUILD_PATH:
        code = _code_of(func)
        for instruction in dis.Bytecode(func, adaptive=True, show_caches=False):
            if not instruction.opname.startswith(("LOAD_ATTR", "LOAD_GLOBAL")):
                continue
            runs = executed.counts.get((code, instruction.offset), 0)
            if runs < MONITOR_ROUNDS:
                continue
            out.append(
                Load(
                    function=label,
                    name=str(instruction.argval),
                    opname=instruction.opname,
                    offset=instruction.offset,
                    runs=runs,
                )
            )
    return tuple(out)


# Collected at import, straight after the warm-up: adaptive state belongs to
# the code object, and a check that ran in between could otherwise be what
# moved a form.
_EXECUTED = _monitor()
for _ in range(WARM_ROUNDS):
    _drive_shapes()
LOADS = _judged_loads(_EXECUTED)


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def check_every_shape_compiles_to_its_literal() -> None:
    print("[1] every shape compiles to the SQL it compiled to before")
    for label, make, sql, params in SHAPES:
        got_sql, got_params, _next = make()._build_where_tree().compile()
        check(
            f"{label}: SQL",
            got_sql == sql,
            f"got {got_sql!r}, want {sql!r}",
        )
        check(
            f"{label}: params",
            got_params == params,
            f"got {got_params!r}, want {params!r}",
        )


def check_the_monitor_reached_the_build() -> None:
    print("[2] the monitored mix reached every function that must run")
    reached = {load.function for load in LOADS}
    for label in (
        "QuerySet._build_where_tree",
        "QuerySet._build_condition_tree",
        "resolve_lookup_node",
        "_parse_lookup",
        "split_lookup_key",
        "_qualify_column",
        "qi",
    ):
        check(f"{label} ran on every round", label in reached)


def check_every_load_specialised() -> None:
    print("[3] every load the build runs per round settled on a specialised form")
    for load in LOADS:
        if load.opname in SPECIALISED_FORMS:
            check(f"{load.function}: {load.name} @{load.offset}", True)
            continue
        reason = GENERIC_BY_DESIGN.get(load.name)
        check(
            f"{load.function}: {load.name} @{load.offset} ({load.opname})",
            reason is not None and load.opname == "LOAD_ATTR",
            f"stayed {load.opname} across {load.runs} runs — a generic load "
            "takes the owner's per-object lock",
        )


def check_the_nullable_table_is_pinned_and_string_keyed() -> None:
    print("[4] the nullable-column table: string keys, pinned whole")
    WtBook.objects.exclude(note="x")._build_where_tree()
    table = query_mod._nullable_cols_cache
    check("the table itself is immortal", is_immortal(table))
    key = WtBook._meta.cache_key_prefix
    check(
        "the model's answer is stored under its cache_key_prefix",
        key in table,
        f"keys are {sorted(map(repr, table))[:4]}",
    )
    check(
        "every key is a string", all(isinstance(k, str) for k in table), "a non-str key"
    )
    check("every key is immortal", all(is_immortal(k) for k in table))
    check("every answer is immortal", all(is_immortal(v) for v in table.values()))
    check(
        "the answer names the nullable column",
        table.get(key) == frozenset({"note", "created_at", "updated_at"}),
        f"got {table.get(key)!r}",
    )


def check_plain_filters_never_ask_for_nullability() -> None:
    print("[5] a tree of plain filter() conditions does not consult the table")

    class WtLazy(TimestampMixin):
        class Meta:
            table = "wt_lazy"

        id: int = Field(primary_key=True, auto=True)
        label: str | None = Field(default=None)

    key = WtLazy._meta.cache_key_prefix
    WtLazy.objects.filter(label="a", id__gte=2)._build_where_tree()
    check(
        "no answer published after a filter-only build",
        key not in query_mod._nullable_cols_cache,
    )
    WtLazy.objects.exclude(label="a")._build_where_tree()
    check(
        "an exclude publishes the answer",
        query_mod._nullable_cols_cache.get(key)
        == frozenset({"label", "created_at", "updated_at"}),
    )


@dataclass(eq=False)
class _UntouchableMapping(dict[str, object]):
    """An empty annotation mapping that fails the test if anything walks it.

    Standing in for the manager's shared empty dict: testing it for emptiness
    is allowed (``len`` is a load), copying or iterating it is the touch the
    build must not make.
    """

    def __iter__(self):
        raise AssertionError("the build iterated the annotation mapping")

    def keys(self):
        raise AssertionError("the build copied the annotation keys")

    def items(self):
        raise AssertionError("the build walked the annotation items")


def check_an_unannotated_build_never_walks_the_annotations() -> None:
    print("[5b] an unannotated build tests the annotation mapping, never walks it")
    for label, make, sql, params in SHAPES:
        queryset = make()
        queryset._annotations = _UntouchableMapping()
        try:
            got = queryset._build_where_tree().compile()
            outcome = (got[0], got[1]) == (sql, params)
            detail = f"got {got[0]!r}"
        except AssertionError as touched:
            outcome = False
            detail = str(touched)
        check(f"{label}: built without touching the mapping", outcome, detail)


def check_the_nullable_ceiling_is_honoured() -> None:
    print("[6] past the pin ceiling an answer is stored ordinary")
    saved = query_mod._nullable_pins.pinned
    try:
        query_mod._nullable_pins.pinned = query_mod._NULLABLE_PIN_MAX
        key = "".join(["wt-ceiling#", "probe#"])
        answer = frozenset(["".join(["c", "ol"])])
        stored = query_mod._store_nullable_columns(key, answer)
        check("the stored answer is the one handed in", stored is answer)
        check("past the ceiling the answer stays ordinary", not is_immortal(stored))
        check(
            "the count did not move past the ceiling",
            query_mod._nullable_pins.pinned == query_mod._NULLABLE_PIN_MAX,
        )
        del query_mod._nullable_cols_cache[key]
    finally:
        query_mod._nullable_pins.pinned = saved
    check(
        "the pin count sits within its ceiling",
        0 < query_mod._nullable_pins.pinned <= query_mod._NULLABLE_PIN_MAX,
    )


def check_the_quoting_memo_is_pinned() -> None:
    print("[7] the quoting memo pins every name and answer it stores")
    column = "".join(["wt_", "fresh_column"])
    quoted = sqlident_mod.qi(column)
    check("qi answers the quoted form", quoted == '"wt_fresh_column"')
    memo = sqlident_mod._QI_CACHE
    check("the memo itself is immortal", is_immortal(memo))
    check("a freshly stored answer is immortal", is_immortal(memo[column]))
    stored_key = next(k for k in memo if k == column)
    check("its stored name is immortal", is_immortal(stored_key))
    check(
        "every entry under the ceiling is pinned",
        all(is_immortal(k) and is_immortal(v) for k, v in memo.items()),
    )
    saved = sqlident_mod._qi_pins.pinned
    try:
        sqlident_mod._qi_pins.pinned = sqlident_mod._QI_PIN_MAX
        late = "".join(["wt_", "late_column"])
        answer = sqlident_mod.qi(late)
        check(
            "past the ceiling the answer is still right", answer == '"wt_late_column"'
        )
        check("past the ceiling it is stored ordinary", not is_immortal(answer))
        del memo[late]
    finally:
        sqlident_mod._qi_pins.pinned = saved


def check_the_key_parts_record_shape() -> None:
    print("[8] the key-parts record: written constructor, pinned class")
    cls = lookups_mod.LookupKeyParts
    check("the class is pinned", is_immortal(cls))
    check(
        "its constructor reads no closure cell",
        _code_of(cls.__init__).co_freevars == (),
        f"free variables {_code_of(cls.__init__).co_freevars}",
    )
    parts = lookups_mod.split_lookup_key("".join(["title__", "icontains"]))
    check(
        "it still splits a key",
        (parts.column_path, parts.transforms, parts.lookup)
        == (("title",), (), "icontains"),
    )
    frozen = False
    try:
        parts.lookup = "exact"
    except AttributeError:
        frozen = True
    check("it is still frozen", frozen)


def check_the_lookup_tables_are_pinned() -> None:
    print("[9] the lookup and transform tables the parse reads are pinned")
    lookups, transforms = lookups_mod._get_registry_snapshots()
    for label, table in (("lookups", lookups), ("transforms", transforms)):
        check(f"the {label} table is immortal", is_immortal(table))
        check(
            f"every {label} key and value is immortal",
            all(is_immortal(k) and is_immortal(v) for k, v in table.items()),
        )


def check_the_reverse_fk_resolver_is_a_module_function() -> None:
    print("[10] reverse_relation is a module function, not a staticmethod on self")
    check(
        "QuerySet carries no reverse_relation",
        "reverse_relation" not in vars(QuerySet),
    )
    attribute_loads: set[str] = set()
    for value in vars(QuerySet).values():
        if isinstance(value, FunctionType):
            attribute_loads.update(
                str(instruction.argval)
                for instruction in dis.get_instructions(value)
                if instruction.opname.startswith("LOAD_ATTR")
            )
    check(
        "no method loads reverse_relation as an attribute",
        "reverse_relation" not in attribute_loads,
    )
    check(
        "the module function resolves the relation",
        query_mod.reverse_relation(WtBook, "wt_book") is None,
    )


def check_an_ordinary_object_is_not_immortal() -> None:
    print("[11] the pin probe is not vacuous")
    check("a fresh object is not immortal", not is_immortal(["".join(["a", "b"])]))


def main() -> bool:
    print("=" * 70)
    print("WHERE tree: specialised loads over pinned tables, the same SQL")
    print("=" * 70)
    check_every_shape_compiles_to_its_literal()
    check_the_monitor_reached_the_build()
    check_every_load_specialised()
    check_the_nullable_table_is_pinned_and_string_keyed()
    check_plain_filters_never_ask_for_nullability()
    check_an_unannotated_build_never_walks_the_annotations()
    check_the_nullable_ceiling_is_honoured()
    check_the_quoting_memo_is_pinned()
    check_the_key_parts_record_shape()
    check_the_lookup_tables_are_pinned()
    check_the_reverse_fk_resolver_is_a_module_function()
    check_an_ordinary_object_is_not_immortal()
    return finish()


if __name__ == "__main__":
    run_main(main)
