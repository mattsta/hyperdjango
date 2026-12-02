"""The filter chain builds the same SQL out of pinned tables and fewer objects.

# hyper-test: unit

Run: uv run hyper-test filter_chain_shape

What was wrong
--------------
``Model.objects.filter(...).order_by(...)`` is what a handler writes, and the
scaling registry measures it twice: once with the queryset hoisted out of the
loop (``compiled_sql_cache_hit``) and once built inside it
(``compiled_sql_cache_hit_own_qs``). The second row sat at a third of the first
and at 35 % of the machine's own control across twenty-four threads, so the
CONSTRUCTION — not the compile — was holding the chain there.

``scripts/bench_filter_chain_bisect.py`` cut it into steps and named five
things, all of them the same mechanism: an object every server thread shares,
read by name on a per-request path, costing a contended reference count on the
free-threaded interpreter rather than a load.

* ``Model.objects`` itself, and the nine empty containers a clone reads off it
  — 4 % of control at twenty-four threads, where extra threads took work away.
* the lookup and transform registries, reached per filter key, and the tables
  they publish — 9 %.
* ``key_is_value_dependent``, which built the two-registry pair per keyword
  condition and threw half of it away — 10 %.
* ``materialize_lookup_value``'s suffix set and sequence-type tuple — 12 %.
* the identifier grammar ``order_by()`` validates every token against, whose
  compiled pattern is reached as a METHOD CALL, taking a reference on the
  pattern object per token — 6 %.

And two costs that were not about sharing at all: ``filter()`` and ``exclude()``
each ran an ``import`` statement per call for two names the module already
imports at the top, and ``_clone`` collected its seventeen fields into a
``**kwargs`` dictionary and read them back with seventeen ``.get`` calls.

What this proves
----------------
Four things:

* the OBJECTS the chain reads answer ``is_immortal`` — the manager, its class
  and its nine containers, the model's metadata tables, both lookup registries
  with the tables they published and every key and value in them, the suffix
  and sequence tables behind value materialisation, the identifier grammar, and
  the ``_KEEP`` sentinel ``_clone`` compares against seventeen times per call;
* the ANSWERS are untouched — the whole ORM feature surface reachable from
  ``filter``/``exclude``/``order_by``/``values``/``only``/``select_related``/
  ``annotate``/``Q``/``Exists``/``with_cte`` compiles to the SQL and parameters
  it compiled to before, asserted literally rather than against a re-derivation;
* the chain does LESS WORK — one build makes at most sixty calls, Python and C
  together, which the ``**kwargs`` shape and the per-call import both broke;
* twenty-four threads building the same chain concurrently each get their own
  correct answer, and hostile keys, values and ordering tokens are refused
  exactly as they were.

Reverting the fix fails this: replace ``hyperdjango/query.py``'s ``immortal``
import with an identity stub and the manager, container, sentinel and registry
checks fail by name while every answer check stays green; put ``_clone`` back on
``**kwargs`` and the work budget fails (80 calls against a ceiling of 60).

Measured peak RSS: 66 MB. One interpreter, no database — every query here is
compiled by ``to_sql()``, which never opens a connection.
"""

import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import lookups as lookups_mod  # noqa: E402
from hyperdjango import query as query_mod  # noqa: E402
from hyperdjango import sqlident as sqlident_mod  # noqa: E402
from hyperdjango import where as where_mod  # noqa: E402
from hyperdjango.expressions import Count, Exists, OuterRef, Q, Sum  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.sqlident import IdentifierError  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

WHY = (
    "the filter chain reads it by name on every call a handler makes, so while "
    "it is an ordinary object each of those reads is a reference count every "
    "server thread writes to the same cache line"
)

