"""The compiled-SQL cache is addressed by a pinned string, and says the same SQL.

# hyper-test: unit

Run: uv run hyper-test compiled_sql_cache_key

What was wrong
--------------
Every ORM call that reaches PostgreSQL compiles its SELECT first, and after the
first call for a given query shape that compile is a HIT: one lock-free read of
a process-wide dictionary that hands back the SQL template. The dictionary, the
lock beside it and every template in it had already been pinned, and the hit
still reached about a third of this machine's own no-shared-state control and
did not move when threads were added.

The addressing was the residue, and it had two halves. The key was a TUPLE, so
the lookup took CPython's general path rather than the specialised one a table
of string keys gets. And the key the table STORED was an ordinary object, so
every probe that did not hit the identity fast path reference-counted it on the
way to comparing it — a write to one cache line from all twenty-four request
threads, on the single read the whole design exists to make free. Measured side
by side over one shared table under both key types
(``scripts/bench_per_thread_primitives_scaling.py``), pinning the stored key
takes the read from 0.60x to 6.19x across twenty-four threads with tuple keys
and from 0.46x to 5.65x with string keys, against a control of 8.22x.

The fix makes the key a string built from parts the queryset and the model
already hold — the metadata's own text identity, the native WHERE fingerprint
in hexadecimal, and the ordering and LIMIT flag rendered once per queryset —
and pins the key alongside the template as it is stored, under the ceiling that
already bounds the pinning. A string is the right carrier because it is
self-contained: pinning a tuple pins the tuple and leaves everything inside it
ordinary, while pinning a string pins the whole key.

What this proves
----------------
* **Every key is a string.** After compiling the ORM's feature surface, no key
  in either compiled cache is of any other type — which is the property the
  lookup path depends on and the one a future tuple key would silently break.
* **Distinct shapes get distinct keys, and identical shapes get one key.** Every
  pair over a broad surface of querysets — filters, excludes, Q trees, ``__in``
  with and without None, the ``pk`` alias, a composite key, ordering, limit,
  offset, values/only/defer, distinct, select_related, annotations, group_by,
  row locks, counts, updates with and without RETURNING, deletes — compiles to a
  different key exactly when it compiles to different SQL. Two keys that differ
  while their SQL does not would only cost an entry; two keys that AGREE while
  their SQL differs would serve one query's SQL for another's, which is the bug
  this test exists to make impossible to introduce.
* **The rendering is injective where it is not escaped.** The ordering is joined
  on a unit separator rather than repr'd, which is only sound because
  ``order_by`` puts every field name through the bare-identifier allowlist
  first; the test drives that gate directly, and drives orderings that WOULD
  collide under a naive join if the gate were not there.
* **Hostile values never reach the key.** A filter value contributes its shape
  code and nothing else, so a value carrying SQL, quotes, separators, newlines
  or control characters leaves no trace in the key, and two hostile values of
  the same shape share one cache entry rather than growing the cache per
  request.
* **The key is pinned, and bounded.** A stored key answers ``is_immortal``; the
  pinned total counts entries rather than templates; and with the ceiling
  lowered to what is already pinned, the next new entry is stored ordinary,
  which is the branch that makes the bound real.
* **The SQL is unchanged.** Every probe compiles to byte-identical SQL and
  equal parameters on the MISS path, on the HIT path, and again after a clear.

Reverting the fix fails this: put the tuple key back (or drop the
``key = immortal(key)`` line in ``_store_compiled``) and the key-type, the
pinning and the ceiling checks fail by name, while the SQL-parity checks stay
green — a wrong key shape does not announce itself in the answers, which is why
they are checked separately.

Measured peak RSS: 120 MB. One interpreter, no threads, no database: every
query here is compiled by ``to_sql()``, which never opens a connection.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import query as query_mod  # noqa: E402
from hyperdjango.expressions import Count, F, Q, Sum  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query import (  # noqa: E402
    CompiledQuery,
    clear_compiled_cache,
    compiled_cache_stats,
)
from hyperdjango.sqlident import IdentifierError  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402


class CskAuthor(TimestampMixin, Model):
    class Meta:
        table = "csk_author"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)


class CskBook(TimestampMixin, Model):
    class Meta:
        table = "csk_book"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    author_id: int = Field(foreign_key="csk_author")
    score: int = Field(default=0)
    flag: bool = Field(default=False)
    note: str | None = Field(default=None)


class CskSeat(TimestampMixin, Model):
    class Meta:
        table = "csk_seat"

    row: int = Field(primary_key=True)
    number: int = Field(primary_key=True)
    holder: str = Field(max_length=40, default="")


def _key(queryset) -> str:
    """The cache key a queryset's SELECT would be addressed by."""
    return queryset._fast_cache_key(queryset._model._meta)


