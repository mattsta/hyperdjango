"""A process's view of a named generation: at once for its own writes,
within a bounded recheck for everyone else's, per database — and per key.

What was wrong
--------------
``GenerationWatch`` keyed its published value and each thread's last read by
the generation's NAME only, while the caches it keys (``BuildOnceCache.on``)
are per database: a process reading two databases labelled one database's
shelf entries with the other's number, and an entry could keep a number it
was never built at. It took an untyped ``db`` and had no test. The client-app
attribution table hand-rolled its own copy of the same machinery, and both it
and the routing policies used ONE generation for every organization, so any
organization's write made every process re-read every organization's table.

The fix
-------
``GenerationWatch`` keeps its published values and thread fronts by the
database's cache-source tag, takes ``db: Database`` and a monotonic ``clock``
seam. ``KeyedGenerationWatch`` is one generation per key (``<name>:<key>``
rows ordered by a ``<name>-changes`` counter recorded as ``seq``, the
authorization layer's per-organization shape): a recheck reads only the keys
raised since the last counter value seen. Client-app attribution and the
routing policies use it per organization.

What this proves, against two databases:

  * a watch's own committed write is seen at once; one that rolls back
    announces nothing (neither the row nor this process's value);
  * another process's write (the row raised with no adopt here) is unseen
    until ``recheck_seconds`` pass on the watch's clock, then seen;
  * two databases stay independent: a write in one moves nothing in the
    other, for a plain and a keyed watch;
  * a second watch of one name is refused; a keyed name holding ``:`` and a
    negative key are refused;
  * keyed: a write for one key does not move another; another process's
    write to a key is seen after the recheck, and the recheck returns only
    the keys raised since (a key this process never read is read outright);
  * a reader that keeps its own view (``changed_since``): named keys read
    outright, then exactly the keys raised past the counter it holds and
    when the earliest of them was raised; a
    raise with ``adopt=False`` writes the key and pins nothing into the
    process table;
  * no thread answers older than a sibling has read: a plain watch's
    recheck is adopted process-wide (a sibling still inside its window
    answers the newer value), and a keyed watch's reads raise one native
    high-water mark per database (``observed_in``) that thread-owned boards
    compare their own ``seen`` against — forward only.

Run:  uv run hyper-test generations_watch

Measured peak RSS: below the runner's sampling — two small pools and a few
rows.
"""

# hyper-test: db_isolated
# hyper-test-databases: other

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.generations import (
    _RAISE_KEYED_SQL,
    AuthGeneration,
    GenerationWatch,
    KeyedGenerationWatch,
    database_tag,
    raise_named_generation,
    read_named_generation,
)
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.threadstart import ContextIsolatingExecutor

DB_URL = isolated_database_url()
OTHER_URL = isolated_database_url(alias="other")

RECHECK = 5.0


@dataclass(slots=True)
class StepClock:
    """A monotonic clock the test moves by hand."""

    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


CLOCK = StepClock()
PLAIN = GenerationWatch("test-gw-plain", recheck_seconds=RECHECK, clock=CLOCK)
KEYED = KeyedGenerationWatch("test-gw-keyed", recheck_seconds=RECHECK, clock=CLOCK)
OWNED = KeyedGenerationWatch("test-gw-owned", recheck_seconds=RECHECK, clock=CLOCK)


class Rollback(Exception):
    """Raised inside a transaction to roll it back."""


async def _refused(make: type[Exception], call) -> bool:
    try:
        call()
    except make:
        return True
    return False


async def plain(main: Database, other: Database) -> None:
    print("\n── a plain watch ──")
    start = await PLAIN.current(main)
    check("an unraised generation reads 0", start == 0, str(start))
    async with main.transaction():
        raised = await PLAIN.raise_in(main)
    check(
        "a committed write of this process is seen at once",
        await PLAIN.current(main) == raised == 1 and PLAIN.published(main) == 1,
    )
    try:
        async with main.transaction():
            await PLAIN.raise_in(main)
            raise Rollback
    except Rollback:
        pass
    check(
        "a write that rolls back announces nothing",
        await read_named_generation(main, PLAIN.name) == 1
        and PLAIN.published(main) == 1
        and await PLAIN.current(main) == 1,
    )
    # Another process: the row is raised and nothing is adopted here.
    await raise_named_generation(main, PLAIN.name)
    check(
        "another process's write is unseen within the recheck",
        await PLAIN.current(main) == 1,
    )
    CLOCK.now += RECHECK
    check(
        "and seen once the recheck passes",
        await PLAIN.current(main) == 2,
    )
    check(
        "the other database is untouched by all of it",
        await PLAIN.current(other) == 0 and PLAIN.published(other) == 0,
    )
    async with other.transaction():
        await PLAIN.raise_in(other)
    check(
        "a write in the other database moves only that database",
        await PLAIN.current(other) == 1 and await PLAIN.current(main) == 2,
    )
    check("fresh reads the committed value now", await PLAIN.fresh(main) == 2)