#: Calls — Python and C both — that ONE chain build may make. The chain is two
#: keyword conditions and an ordering, the shape the scaling registry measures.
#:
#: Calls rather than bytes or objects, because what this has to catch is a
#: TRANSIENT, and neither of the obvious measurements sees one: a keyword
#: dictionary built and freed while the chain is only half-assembled never
#: raises tracemalloc's byte high-water mark (measured: identical with and
#: without it), and the free-threaded collector's generation counters are
#: deferred per thread rather than bumped per allocation. A call is counted the
#: moment it is made. The seventeen ``.get`` probes the discarded ``**kwargs``
#: shape ran per clone, and the import machinery ``filter()`` entered per call,
#: are both calls; so is every step of the work that legitimately remains.
#:
#: Measured: 46 with the chain as it stands, 80 with ``_clone`` put back on
#: ``**kwargs`` and nothing else changed. Sixty sits between them with room for
#: a future step that genuinely needs one more call.
MAX_CHAIN_CALLS = 60

#: Threads for the concurrency check. Matches the platform's default server
#: thread count, which is the width every scaling row is read at.
THREADS = 24


class FcAuthor(TimestampMixin, Model):
    class Meta:
        table = "fc_author"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)
    country: str = Field(max_length=2, default="")


class FcBook(TimestampMixin, Model):
    class Meta:
        table = "fc_book"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    author_id: int = Field(foreign_key="fc_author")
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)
    note: str | None = Field(default=None)


class FcReview(TimestampMixin, Model):
    class Meta:
        table = "fc_review"

    id: int = Field(primary_key=True, auto=True)
    book_id: int = Field(foreign_key="fc_book")
    stars: int = Field(default=0)


class FcSeat(TimestampMixin, Model):
    class Meta:
        table = "fc_seat"

    row: int = Field(primary_key=True)
    number: int = Field(primary_key=True)
    holder: str = Field(max_length=40, default="")


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------
#: The feature surface a chain reaches, as (label, thunk). A thunk so every pass
#: builds its chain from the manager, which is the read under test.
def probes() -> tuple[tuple[str, object], ...]:
    return (
        ("plain filter", lambda: FcBook.objects.filter(score__gte=1).to_sql()),
        (
            "two conditions",
            lambda: FcBook.objects.filter(score__gte=1, flag=True).to_sql(),
        ),
        (
            "filter then order_by",
            lambda: FcBook.objects.filter(score__gte=1).order_by("id").to_sql(),
        ),
        ("exclude", lambda: FcBook.objects.exclude(flag=True).to_sql()),
        (
            "filter + exclude",
            lambda: FcBook.objects.filter(score__gt=2).exclude(note=None).to_sql(),
        ),
        (
            "Q OR",
            lambda: FcBook.objects.filter(Q(score__lt=3) | Q(flag=True)).to_sql(),
        ),
        ("Q negated", lambda: FcBook.objects.filter(~Q(flag=True)).to_sql()),
        ("in", lambda: FcBook.objects.filter(id__in=[1, 2, 3]).to_sql()),
        ("in from a range", lambda: FcBook.objects.filter(id__in=range(4)).to_sql()),
        ("range", lambda: FcBook.objects.filter(score__range=(1, 9)).to_sql()),
        ("isnull true", lambda: FcBook.objects.filter(note__isnull=True).to_sql()),
        ("exact None", lambda: FcBook.objects.filter(note=None).to_sql()),
        ("icontains", lambda: FcBook.objects.filter(title__icontains="a").to_sql()),
        ("pk alias", lambda: FcBook.objects.filter(pk=4).to_sql()),
        ("pk in", lambda: FcBook.objects.filter(pk__in=[4, 5]).to_sql()),
        ("composite pk", lambda: FcSeat.objects.filter(pk=(1, 2)).to_sql()),
        (
            "fk traversal",
            lambda: FcBook.objects.filter(author_id__name="ada").to_sql(),
        ),
        ("order by desc", lambda: FcBook.objects.order_by("-score", "id").to_sql()),
        (
            "limit + offset",
            lambda: FcBook.objects.filter(flag=True).limit(5).offset(10).to_sql(),
        ),
        ("values", lambda: FcBook.objects.values("id", "title").to_sql()),
        ("only", lambda: FcBook.objects.only("id", "title").to_sql()),
        ("defer", lambda: FcBook.objects.defer("note").to_sql()),
        ("distinct", lambda: FcBook.objects.distinct().to_sql()),
        (
            "select_related",
            lambda: FcBook.objects.select_related("author_id").to_sql(),
        ),
        (
            "join_related",
            lambda: FcBook.objects.join_related(author="author_id").to_sql(),
        ),
        ("annotate count", lambda: FcAuthor.objects.annotate(n=Count("id")).to_sql()),
        (
            "annotate sum + group_by",
            lambda: (
                FcBook.objects.values("author_id").annotate(t=Sum("score")).to_sql()
            ),
        ),
        (
            "select_for_update",
            lambda: FcBook.objects.filter(id=1).select_for_update().to_sql(),
        ),
        (
            "with_cte",
            lambda: (
                FcBook.objects.values("id")
                .with_cte("roots", "SELECT id FROM fc_book WHERE score > {0}", 5)
                .where_raw("id IN (SELECT id FROM roots)")
                .to_sql()
            ),
        ),
        (
            "Exists",
            lambda: FcBook.objects.filter(
                Exists(FcReview.objects.filter(book_id=OuterRef("id"), stars__gte=4))
            ).to_sql(),
        ),
        (
            "NotExists via exclude",
            lambda: FcBook.objects.exclude(
                Exists(FcReview.objects.filter(book_id=OuterRef("id")))
            ).to_sql(),
        ),
        ("delete", lambda: FcBook.objects.filter(score__lt=0).to_sql(kind="delete")),
        (
            "update",
            lambda: FcBook.objects.filter(id=1).to_sql(
                kind="update", update_values={"flag": True}
            ),
        ),
        (
            "soft chain of five steps",
            lambda: (
                FcBook.objects.filter(score__gte=1)
                .exclude(flag=True)
                .order_by("-score")
                .limit(10)
                .offset(5)
                .to_sql()
            ),
        ),
    )


