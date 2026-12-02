"""The compiled-SQL cache pins what it hands back, within a stated ceiling.

# hyper-test: unit

Run: uv run hyper-test compiled_sql_cache_pinned

What was wrong
--------------
Every ORM call that reaches PostgreSQL compiles its SELECT first, and on the
second and every later call for the same query shape that compile is a HIT: a
lock-free read of one process-wide dict which hands back the SQL template, plus
bind-value collection. The lock-free read is the design and it is right. What
it hands back was the problem.

The template is ONE string shared by every thread that ever runs that query, and
on the free-threaded interpreter handing back a shared object writes its
reference count — twenty-four request threads, one cache line. Measured against
this machine's own no-shared-state control the hit path reached 16 % of it and
adding threads did not move it: 766 K ops/s on one thread, 790 K on twenty-four.
The dict itself, the lock beside it and the native WHERE-fingerprint hash the
key is built from were ordinary shared objects for the same reason, each read
once per compile.

Why this needed a ceiling and the other pins did not
----------------------------------------------------
An immortal object is never freed, so pinning is only ever legitimate for
something that lives for the process — and this cache is BOUNDED and clears
wholesale when it overflows. In a normal application the number of distinct
query shapes is decided by program text (one per ORM call site) and the cache
never overflows, but a shape that folds variable data into its fingerprint can
grow without limit, and a pinned template dropped by a clear is memory the
process keeps.

So the bound is stated instead of assumed: a cumulative counter that only ever
rises decides whether a template is pinned, and past ``_COMPILED_PIN_MAX`` the
cache stores ordinary strings, which are correct and merely contended. At most
that many templates are pinned over the life of the process, however many times
the cache clears.

What this proves
----------------
Three things, and the third is what keeps the first two honest:

* the OBJECTS the hit path reads and returns answer ``is_immortal`` — both
  compiled caches, the lock, the native fingerprint hash, the passthrough-suffix
  table the parameter collector reads off the class, and every template either
  cache holds after a broad compile sweep;
* the CEILING holds — the whole ORM feature surface compiled here occupies a
  small, reported number of entries against a capacity of thousands; the pinned
  total never exceeds the ceiling; clearing the cache does NOT reset it, so the
  ceiling is a statement about the process and not about one cache generation;
  and with the ceiling lowered to what has already been pinned, the next new
  template is stored ORDINARY rather than pinned, which is the branch that makes
  the bound real rather than aspirational;
* the ANSWERS are untouched — forty-odd querysets spanning filter, exclude, Q
  trees, negation, ``__in``/``__range``/``isnull``, the ``pk`` alias and a
  composite one, ordering, limit and offset, ``values``/``only``/``defer``,
  distinct, ``select_related``, ``join_related``, annotations, aggregates,
  ``group_by``, ``select_for_update``, CTEs, ``Exists``/``NotExists``, counts,
  updates with and without ``RETURNING``, updates through ``F``, and deletes —
  compile to byte-identical SQL and equal parameters on the MISS path (cold
  cache) and on the HIT path (warm), and the same again after a clear. A pin
  that changed what the ORM emits would be a far worse bug than the one it
  fixes.

Reverting the fix fails this: replace ``hyperdjango/query.py``'s import of
``immortal`` with an identity stub — which reverts the two cache dicts, the
lock, the native hash binding and the per-template pin, and nothing else — and
the object checks fail, each naming the object that is no longer pinned, while
every answer check and the ceiling arithmetic stay green.

Measured peak RSS: 121 MB. One interpreter, no threads, no database: every
query here is compiled by ``to_sql()``, which never opens a connection.
"""

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import query as query_mod  # noqa: E402
from hyperdjango.expressions import Count, Exists, F, OuterRef, Q, Sum  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query import (  # noqa: E402
    CompiledQuery,
    QuerySet,
    clear_compiled_cache,
    compiled_cache_stats,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

WHY = (
    "the compiled-SQL hit path reads it on every query, so while it is an "
    "ordinary object each of those reads is a reference count all twenty-four "
    "request threads write to the same cache line"
)


class CscAuthor(TimestampMixin, Model):
    class Meta:
        table = "csc_author"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)
    country: str = Field(max_length=2, default="")


class CscBook(TimestampMixin, Model):
    class Meta:
        table = "csc_book"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    author_id: int = Field(foreign_key="csc_author")
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)
    note: str | None = Field(default=None)


class CscReview(TimestampMixin, Model):
    class Meta:
        table = "csc_review"

    id: int = Field(primary_key=True, auto=True)
    book_id: int = Field(foreign_key="csc_book")
    stars: int = Field(default=0)


class CscSeat(TimestampMixin, Model):
    class Meta:
        table = "csc_seat"

    row: int = Field(primary_key=True)
    number: int = Field(primary_key=True)
    holder: str = Field(max_length=40, default="")