async def keyed(main: Database, other: Database) -> None:
    print("\n── a keyed watch ──")
    check("an unraised key reads 0", await KEYED.current(main, 1) == 0)
    async with main.transaction():
        raised = await KEYED.raise_in(main, 1)
    check(
        "a committed write for a key is seen at once, and no other key moves",
        raised == 1
        and await KEYED.current(main, 1) == 1
        and await KEYED.current(main, 2) == 0,
    )
    try:
        async with main.transaction():
            await KEYED.raise_in(main, 2)
            raise Rollback
    except Rollback:
        pass
    check(
        "a keyed write that rolls back announces nothing",
        KEYED.published(main, 2) == 0 and await KEYED.fresh(main, 2) == 0,
    )
    # Another process raises key 2 and key 7 (never asked for here).
    await main.query_val(_RAISE_KEYED_SQL, "test-gw-keyed-changes", "test-gw-keyed:2")
    await main.query_val(_RAISE_KEYED_SQL, "test-gw-keyed-changes", "test-gw-keyed:7")
    check(
        "another process's keyed write is unseen within the recheck",
        await KEYED.current(main, 2) == 0,
    )
    CLOCK.now += RECHECK
    check(
        "the recheck reads the keys raised since, and only they move",
        await KEYED.current(main, 2) == 1 and await KEYED.current(main, 1) == 1,
    )
    check(
        "the recheck adopted the raised key it was never asked about",
        KEYED.published(main, 7) == 1,
    )
    await main.query_val(_RAISE_KEYED_SQL, "test-gw-keyed-changes", "test-gw-keyed:9")
    check(
        "a key this process never read is read outright, at once",
        KEYED.published(main, 9) is None and await KEYED.current(main, 9) == 1,
    )
    check(
        "the other database's keys are untouched",
        await KEYED.current(other, 1) == 0 and await KEYED.current(other, 2) == 0,
    )
    async with other.transaction():
        await KEYED.raise_in(other, 1)
    check(
        "a keyed write in the other database moves only that database",
        await KEYED.current(other, 1) == 1 and await KEYED.current(main, 1) == 1,
    )


async def reader_owned(main: Database) -> None:
    print("\n── a reader that keeps its own view (changed_since) ──")
    first = await OWNED.changed_since(main, -1, (3, 4))
    check(
        "a first read names its keys outright (0: never raised) and the "
        "counter to read from",
        first.values == {3: 0, 4: 0} and first.seen == 0,
        str(first),
    )
    async with main.transaction():
        raised = await OWNED.raise_in(main, 3, adopt=False)
    check(
        "a raise with adopt=False writes the key and adopts nothing into the "
        "process table",
        raised == 1 and OWNED.published(main, 3) is None,
    )
    await main.query_val(_RAISE_KEYED_SQL, "test-gw-owned-changes", "test-gw-owned:8")
    since = await OWNED.changed_since(main, first.seen)
    written = await main.query_val(
        "SELECT min(updated_at) FROM hyper_auth_generations WHERE name = ANY($1)",
        ["test-gw-owned:3", "test-gw-owned:8"],
    )
    check(
        "a read since the counter answers exactly the keys raised past it, "
        "the counter now, and when the earliest of them was raised (its "
        "row's write — what a reader's lag is measured from)",
        since.values == {3: 1, 8: 1}
        and since.seen == 2
        and since.oldest is not None
        and since.oldest == written,
        str(since),
    )
    quiet = await OWNED.changed_since(main, since.seen)
    check(
        "nothing raised since: nothing answered, the counter unmoved, no oldest raise",
        quiet.values == {} and quiet.seen == since.seen and quiet.oldest is None,
        str(quiet),
    )