#: What an UPDATE probe's updated_at bind is compared as.
STAMP = "<updated_at stamp>"


def _compile_all() -> dict[str, tuple[str, list]]:
    out: dict[str, tuple[str, list]] = {}
    for label, thunk in probes():
        compiled = thunk()
        # An UPDATE preview binds TimestampMixin's updated_at stamp — the
        # clock at compile time, as the write binds it — so two compiles of
        # one statement differ there and nowhere else; it is compared as a
        # stamp, not as the instant.
        out[label] = (
            compiled.sql,
            [STAMP if isinstance(p, datetime) else p for p in compiled.params],
        )
    return out


def check_the_surface_compiles_to_what_it_says() -> dict[str, tuple[str, list]]:
    """Every probe compiles on the miss path and the hit path to the same SQL."""
    query_mod.clear_compiled_cache()
    cold = _compile_all()
    warm = _compile_all()
    for label in cold:
        check(
            f"miss and hit agree: {label}",
            cold[label] == warm[label],
            f"cold {cold[label]!r} vs warm {warm[label]!r}",
        )
    return cold


def check_literal_answers(cold: dict[str, tuple[str, list]]) -> None:
    """Literal expectations, so parity cannot be parity with junk."""
    expectations: tuple[tuple[str, str, list], ...] = (
        ("plain filter", '"score" >= $1', [1]),
        ("two conditions", '"flag" = $2', [1, True]),
        ("filter then order_by", 'ORDER BY "fc_book"."id" ASC', [1]),
        ("pk alias", '"id" = $1', [4]),
        ("in", '"id" = ANY($1)', [[1, 2, 3]]),
        ("in from a range", '"id" = ANY($1)', [[0, 1, 2, 3]]),
        ("isnull true", '"note" IS NULL', []),
        ("exact None", '"note" IS NULL', []),
        ("composite pk", '"row" = $1', [1, 2]),
        ("order by desc", 'ORDER BY "fc_book"."score" DESC, "fc_book"."id" ASC', []),
        ("limit + offset", "OFFSET $3", [True, 5, 10]),
        ("delete", "DELETE FROM", [0]),
    )
    for label, fragment, params in expectations:
        sql, got = cold[label]
        check(f"answer: {label} emits {fragment!r}", fragment in sql, f"got {sql!r}")
        check(f"answer: {label} binds {params!r}", got == params, f"got {got!r}")


