"""A query-cache hit is a shared read-only snapshot, and the platform says so.

# hyper-test: db_isolated

Run: uv run hyper-test query_cache_snapshot_contract

What was wrong
--------------
``QuerySet.all()`` on a cache hit returns the STORED object. Two callers of the
same cached query are handed the same list holding the same model instances, so
a caller that mutates one changes what every other caller of that query sees —
on this thread and on every other — until the entry's TTL runs out or a write
bumps its table's version.

That was true and undocumented. It is the single most consequential thing to
know about this cache and there was nothing to read: the module described its
version counters in detail and said nothing at all about what a hit hands back.
A caller sorting a result in place, or stamping a computed field onto a row,
would corrupt every later reader of that query and see nothing wrong in its own
request.

It was also the open question behind the platform's clearest scaling finding. A
hit scales about 1.5x across twenty-four threads against a machine control near
6x, and it does so identically at ten rows and at a hundred, so the cost is per
HIT rather than per row: twenty-four threads reference-counting one shared list
and one shared set of instances. Both ways of not sharing were measured on
``scripts/bench_query_cache_hit_bisect.py`` and both cost more than they save —
hydrating fresh rows 86/92/89 per cent of throughput, copying the list without
copying the rows 19 per cent at one thread and 39 at twenty-four, because a list
copy reference-counts every row it copies. So the contract is stated instead of
enforced, and this file is what holds the statement to the behaviour.

What this proves
----------------
Against a live database, with the cache configured exactly as an application
configures it:

* two callers of the same cached query are handed THE SAME list object, and the
  same row objects inside it — identity, not equality;
* a mutation by one caller IS visible to the other, in all three shapes the
  contract names: appending to the list, assigning to a field of a row, and
  sorting the list in place. This is asserted as the DOCUMENTED behaviour: the
  point is not that mutation is good, it is that the documented contract and the
  code agree, so a future change that starts copying fails here and has to
  update the contract deliberately;
* the sharing stops exactly where the contract says it stops — a write to the
  table bumps the version, the next call misses, and what comes back then is a
  fresh list of fresh rows carrying the written value, with the mutations gone;
* a caller that copies first is unaffected, which is the remedy the contract
  names;
* a miss (cache disabled, or a different query) hands back a NEW list every
  time, so the sharing is a property of the hit and not of the ORM;
* the module and the manager's ``get`` both carry the contract in their
  documentation, and both name what a mutating caller must do instead — because
  a contract nobody can read is not a contract.

Reverting the fix fails this: the documentation checks read the module and
method docstrings and fail when the contract paragraph is removed; the behaviour
checks fail if ``get`` starts returning a copy without the contract being
rewritten.

Measured peak RSS: 96 MB. One interpreter, no threads, one small table.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import query_cache as query_cache_mod  # noqa: E402
from hyperdjango.cache import LocMemCache  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    CacheStats,
    DependencyTracker,
    LocalTableVersions,
    QueryCacheManager,
    SharedTableVersions,
    VersionSnapshot,
    configure_query_cache,
    get_query_cache,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()

TABLE = "qcsc_widget"


class QcscWidget(TimestampMixin, Model):
    class Meta:
        table = TABLE
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True)
    name: str = Field(max_length=40)
    score: int = Field(default=0)


def _queryset():
    """A fresh queryset for the one cached query this file uses."""
    return QcscWidget.objects.filter(score__gte=0).order_by("id")


async def _setup(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(
        f"CREATE TABLE {TABLE} ("
        "created_at timestamptz, updated_at timestamptz, "
        "id integer PRIMARY KEY, name varchar(40) NOT NULL, "
        "score integer NOT NULL)"
    )
    for index in range(5):
        await QcscWidget(id=index, name=f"w{index}", score=index).save()
    configure_query_cache(backend=LocMemCache(max_size=100), default_ttl=300)
    get_query_cache().enabled = True
    await get_query_cache().invalidate_all()


# ---------------------------------------------------------------------------
# The contract, as behaviour
# ---------------------------------------------------------------------------


async def check_two_callers_get_the_same_objects() -> None:
    await get_query_cache().invalidate_all()
    first = await _queryset().all()  # miss: fills the entry
    second = await _queryset().all()  # hit
    third = await _queryset().all()  # hit
    check(
        "two callers of a cached query get the SAME list object",
        second is third,
        f"id(second)={id(second)} id(third)={id(third)}: the hit handed back "
        f"two different lists, so the stated contract is wrong",
    )
    check(
        "the filling caller's list is the one that was stored",
        first is second,
        "the list the miss built is not the list the hit hands back",
    )
    check(
        "the ROWS inside are the same objects too",
        all(a is b for a, b in zip(second, third, strict=True)),
        "two hits handed back different row instances",
    )
    check(
        "the hit really carried the rows",
        len(second) == 5 and [row.score for row in second] == [0, 1, 2, 3, 4],
        f"got {[getattr(row, 'score', None) for row in second]!r}",
    )


async def check_a_mutation_is_visible_to_the_other_caller() -> None:
    """The documented behaviour, in each of the three shapes the contract names.

    Asserted so that a change which starts copying has to rewrite the contract
    rather than quietly diverge from it.
    """
    await get_query_cache().invalidate_all()
    first = await _queryset().all()

    first.append("not a widget")
    second = await _queryset().all()
    check(
        "appending to a cached result is seen by the next caller",
        len(second) == 6 and second[-1] == "not a widget",
        f"the next caller saw {len(second)} entries, ending {second[-1]!r}",
    )
    first.pop()

    first[0].name = "mutated-in-place"
    third = await _queryset().all()
    check(
        "assigning to a row of a cached result is seen by the next caller",
        third[0].name == "mutated-in-place",
        f"the next caller read name={third[0].name!r}",
    )

    first.sort(key=lambda row: -row.score)
    fourth = await _queryset().all()
    check(
        "sorting a cached result in place is seen by the next caller",
        [row.score for row in fourth] == [4, 3, 2, 1, 0],
        f"the next caller read {[row.score for row in fourth]!r}",
    )


async def check_a_copy_protects_the_caller() -> None:
    """The remedy the contract names, checked so it actually is one."""
    await get_query_cache().invalidate_all()
    await _queryset().all()
    mine = list(await _queryset().all())
    mine.append("only mine")
    mine.sort(key=lambda row: 0 if isinstance(row, str) else -row.score)
    theirs = await _queryset().all()
    check(
        "a caller that copies the list first does not change what others see",
        len(theirs) == 5 and [row.score for row in theirs] == [0, 1, 2, 3, 4],
        f"the other caller saw {len(theirs)} entries: "
        f"{[getattr(r, 'score', r) for r in theirs]!r}",
    )
    check(
        "the copy is a different list object",
        mine is not theirs,
        "list() handed back the very object it was given",
    )


async def check_a_write_ends_the_sharing(db: Database) -> None:
    """The contract's boundary: a version bump replaces the entry wholesale."""
    await get_query_cache().invalidate_all()
    before = await _queryset().all()
    before[0].name = "stale-marker"
    widget = QcscWidget(id=0, name="rewritten", score=0)
    widget._loaded_from_db = True
    await widget.save()
    after = await _queryset().all()
    check(
        "a write bumps the version, so the next call is a fresh list",
        after is not before,
        "the post-write call handed back the pre-write list",
    )
    check(
        "the fresh rows carry the written value, not the mutation",
        after[0].name == "rewritten",
        f"got name={after[0].name!r}",
    )
    again = await _queryset().all()
    check(
        "and the post-write entry is shared in its turn",
        again is after,
        "the second post-write call built another list, so the cache is not "
        "serving the entry it just stored",
    )