def _on_sibling(
    sibling: ContextIsolatingExecutor, call: Callable[[], Awaitable[int]]
) -> int:
    """``call()`` run to completion on the sibling thread — its own loop, its
    own native thread slots (its own fronts and boards)."""
    return sibling.submit(asyncio.run, call()).result()


async def never_backwards(main: Database) -> None:
    """Two threads of one process: once one has read a value, the other —
    still inside its own recheck window — never answers an older one. Before,
    each thread's window ran on its own clock and a sibling kept answering
    what it held: a client's second request, on another thread, read a book
    whose ``seq`` had gone backwards."""
    print("\n── no thread answers older than a sibling has read ──")
    with ContextIsolatingExecutor(max_workers=1) as sibling:
        # The main thread's front was set at the last recheck; the sibling
        # reads half a window later, so its window outlives the main one's.
        CLOCK.now += RECHECK
        before = await PLAIN.current(main)
        CLOCK.now += RECHECK / 2
        held_there = _on_sibling(sibling, lambda: PLAIN.current(main))
        await raise_named_generation(main, PLAIN.name)
        CLOCK.now += RECHECK / 2
        read_here = await PLAIN.current(main)
        answered_there = _on_sibling(sibling, lambda: PLAIN.current(main))
        check(
            "plain: the sibling, inside its window, answers what this thread read",
            held_there == before
            and read_here == before + 1
            and answered_there == read_here,
            f"before={before} sibling={held_there} here={read_here} "
            f"sibling_after={answered_there}",
        )

        tag = database_tag(main)
        start = await OWNED.changed_since(main, -1)
        check(
            "keyed: a read of the counter is the process's observed mark",
            OWNED.observed_in(tag) == start.seen,
            f"{OWNED.observed_in(tag)} vs {start.seen}",
        )
        await main.query_val(
            _RAISE_KEYED_SQL, "test-gw-owned-changes", "test-gw-owned:3"
        )
        moved = _on_sibling(sibling, lambda: _seen_since(main, start.seen))
        check(
            "keyed: the sibling's read raises the mark this thread compares "
            "its own board against",
            moved == start.seen + 1 and OWNED.observed_in(tag) == moved,
            f"moved={moved} observed={OWNED.observed_in(tag)}",
        )
        await OWNED.changed_since(main, -1)
        check(
            "keyed: the mark is forward only (an older read does not lower it)",
            OWNED.observed_in(tag) == moved,
        )


async def _seen_since(main: Database, since: int) -> int:
    return (await OWNED.changed_since(main, since)).seen


async def held(main: Database) -> None:
    print("\n── a held value ──")
    PLAIN.hold(main, 40, CLOCK.now + RECHECK)
    KEYED.hold(main, 41, 7, CLOCK.now + RECHECK)
    check(
        "a held value answers until its instant, with no read",
        await PLAIN.current(main) == 40 and await KEYED.current(main, 41) == 7,
    )


async def refusals() -> None:
    print("\n── refusals ──")
    check(
        "a second watch of one name is refused",
        await _refused(
            ValueError, lambda: GenerationWatch("test-gw-plain", recheck_seconds=1.0)
        ),
    )
    check(
        "a second keyed watch of one name is refused",
        await _refused(
            ValueError,
            lambda: KeyedGenerationWatch("test-gw-keyed", recheck_seconds=1.0),
        ),
    )
    check(
        "a keyed name holding ':' is refused",
        await _refused(
            ValueError, lambda: KeyedGenerationWatch("a:b", recheck_seconds=1.0)
        ),
    )
    check(
        "a recheck of zero is refused",
        await _refused(
            ValueError, lambda: GenerationWatch("test-gw-zero", recheck_seconds=0.0)
        ),
    )
    check(
        "a negative key is refused",
        await _refused(ValueError, lambda: KEYED.row_name(-1)),
    )


async def run() -> None:
    main = Database(DB_URL, max_size=2)
    other = Database(OTHER_URL, max_size=2)
    await main.connect()
    await other.connect()
    try:
        for db in (main, other):
            await create_table_for_model(AuthGeneration, db=db, drop=True)
        await plain(main, other)
        await keyed(main, other)
        await reader_owned(main)
        await never_backwards(main)
        await held(main)
        await refusals()
    finally:
        await main.disconnect()
        await other.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