def _as_compiled(built: tuple[str, list]) -> CompiledQuery:
    """Wrap a ``(sql, params)`` pair from a builder as the record ``to_sql`` returns."""
    sql, params = built
    return CompiledQuery(sql=sql, params=list(params), kind="COUNT")


#: The ORM feature surface, as (label, thunk). A thunk rather than a queryset so
#: every probe builds its chain fresh on each pass — a cached queryset would
#: memoize nothing this cache is about, but it would hide a chain that mutated
#: itself between the miss and the hit.
def probes() -> tuple[tuple[str, object], ...]:
    return (
        ("plain filter", lambda: CscBook.objects.filter(score__gte=1).to_sql()),
        (
            "two filters",
            lambda: CscBook.objects.filter(score__gte=1, flag=True).to_sql(),
        ),
        ("exclude", lambda: CscBook.objects.exclude(flag=True).to_sql()),
        (
            "filter + exclude",
            lambda: CscBook.objects.filter(score__gt=2).exclude(note=None).to_sql(),
        ),
        (
            "Q OR",
            lambda: CscBook.objects.filter(Q(score__lt=3) | Q(flag=True)).to_sql(),
        ),
        (
            "Q AND nested",
            lambda: CscBook.objects.filter(
                Q(score__gte=1) & (Q(flag=False) | Q(title__icontains="x"))
            ).to_sql(),
        ),
        ("Q negated", lambda: CscBook.objects.filter(~Q(flag=True)).to_sql()),
        ("in", lambda: CscBook.objects.filter(id__in=[1, 2, 3]).to_sql()),
        (
            "in from a generator",
            lambda: CscBook.objects.filter(id__in=range(4)).to_sql(),
        ),
        ("range", lambda: CscBook.objects.filter(score__range=(1, 9)).to_sql()),
        ("isnull true", lambda: CscBook.objects.filter(note__isnull=True).to_sql()),
        ("isnull false", lambda: CscBook.objects.filter(note__isnull=False).to_sql()),
        ("exact None", lambda: CscBook.objects.filter(note=None).to_sql()),
        ("startswith", lambda: CscBook.objects.filter(title__startswith="a").to_sql()),
        ("icontains", lambda: CscBook.objects.filter(title__icontains="a").to_sql()),
        ("pk alias", lambda: CscBook.objects.filter(pk=4).to_sql()),
        ("pk in", lambda: CscBook.objects.filter(pk__in=[4, 5]).to_sql()),
        ("composite pk", lambda: CscSeat.objects.filter(pk=(1, 2)).to_sql()),
        ("order by", lambda: CscBook.objects.order_by("title").to_sql()),
        ("order by desc", lambda: CscBook.objects.order_by("-score", "id").to_sql()),
        ("limit", lambda: CscBook.objects.filter(flag=True).limit(5).to_sql()),
        (
            "limit + offset",
            lambda: CscBook.objects.filter(flag=True).limit(5).offset(10).to_sql(),
        ),
        ("values", lambda: CscBook.objects.values("id", "title").to_sql()),
        (
            "values_list flat",
            lambda: CscBook.objects.values_list("id", flat=True).to_sql(),
        ),
        ("only", lambda: CscBook.objects.only("id", "title").to_sql()),
        ("defer", lambda: CscBook.objects.defer("note").to_sql()),
        ("distinct", lambda: CscBook.objects.distinct().to_sql()),
        (
            "select_related",
            lambda: CscBook.objects.select_related("author_id").to_sql(),
        ),
        (
            "join_related",
            lambda: CscBook.objects.join_related(author="author_id").to_sql(),
        ),
        (
            "fk traversal filter",
            lambda: CscBook.objects.filter(author_id__name="ada").to_sql(),
        ),
        (
            "annotate count",
            lambda: CscAuthor.objects.annotate(n=Count("id")).to_sql(),
        ),
        (
            "annotate sum + group_by",
            lambda: (
                CscBook.objects.values("author_id")
                .annotate(total=Sum("score"))
                .to_sql()
            ),
        ),
        (
            "select_for_update",
            lambda: CscBook.objects.filter(id=1).select_for_update().to_sql(),
        ),
        (
            "with_cte",
            lambda: (
                CscBook.objects.values("id")
                .with_cte("roots", "SELECT id FROM csc_book WHERE score > {0}", 5)
                .where_raw("id IN (SELECT id FROM roots)")
                .to_sql()
            ),
        ),
        (
            "Exists",
            lambda: CscBook.objects.filter(
                Exists(CscReview.objects.filter(book_id=OuterRef("id"), stars__gte=4))
            ).to_sql(),
        ),
        (
            "NotExists via exclude",
            lambda: CscBook.objects.exclude(
                Exists(CscReview.objects.filter(book_id=OuterRef("id")))
            ).to_sql(),
        ),
        # ``to_sql`` has no COUNT kind — ``count()`` is async and goes to the
        # database — so the COUNT compile is reached through its builder
        # directly. It is the second compiled cache and has to be covered.
        (
            "count",
            lambda: _as_compiled(CscBook.objects.filter(flag=True)._build_count()),
        ),
        (
            "count over a Q tree",
            lambda: _as_compiled(
                CscBook.objects.filter(Q(score__gt=1) | Q(flag=True))._build_count()
            ),
        ),
        ("delete", lambda: CscBook.objects.filter(score__lt=0).to_sql(kind="delete")),
        (
            "update",
            lambda: CscBook.objects.filter(id=1).to_sql(
                kind="update", update_values={"flag": True}
            ),
        ),
        (
            "update returning",
            lambda: CscBook.objects.filter(id=1).to_sql(
                kind="update",
                update_values={"score": 3},
                update_returning=["id", "score"],
            ),
        ),
        (
            "update through F",
            lambda: CscBook.objects.filter(id=1).to_sql(
                kind="update", update_values={"score": F("score") + 1}
            ),
        ),
    )