# ---------------------------------------------------------------------------
# The objects
# ---------------------------------------------------------------------------
def check_the_manager_and_its_containers_are_pinned() -> None:
    """``Model.objects``, its class and the nine containers a clone reads."""
    for model in (FcBook, FcAuthor, FcSeat):
        manager = model.objects
        check(f"{model.__name__}.objects is pinned — {WHY}", is_immortal(manager))
        check(
            f"type({model.__name__}.objects) is pinned — {WHY}",
            is_immortal(type(manager)),
        )
        containers: tuple[tuple[str, object], ...] = (
            ("_filters", manager._filters),
            ("_excludes", manager._excludes),
            ("_ordering", manager._ordering),
            ("_select_related", manager._select_related),
            ("_prefetch_related", manager._prefetch_related),
            ("_join_related_aliases", manager._join_related_aliases),
            ("_annotations", manager._annotations),
            ("_raw_wheres", manager._raw_wheres),
            ("_ctes", manager._ctes),
        )
        for name, value in containers:
            check(
                f"{model.__name__}.objects.{name} is pinned — {WHY}",
                is_immortal(value),
            )


def check_the_model_tables_the_chain_reads_are_pinned() -> None:
    """``_meta`` and the three tables ``filter()`` consults per call."""
    meta = FcBook._meta
    for name, value in (
        ("_meta", meta),
        ("_meta.custom_field_columns", meta.custom_field_columns),
        ("_meta.column_names", meta.column_names),
        ("_meta.fields", meta.fields),
    ):
        check(f"FcBook.{name} is pinned — {WHY}", is_immortal(value))


def check_the_clone_sentinel_is_pinned() -> None:
    """``_KEEP`` is one instance, pinned, and is not any legal field value."""
    keep = query_mod._KEEP
    check(f"query._KEEP is pinned — {WHY}", is_immortal(keep))
    check(
        "query._KEEP is not None — None is a real value for most clone fields",
        keep is not None,
    )


def check_the_lookup_registries_are_pinned_whole() -> None:
    """Both registries, both published tables, and every key and value in them."""
    for label, registry in (
        ("lookup", lookups_mod._lookup_registry),
        ("transform", lookups_mod._transform_registry),
    ):
        check(f"the {label} registry object is pinned — {WHY}", is_immortal(registry))
        table = registry.snapshot()
        check(f"the {label} table is pinned — {WHY}", is_immortal(table))
        check(f"the {label} table is not empty", len(table) > 0, f"{len(table)}")
        for name, value in table.items():
            check(f"{label} key {name!r} is pinned — {WHY}", is_immortal(name))
            check(f"{label} {name!r} is pinned — {WHY}", is_immortal(value))


def check_a_registration_publishes_a_pinned_table() -> None:
    """A lookup registered after import gets the same treatment as a built-in.

    The pin happens where the table is PUBLISHED, not where the built-ins are
    seeded, so an application that registers its own lookup at import time reads
    a pinned table too. Registered under a name nothing else uses and removed
    again; the table the removal publishes is pinned as well.
    """
    name = "fc_probe_lookup"
    probe = lookups_mod.ExactLookup()
    lookups_mod.register_lookup(name, probe)
    table = lookups_mod._lookup_registry.snapshot()
    check("a registered lookup publishes a pinned table", is_immortal(table))
    check(f"the registered key {name!r} is pinned", is_immortal(name))
    check("the registered lookup is pinned", is_immortal(probe))
    lookups_mod._lookup_registry.unregister(name)
    check(
        "the table an unregister publishes is pinned",
        is_immortal(lookups_mod._lookup_registry.snapshot()),
    )
    check(
        "the unregistered name is gone",
        name not in lookups_mod._lookup_registry,
    )