async def check_a_miss_is_never_shared() -> None:
    """Sharing is a property of the HIT, not of the ORM."""
    cache = get_query_cache()
    await cache.invalidate_all()
    cache.enabled = False
    try:
        first = await _queryset().all()
        second = await _queryset().all()
        check(
            "with the cache off, every call builds its own list",
            first is not second,
            "two uncached calls handed back the same list object",
        )
        check(
            "with the cache off, every call builds its own rows",
            all(a is not b for a, b in zip(first, second, strict=True)),
            "two uncached calls handed back the same row instances",
        )
        check(
            "the uncached calls still carry the same values",
            [row.score for row in first] == [row.score for row in second],
            f"{[r.score for r in first]!r} vs {[r.score for r in second]!r}",
        )
    finally:
        cache.enabled = True
        await cache.invalidate_all()


async def check_a_different_query_is_a_different_entry() -> None:
    await get_query_cache().invalidate_all()
    wide = await _queryset().all()
    narrow = await QcscWidget.objects.filter(score__gte=3).order_by("id").all()
    check(
        "a different query gets its own entry",
        wide is not narrow,
        "two different queries were served the same cached list",
    )
    check(
        "and its own rows",
        len(narrow) == 2 and [row.score for row in narrow] == [3, 4],
        f"got {[getattr(r, 'score', None) for r in narrow]!r}",
    )