#: What an UPDATE probe's updated_at bind is compared as.
STAMP = "<updated_at stamp>"


def _compile_all() -> dict[str, tuple[str, list]]:
    """Compile every probe once and return its SQL and parameters by label."""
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


# ---------------------------------------------------------------------------
# The objects
# ---------------------------------------------------------------------------


def check_module_tables_are_pinned() -> None:
    named: tuple[tuple[str, object], ...] = (
        (
            "_compiled_sql_cache (read on every SELECT compile)",
            query_mod._compiled_sql_cache,
        ),
        (
            "_compiled_count_cache (read on every COUNT compile)",
            query_mod._compiled_count_cache,
        ),
        ("_compiled_cache_lock", query_mod._compiled_cache_lock),
        (
            "_native_where_hash (the fingerprint the key is built from)",
            query_mod._native_where_hash,
        ),
        ("QuerySet._PASSTHROUGH_SUFFIXES", QuerySet._PASSTHROUGH_SUFFIXES),
    )
    for label, obj in named:
        check(f"pinned: query.{label}", is_immortal(obj), WHY)


def check_every_stored_template_is_pinned() -> None:
    """What the hit hands back, for every shape the sweep compiled."""
    for cache_name, cache in (
        ("_compiled_sql_cache", query_mod._compiled_sql_cache),
        ("_compiled_count_cache", query_mod._compiled_count_cache),
    ):
        entries = list(cache.items())
        check(
            f"{cache_name} actually holds templates to check",
            len(entries) > 0,
            f"{cache_name} is empty, so the sweep below proves nothing",
        )
        for index, (_key, sql) in enumerate(entries):
            check(
                f"pinned: {cache_name} template {index} ({sql[:44]!r}…)",
                is_immortal(sql),
                WHY,
            )


def check_an_ordinary_string_is_not_immortal() -> None:
    """The probe has to be able to answer False, or every pin check is vacuous."""
    built = "".join(["SELECT ", "csc_not_pinned"])
    check(
        "is_immortal answers False for a freshly built string",
        not is_immortal(built),
        "is_immortal answered True for a string nothing pinned",
    )


# ---------------------------------------------------------------------------
# The ceiling
# ---------------------------------------------------------------------------


def check_the_shape_count_is_bounded_by_program_text(surface: int) -> None:
    """How many entries the whole feature surface above actually occupies.

    The number is reported, not just asserted, because it is the evidence for
    the bound: the shapes an application reaches come from its ORM call sites,
    and this file's forty-odd call sites are a generous stand-in for one.
    """
    stats = compiled_cache_stats()
    print(
        f"    compiled-SQL cache after {surface} distinct call sites: "
        f"{stats.select_entries} SELECT entries, {stats.count_entries} COUNT "
        f"entries, {stats.pinned} pinned, ceiling {stats.pin_ceiling}, "
        f"capacity {stats.capacity}"
    )
    total = stats.select_entries + stats.count_entries
    check(
        "the feature surface fits well inside the cache capacity",
        total <= stats.capacity // 8,
        f"{total} entries against a capacity of {stats.capacity}: the shape "
        f"set is not bounded by program text the way the ceiling assumes",
    )
    check(
        "every entry is a distinct shape, not a per-call one",
        total <= surface * 2,
        f"{surface} call sites produced {total} cache entries, so something "
        f"in the key is varying per call",
    )
    check(
        "the pinned total never exceeds the ceiling",
        stats.pinned <= stats.pin_ceiling,
        f"pinned {stats.pinned} against a ceiling of {stats.pin_ceiling}",
    )
    check(
        "the ceiling is the cache capacity",
        stats.pin_ceiling == stats.capacity,
        f"ceiling {stats.pin_ceiling}, capacity {stats.capacity}",
    )