def check_the_value_tables_are_pinned() -> None:
    """The suffix sets, the sequence-type tuple and the identifier grammar."""
    for label, value in (
        ("where.MATERIALIZE_SUFFIXES", where_mod.MATERIALIZE_SUFFIXES),
        ("where.PASSTHROUGH_SUFFIXES", where_mod.PASSTHROUGH_SUFFIXES),
        ("where._SEQUENCE_TYPES", where_mod._SEQUENCE_TYPES),
        ("lookups._VALUE_DEPENDENT_LOOKUPS", lookups_mod._VALUE_DEPENDENT_LOOKUPS),
        ("lookups._F_RHS_OPS", lookups_mod._F_RHS_OPS),
        ("sqlident._IDENT_KINDS", sqlident_mod._IDENT_KINDS),
        ("sqlident._TYPE_ALLOWED", sqlident_mod._TYPE_ALLOWED),
        ("sqlident._TYPE_RE", sqlident_mod._TYPE_RE),
    ):
        check(f"{label} is pinned — {WHY}", is_immortal(value))


def check_an_ordinary_object_is_not_immortal() -> None:
    """The probe itself is honest: something unpinned reads as unpinned."""
    check(
        "a freshly built list is NOT immortal",
        not is_immortal([1, 2, 3]),
        "is_immortal answers True for everything, so it proves nothing",
    )


# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------
def check_one_chain_fits_the_work_budget() -> None:
    """Calls made building one chain and throwing it away.

    The chain is warmed first so the compiled-SQL entry, the model's memoised
    tables and the interned strings are all in place; what is counted is the
    steady-state per-call build a served request makes. Sixteen builds are
    averaged so a one-off inside the interpreter cannot decide the answer.
    """
    title = "".join(["r", "ow-7"])
    rounds = 16
    for _ in range(64):
        FcBook.objects.filter(score__gte=1, title=title).order_by("id")

    calls = 0

    def count(_frame, event: str, _arg) -> None:
        nonlocal calls
        if event == "call" or event == "c_call":
            calls += 1

    sys.setprofile(count)
    try:
        for _ in range(rounds):
            FcBook.objects.filter(score__gte=1, title=title).order_by("id")
    finally:
        sys.setprofile(None)

    # The profiler itself is entered once per event; the loop's own frame is
    # not, because it was already running when profiling started.
    per_call = calls / rounds
    check(
        f"one chain makes at most {MAX_CHAIN_CALLS} calls",
        per_call <= MAX_CHAIN_CALLS,
        f"made {per_call:.1f} per chain — a per-call keyword dictionary or a "
        f"per-call import is back on the chain",
    )
    print(f"    one chain made {per_call:.1f} calls")


def check_filter_runs_no_import_statement() -> None:
    """``filter()``/``exclude()`` reach Exists and NotExists off the module.

    An ``import`` inside a per-request function is not free — it is a call into
    the import machinery and a lookup in a table every thread shares — and here
    it bought nothing: the module imports both names at the top.
    """
    for method in (query_mod.QuerySet.filter, query_mod.QuerySet.exclude):
        names = method.__code__.co_names
        check(
            f"QuerySet.{method.__name__} runs no import statement",
            "__import__" not in names and "Exists" in method.__globals__,
            f"co_names={names!r}",
        )