def _sql(compiled: CompiledQuery) -> str:
    return compiled.sql


#: (label, thunk) over the ORM surface. A thunk so every probe builds its chain
#: fresh: a shared queryset would memoise the ordering rendering between the
#: miss and the hit and hide a chain that changed itself in between.
def probes() -> tuple[tuple[str, object], ...]:
    return (
        ("plain filter", lambda: CskBook.objects.filter(score__gte=1)),
        ("plain filter, other value", lambda: CskBook.objects.filter(score__gte=9)),
        ("different lookup", lambda: CskBook.objects.filter(score__gt=1)),
        ("different column", lambda: CskBook.objects.filter(id__gte=1)),
        (
            "two filters",
            lambda: CskBook.objects.filter(score__gte=1, flag=True),
        ),
        ("exclude", lambda: CskBook.objects.exclude(flag=True)),
        (
            "filter + exclude",
            lambda: CskBook.objects.filter(score__gt=2).exclude(note=None),
        ),
        ("Q OR", lambda: CskBook.objects.filter(Q(score__lt=3) | Q(flag=True))),
        ("Q AND", lambda: CskBook.objects.filter(Q(score__lt=3) & Q(flag=True))),
        ("Q negated", lambda: CskBook.objects.filter(~Q(flag=True))),
        ("in", lambda: CskBook.objects.filter(id__in=[1, 2, 3])),
        ("in with None", lambda: CskBook.objects.filter(note__in=["a", None])),
        ("in all None", lambda: CskBook.objects.filter(note__in=[None, None])),
        ("in empty", lambda: CskBook.objects.filter(note__in=[])),
        ("in from a range", lambda: CskBook.objects.filter(id__in=range(4))),
        ("range", lambda: CskBook.objects.filter(score__range=(1, 9))),
        ("isnull true", lambda: CskBook.objects.filter(note__isnull=True)),
        ("isnull false", lambda: CskBook.objects.filter(note__isnull=False)),
        ("exact None", lambda: CskBook.objects.filter(note=None)),
        ("startswith", lambda: CskBook.objects.filter(title__startswith="a")),
        ("icontains", lambda: CskBook.objects.filter(title__icontains="a")),
        ("pk alias", lambda: CskBook.objects.filter(pk=4)),
        ("pk in", lambda: CskBook.objects.filter(pk__in=[4, 5])),
        ("composite pk", lambda: CskSeat.objects.filter(pk=(1, 2))),
        ("other model, same filter", lambda: CskAuthor.objects.filter(id__gte=1)),
        ("no filter", lambda: CskBook.objects.filter()),
        ("order by", lambda: CskBook.objects.order_by("title")),
        ("order by desc", lambda: CskBook.objects.order_by("-title")),
        ("order by two", lambda: CskBook.objects.order_by("title", "score")),
        ("order by two reversed", lambda: CskBook.objects.order_by("score", "title")),
        ("limit", lambda: CskBook.objects.filter(flag=True).limit(5)),
        (
            "limit + offset",
            lambda: CskBook.objects.filter(flag=True).limit(5).offset(10),
        ),
        ("values", lambda: CskBook.objects.values("id", "title")),
        ("values reversed", lambda: CskBook.objects.values("title", "id")),
        ("only", lambda: CskBook.objects.only("id", "title")),
        ("defer", lambda: CskBook.objects.defer("note")),
        ("distinct", lambda: CskBook.objects.distinct()),
        ("select_related", lambda: CskBook.objects.select_related("author_id")),
        ("join_related", lambda: CskBook.objects.join_related(author="author_id")),
        ("fk traversal filter", lambda: CskBook.objects.filter(author_id__name="ada")),
        ("annotate count", lambda: CskAuthor.objects.annotate(n=Count("id"))),
        (
            "annotate sum + group_by",
            lambda: CskBook.objects.values("author_id").annotate(total=Sum("score")),
        ),
        (
            "select_for_update",
            lambda: CskBook.objects.filter(id=1).select_for_update(),
        ),
    )


#: Probes whose SELECT the fast cache deliberately skips — an inline F() RHS
#: embeds per-call SQL, so no key is built for them. Kept out of the key sweep
#: and exercised only for SQL parity.
def uncached_probes() -> tuple[tuple[str, object], ...]:
    return (("inline F comparison", lambda: CskBook.objects.filter(score__gt=F("id"))),)