def check_a_clear_does_not_reset_the_pinned_total() -> None:
    """Otherwise the ceiling would bound one cache generation, not the process."""
    before = compiled_cache_stats().pinned
    clear_compiled_cache()
    after = compiled_cache_stats()
    check(
        "clearing the cache empties it",
        after.select_entries == 0 and after.count_entries == 0,
        f"{after.select_entries} SELECT / {after.count_entries} COUNT entries left",
    )
    check(
        "clearing the cache does NOT reset the pinned total",
        after.pinned == before,
        f"pinned went {before} → {after.pinned}; the ceiling would then bound "
        f"a cache generation rather than the process",
    )


def check_past_the_ceiling_a_template_is_stored_ordinary() -> None:
    """The branch that makes the bound real rather than aspirational.

    Lowering the ceiling to what has already been pinned is the same state a
    process reaches after pinning ``_COMPILED_PIN_MAX`` templates, without
    having to compile that many.
    """
    original = query_mod._compiled_pins.ceiling
    clear_compiled_cache()
    try:
        query_mod._compiled_pins.ceiling = compiled_cache_stats().pinned
        check(
            "pinning is closed once the total has reached the ceiling",
            not compiled_cache_stats().pinning_is_open,
            "pinning_is_open still True with the total at the ceiling",
        )
        compiled = CscBook.objects.filter(score__lte=987654).order_by("ratio").to_sql()
        stored = [
            sql
            for sql in query_mod._compiled_sql_cache.values()
            if "csc_book" in sql and "ratio" in sql
        ]
        check(
            "the over-ceiling shape was still cached",
            len(stored) == 1,
            f"{len(stored)} matching templates cached",
        )
        check(
            "the over-ceiling template was stored ORDINARY, not pinned",
            len(stored) == 1 and not is_immortal(stored[0]),
            "a template was pinned past the ceiling, so the bound does not hold",
        )
        check(
            "the pinned total did not move past the ceiling",
            compiled_cache_stats().pinned == query_mod._compiled_pins.ceiling,
            f"pinned {compiled_cache_stats().pinned} against ceiling "
            f"{query_mod._compiled_pins.ceiling}",
        )
        check(
            "the over-ceiling query still compiled correctly",
            '"score" <= $1' in compiled.sql and compiled.params == [987654],
            f"got {compiled.sql!r} {compiled.params!r}",
        )
    finally:
        query_mod._compiled_pins.ceiling = original
        clear_compiled_cache()


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------


def check_miss_and_hit_compile_identically() -> None:
    """A cold compile and a warm one must be byte-identical, everywhere."""
    clear_compiled_cache()
    cold = _compile_all()
    warm = _compile_all()
    again = _compile_all()
    for label in cold:
        check(
            f"answer: {label} — the hit matches the miss",
            warm[label] == cold[label],
            f"miss {cold[label]!r} vs hit {warm[label]!r}",
        )
        check(
            f"answer: {label} — a third compile still matches",
            again[label] == cold[label],
            f"miss {cold[label]!r} vs third {again[label]!r}",
        )
    clear_compiled_cache()
    recold = _compile_all()
    for label in cold:
        check(
            f"answer: {label} — a recompile after a clear matches",
            recold[label] == cold[label],
            f"miss {cold[label]!r} vs after-clear {recold[label]!r}",
        )
    return cold


def check_a_few_answers_are_what_they_should_be(cold) -> None:
    """A handful of literal expectations, so parity cannot be parity with junk."""
    expectations: tuple[tuple[str, str, list], ...] = (
        ("pk alias", '"id" = $1', [4]),
        ("in", '"id" = ANY($1)', [[1, 2, 3]]),
        ("isnull true", '"note" IS NULL', []),
        ("limit", "LIMIT $2", [True, 5]),
        ("count", "SELECT COUNT(*)", [True]),
    )
    for label, fragment, params in expectations:
        sql, got = cold[label]
        check(
            f"answer: {label} emits {fragment!r}",
            fragment in sql,
            f"got {sql!r}",
        )
        check(
            f"answer: {label} binds {params!r}",
            got == params,
            f"got {got!r}",
        )


def main() -> bool:
    print("=" * 70)
    print("Compiled-SQL cache: pinned within a stated ceiling; the SQL holds")
    print("=" * 70)
    cold = check_miss_and_hit_compile_identically()
    check_a_few_answers_are_what_they_should_be(cold)
    check_module_tables_are_pinned()
    check_every_stored_template_is_pinned()
    check_an_ordinary_string_is_not_immortal()
    check_the_shape_count_is_bounded_by_program_text(len(probes()))
    check_a_clear_does_not_reset_the_pinned_total()
    check_past_the_ceiling_a_template_is_stored_ordinary()
    return finish()


if __name__ == "__main__":
    run_main(main)