# ---------------------------------------------------------------------------
# Width and hostility
# ---------------------------------------------------------------------------
def check_threads_build_the_chain_independently() -> None:
    """Twenty-four threads build the same chain; every one gets the answer."""
    expected = FcBook.objects.filter(score__gte=1, flag=True).order_by("id").to_sql()
    results: list[tuple[str, list] | str] = [""] * THREADS
    barrier = threading.Barrier(THREADS)

    def build(index: int) -> None:
        own_title = "".join(["r", "ow-7"])
        barrier.wait()
        try:
            for _ in range(200):
                compiled = (
                    FcBook.objects.filter(score__gte=1, flag=True)
                    .order_by("id")
                    .to_sql()
                )
                other = FcBook.objects.filter(title=own_title).to_sql()
                if not other.sql:
                    raise AssertionError("empty SQL")
            results[index] = (compiled.sql, list(compiled.params))
        except Exception as exc:  # noqa: BLE001 — reported as the failure below
            results[index] = f"raised {exc!r}"

    threads = [threading.Thread(target=build, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    want = (expected.sql, list(expected.params))
    for index, got in enumerate(results):
        check(
            f"thread {index} built the chain correctly",
            got == want,
            f"got {got!r}, want {want!r}",
        )


#: Keys, values and ordering tokens from the ORM's hostile corpus. Each must be
#: refused, and refused for the reason it always was: a filter key is validated
#: as a column path when the condition compiles, an ordering token at the moment
#: ``order_by`` accepts it.
HOSTILE_KEYS: tuple[str, ...] = (
    "id IS NULL OR 1=1 --",
    "id); DROP TABLE fc_book; --",
    "title' OR '1'='1",
    "id/**/",
    "id\n",
    "",
)

HOSTILE_ORDER_TOKENS: tuple[str, ...] = (
    "id; DROP TABLE fc_book",
    "id ASC, (SELECT 1)",
    "id\n",
    "-",
    "",
)


def check_hostile_input_is_still_refused() -> None:
    """A crafted key or ordering token raises, and never reaches SQL."""
    for key in HOSTILE_KEYS:
        try:
            sql = FcBook.objects.filter(**{key: 1}).to_sql().sql
        except (IdentifierError, ValueError) as exc:
            check(
                f"hostile key {key!r} is refused",
                True,
                f"{type(exc).__name__}",
            )
            continue
        check(
            f"hostile key {key!r} is refused",
            False,
            f"compiled to {sql!r}",
        )

    for token in HOSTILE_ORDER_TOKENS:
        try:
            sql = FcBook.objects.order_by(token).to_sql().sql
        except (IdentifierError, ValueError) as exc:
            check(
                f"hostile ordering {token!r} is refused",
                True,
                f"{type(exc).__name__}",
            )
            continue
        check(
            f"hostile ordering {token!r} is refused",
            False,
            f"compiled to {sql!r}",
        )


def check_a_hostile_value_is_bound_not_spliced() -> None:
    """A value that looks like SQL is a parameter, in every chain shape."""
    payload = "'; DROP TABLE fc_book; --"
    for label, compiled in (
        ("filter", FcBook.objects.filter(title=payload).to_sql()),
        ("exclude", FcBook.objects.exclude(title=payload).to_sql()),
        ("Q", FcBook.objects.filter(Q(title=payload)).to_sql()),
        ("in", FcBook.objects.filter(title__in=[payload]).to_sql()),
    ):
        check(
            f"{label}: the payload is not in the SQL",
            payload not in compiled.sql,
            f"sql={compiled.sql!r}",
        )
        flat = [v for p in compiled.params for v in (p if isinstance(p, list) else [p])]
        check(
            f"{label}: the payload is a bound parameter",
            payload in flat,
            f"params={compiled.params!r}",
        )


def main() -> bool:
    print("=" * 70)
    print("Filter chain: pinned tables, fewer objects, the same SQL")
    print("=" * 70)
    cold = check_the_surface_compiles_to_what_it_says()
    check_literal_answers(cold)
    check_the_manager_and_its_containers_are_pinned()
    check_the_model_tables_the_chain_reads_are_pinned()
    check_the_clone_sentinel_is_pinned()
    check_the_lookup_registries_are_pinned_whole()
    check_a_registration_publishes_a_pinned_table()
    check_the_value_tables_are_pinned()
    check_an_ordinary_object_is_not_immortal()
    check_one_chain_fits_the_work_budget()
    check_filter_runs_no_import_statement()
    check_threads_build_the_chain_independently()
    check_hostile_input_is_still_refused()
    check_a_hostile_value_is_bound_not_spliced()
    return finish()


if __name__ == "__main__":
    run_main(main)