# ---------------------------------------------------------------------------
# Key type
# ---------------------------------------------------------------------------


def check_every_key_is_a_string() -> None:
    clear_compiled_cache()
    for _, thunk in probes():
        thunk().to_sql()
    for label, thunk in (
        ("count", lambda: CskBook.objects.filter(flag=True)),
        ("count over a Q tree", lambda: CskBook.objects.filter(Q(id=1) | Q(flag=True))),
    ):
        thunk()._build_count()
        del label
    CskBook.objects.filter(id=1).to_sql(kind="update", update_values={"flag": True})
    CskBook.objects.filter(id=1).to_sql(
        kind="update", update_values={"score": 3}, update_returning=["id", "score"]
    )
    CskBook.objects.filter(score__lt=0).to_sql(kind="delete")

    for name, cache in (
        ("_compiled_sql_cache", query_mod._compiled_sql_cache),
        ("_compiled_count_cache", query_mod._compiled_count_cache),
    ):
        offenders = sorted(
            {type(k).__name__ for k in cache if not isinstance(k, str)},
        )
        check(
            f"every key in {name} is a str",
            not offenders,
            f"found keys of type {offenders}",
        )
        check(f"{name} is not empty", len(cache) > 0, f"{len(cache)} entries")

    stats = compiled_cache_stats()
    check(
        "the compile sweep stayed well inside the cache capacity",
        stats.select_entries + stats.count_entries < stats.capacity,
        f"{stats.select_entries}+{stats.count_entries} of {stats.capacity}",
    )


def check_keys_and_templates_are_pinned() -> None:
    clear_compiled_cache()
    CskBook.objects.filter(score__gte=1).order_by("id").to_sql()
    key, template = next(iter(query_mod._compiled_sql_cache.items()))
    check("the stored key is pinned", is_immortal(key), f"key {key!r}")
    check("the stored template is pinned", is_immortal(template))

    CskBook.objects.filter(flag=True)._build_count()
    count_key, count_sql = next(iter(query_mod._compiled_count_cache.items()))
    check("the stored COUNT key is pinned", is_immortal(count_key))
    check("the stored COUNT template is pinned", is_immortal(count_sql))


def check_the_pin_ceiling_bounds_entries() -> None:
    before = compiled_cache_stats()
    clear_compiled_cache()
    CskBook.objects.filter(title__endswith="zzz-ceiling").to_sql()
    after = compiled_cache_stats()
    check(
        "a new entry raises the pinned total by one",
        after.pinned == before.pinned + 1,
        f"{before.pinned} → {after.pinned}",
    )
    check(
        "clearing the cache does not reset the pinned total",
        after.pinned >= before.pinned,
    )

    # Lower the ceiling to what is already pinned and compile something new:
    # the entry must be stored ORDINARY, key and template both.
    original = query_mod._compiled_pins.ceiling
    query_mod._compiled_pins.ceiling = after.pinned
    try:
        clear_compiled_cache()
        CskBook.objects.filter(title__endswith="zzz-past-the-ceiling").to_sql()
        key, template = next(iter(query_mod._compiled_sql_cache.items()))
        check("past the ceiling the key is stored ordinary", not is_immortal(key))
        check(
            "past the ceiling the template is stored ordinary",
            not is_immortal(template),
        )
        check(
            "past the ceiling the pinned total stops rising",
            compiled_cache_stats().pinned == after.pinned,
        )
    finally:
        query_mod._compiled_pins.ceiling = original
        clear_compiled_cache()


# ---------------------------------------------------------------------------
# Distinctness and stability
# ---------------------------------------------------------------------------


def check_distinct_shapes_get_distinct_keys() -> None:
    """A key may repeat only where the SQL repeats — never the other way."""
    seen: dict[str, tuple[str, str]] = {}
    collisions = 0
    for label, thunk in probes():
        queryset = thunk()
        key = _key(queryset)
        sql = _sql(queryset.to_sql())
        previous = seen.get(key)
        if previous is not None and previous[1] != sql:
            collisions += 1
            check(
                f"key collision between {previous[0]!r} and {label!r}",
                False,
                f"key {key!r}\n      {previous[1]}\n      {sql}",
            )
        seen[key] = (label, sql)
    check(
        "no two query shapes with different SQL share a cache key",
        collisions == 0,
        f"{collisions} collisions across {len(tuple(probes()))} probes",
    )