# ---------------------------------------------------------------------------
# The contract, as documentation
# ---------------------------------------------------------------------------


def check_the_contract_is_written_down() -> None:
    module_doc = query_cache_mod.__doc__ or ""
    get_doc = QueryCacheManager.get.__doc__ or ""
    required_in_module: tuple[tuple[str, str], ...] = (
        ("names the contract", "SHARED, READ-ONLY SNAPSHOT"),
        ("says a mutating caller is the bug", "is the bug"),
        ("names the remedy", "copies it first"),
        ("says why it is not enforced", "were measured"),
        ("carries the rejected hydration number", "86"),
        ("carries the rejected list-copy number", "39 per cent"),
        ("says the rows cannot be pinned", "cannot be pinned"),
    )
    for label, fragment in required_in_module:
        check(
            f"the module docstring {label}",
            fragment in module_doc,
            f"{fragment!r} is not in hyperdjango/query_cache.py's docstring; a "
            f"contract nobody can read is not a contract",
        )
    for label, fragment in (
        ("says what comes back is the stored object", "the STORED object"),
        ("points at the module docstring", "What a hit hands back"),
    ):
        check(
            f"QueryCacheManager.get's docstring {label}",
            fragment in get_doc,
            f"{fragment!r} is not in QueryCacheManager.get's docstring",
        )


def check_the_hit_path_classes_are_pinned() -> None:
    """What CAN be pinned on this path is, and what cannot is named.

    The classes live for the process. The manager INSTANCE is pinned where it
    is INSTALLED — ``configure_query_cache``, ``set_query_cache``, the default
    ``get_query_cache`` builds — and not before: an earlier decision left it
    ordinary so a reconfiguring process would not keep each manager, and it
    was reversed on a measurement of the store underneath, where an ordinary
    shared map read at 5-8 % of control once its keys and entries cost nothing
    (``hyperdjango/query_cache.py`` carries the argument). A manager built and
    never installed stays ordinary, which is what bounds the pin.
    """
    for cls in (
        QueryCacheManager,
        CacheStats,
        DependencyTracker,
        VersionSnapshot,
        LocalTableVersions,
        SharedTableVersions,
    ):
        check(
            f"pinned: the {cls.__name__} class",
            is_immortal(cls),
            "every cached query calls a method on one of these, and a method "
            "lookup takes a real reference to what it finds on the class",
        )
        check(
            f"pinned: {cls.__name__}.__mro__",
            is_immortal(cls.__mro__),
            "an isinstance check that answers False walks this tuple",
        )
    check(
        "the INSTALLED manager is pinned",
        is_immortal(get_query_cache()),
        "every cached query reads the installed manager; while it is ordinary "
        "every hit takes a reference count all request threads share",
    )
    check(
        "a manager built but never installed is NOT pinned",
        not is_immortal(QueryCacheManager(backend=LocMemCache(max_size=4))),
        "the constructor pinned: every throwaway manager would be kept for the "
        "life of the process",
    )


async def run(db: Database) -> None:
    await _setup(db)
    await check_two_callers_get_the_same_objects()
    await check_a_mutation_is_visible_to_the_other_caller()
    await check_a_copy_protects_the_caller()
    await check_a_write_ends_the_sharing(db)
    await check_a_miss_is_never_shared()
    await check_a_different_query_is_a_different_entry()
    check_the_contract_is_written_down()
    check_the_hit_path_classes_are_pinned()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")


def main() -> bool:
    print("=" * 70)
    print("Query cache: a hit is a shared read-only snapshot, and it says so")
    print("=" * 70)

    async def go() -> None:
        db = Database(DB_URL, max_size=4)
        await db.connect()
        set_db(db)
        try:
            await run(db)
        finally:
            await db.disconnect()

    asyncio.run(go())
    return finish()


if __name__ == "__main__":
    run_main(main)