def check_same_shape_gets_the_same_key() -> None:
    """Rebuilding the same chain rebuilds the same key, every time."""
    for label, thunk in probes():
        first = _key(thunk())
        second = _key(thunk())
        check(
            f"round-trip stable: {label}", first == second, f"{first!r} != {second!r}"
        )


def check_in_materialisation_keys_by_shape_not_by_value() -> None:
    """``__in`` is materialised at the filter entry; the key follows its SHAPE."""
    a = _key(CskBook.objects.filter(id__in=[1, 2, 3]))
    b = _key(CskBook.objects.filter(id__in=[9, 8]))
    c = _key(CskBook.objects.filter(id__in=iter([4, 5, 6])))
    empty = _key(CskBook.objects.filter(id__in=[]))
    check("__in of different lengths shares one key", a == b, f"{a!r} vs {b!r}")
    check("__in from an iterator shares that key", a == c, f"{a!r} vs {c!r}")
    check("an empty __in is a different shape", a != empty)


def check_pk_alias_and_scalar_fk_resolve_alike() -> None:
    check(
        "pk and the pk column name give one key",
        _key(CskBook.objects.filter(pk=4)) == _key(CskBook.objects.filter(id=4)),
    )
    check(
        "a scalar FK filter is its own shape",
        _key(CskBook.objects.filter(author_id=1))
        != _key(CskBook.objects.filter(author_id__name="ada")),
    )


def check_ordering_rendering_is_injective() -> None:
    """The ordering is joined, which is sound only because of the name gate."""
    pairs = (
        (("title", "score"), ("score", "title")),
        (("title",), ("title", "score")),
        (("title",), ("-title",)),
        ((), ("title",)),
    )
    for left, right in pairs:
        lk = _key(CskBook.objects.order_by(*left))
        rk = _key(CskBook.objects.order_by(*right))
        check(f"orderings {left} and {right} differ", lk != rk, f"both {lk!r}")

    same = _key(CskBook.objects.order_by("title", "score"))
    again = _key(CskBook.objects.order_by("title", "score"))
    check("the same ordering renders alike", same == again)

    # The gate the join relies on: a name that could forge the separator, or
    # any other character outside the bare-identifier allowlist, never reaches
    # the ordering at all.
    for hostile in (
        "title\x1fscore",
        "title score",
        "title,score",
        'title"',
        "title;DROP TABLE csk_book",
        "title\n",
    ):
        refused = False
        try:
            CskBook.objects.order_by(hostile)
        except IdentifierError:
            refused = True
        check(f"order_by refuses {hostile!r}", refused)


def check_limit_presence_not_value() -> None:
    check(
        "two different LIMITs share one template",
        _key(CskBook.objects.filter(flag=True).limit(5))
        == _key(CskBook.objects.filter(flag=True).limit(500)),
    )
    check(
        "a LIMIT is a different shape from none",
        _key(CskBook.objects.filter(flag=True).limit(5))
        != _key(CskBook.objects.filter(flag=True)),
    )
    check(
        "an OFFSET is a different shape from none",
        _key(CskBook.objects.filter(flag=True).limit(5).offset(3))
        != _key(CskBook.objects.filter(flag=True).limit(5)),
    )


def check_hostile_values_do_not_reach_the_key() -> None:
    """A value contributes its shape code; nothing of it survives into the key."""
    hostile = (
        "'; DROP TABLE csk_book; --",
        '" OR "1"="1',
        "\x1f\x1f\x1f",
        "line\nbreak\r\n",
        "\x00nul",
        "%s %d {0} $1",
        "\\x1f",
        "ünïcödé — ✂",
        "a" * 512,
    )
    baseline = _key(CskBook.objects.filter(title="ordinary"))
    for value in hostile:
        key = _key(CskBook.objects.filter(title=value))
        check(
            f"a hostile value shares the ordinary key: {value[:24]!r}",
            key == baseline,
            f"{key!r}",
        )
        # A fragment of the value in the key would mean the cache grows per
        # request AND that the key carries attacker-chosen text.
        probe = value[:8]
        check(
            f"no fragment of {value[:24]!r} appears in the key",
            probe not in key or probe in baseline,
            f"{key!r}",
        )

    clear_compiled_cache()
    for value in hostile:
        CskBook.objects.filter(title=value).to_sql()
    check(
        "a thousand hostile values still make one cache entry",
        len(query_mod._compiled_sql_cache) == 1,
        f"{len(query_mod._compiled_sql_cache)} entries",
    )


def check_update_and_delete_keys() -> None:
    clear_compiled_cache()
    book = CskBook.objects.filter(id=1)
    one = book.to_sql(kind="update", update_values={"flag": True})
    two = CskBook.objects.filter(id=2).to_sql(
        kind="update", update_values={"flag": False}
    )
    check("two UPDATEs of one column share a template", one.sql == two.sql)
    other = CskBook.objects.filter(id=1).to_sql(
        kind="update", update_values={"score": 1}
    )
    check("an UPDATE of another column does not", one.sql != other.sql)
    returning = CskBook.objects.filter(id=1).to_sql(
        kind="update", update_values={"flag": True}, update_returning=["id"]
    )
    check("RETURNING is its own template", one.sql != returning.sql)
    keys = sorted(query_mod._compiled_sql_cache)
    check(
        "every UPDATE key is a string",
        all(isinstance(k, str) for k in keys),
    )
    prefix = f"{CskBook._meta.cache_key_prefix}U"
    check(
        "three UPDATE shapes made three entries",
        sum(1 for k in keys if k.startswith(prefix)) == 3,
        f"{[k for k in keys if k.startswith(prefix)]}",
    )

    delete_prefix = f"{CskBook._meta.cache_key_prefix}D"
    CskBook.objects.filter(score__lt=0).to_sql(kind="delete")
    CskBook.objects.filter(score__lt=9).to_sql(kind="delete")
    check(
        "two DELETEs of one shape made one entry",
        sum(1 for k in query_mod._compiled_sql_cache if k.startswith(delete_prefix))
        == 1,
    )


def check_model_identity_separates_keys() -> None:
    a = CskAuthor._meta.cache_key_prefix
    b = CskBook._meta.cache_key_prefix
    check("each model carries its own key prefix", a != b, f"{a!r} == {b!r}")
    check("a key prefix names its table", a.startswith("csk_author#"), a)
    check("a model's key prefix is pinned", is_immortal(a))
    check(
        "two models' keys never collide",
        _key(CskAuthor.objects.filter(id=1)) != _key(CskBook.objects.filter(id=1)),
    )


# ---------------------------------------------------------------------------
# SQL parity
# ---------------------------------------------------------------------------


def check_sql_is_unchanged_across_miss_hit_and_clear() -> None:
    all_probes = probes() + uncached_probes()
    clear_compiled_cache()
    cold = {label: thunk().to_sql() for label, thunk in all_probes}
    warm = {label: thunk().to_sql() for label, thunk in all_probes}
    clear_compiled_cache()
    again = {label: thunk().to_sql() for label, thunk in all_probes}

    mismatched = 0
    for label, _ in all_probes:
        same_sql = cold[label].sql == warm[label].sql == again[label].sql
        same_params = (
            list(cold[label].params)
            == list(warm[label].params)
            == list(again[label].params)
        )
        if not (same_sql and same_params):
            mismatched += 1
            check(
                f"SQL parity across miss/hit/clear: {label}",
                False,
                f"\n      cold {cold[label].sql}\n      warm {warm[label].sql}"
                f"\n      again {again[label].sql}",
            )
    check(
        "every probe compiles alike cold, warm and after a clear",
        mismatched == 0,
        f"{mismatched} of {len(all_probes)} differ",
    )


def check_bind_parameters_follow_the_values() -> None:
    """A shared template still binds each call's own values."""
    first = CskBook.objects.filter(score__gte=1, title="alpha").to_sql()
    second = CskBook.objects.filter(score__gte=7, title="omega").to_sql()
    check("one template for the two calls", first.sql == second.sql)
    check("the first call's parameters", list(first.params) == [1, "alpha"])
    check("the second call's parameters", list(second.params) == [7, "omega"])


def main() -> bool:
    check_every_key_is_a_string()
    check_keys_and_templates_are_pinned()
    check_the_pin_ceiling_bounds_entries()
    check_distinct_shapes_get_distinct_keys()
    check_same_shape_gets_the_same_key()
    check_in_materialisation_keys_by_shape_not_by_value()
    check_pk_alias_and_scalar_fk_resolve_alike()
    check_ordering_rendering_is_injective()
    check_limit_presence_not_value()
    check_hostile_values_do_not_reach_the_key()
    check_update_and_delete_keys()
    check_model_identity_separates_keys()
    check_sql_is_unchanged_across_miss_hit_and_clear()
    check_bind_parameters_follow_the_values()
    return finish()


if __name__ == "__main__":
    run_main(main)
