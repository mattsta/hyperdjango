"""A router answers the old table or the new one while it is being rebuilt.

Run: uv run hyper-test router_bridge_epoch
     uv run hyper-test router_bridge_epoch --build=debug

What was wrong
--------------
The native router registry and the server's route table each carried their own
copy of the same lock-free scheme — a per-thread reader slot, a one-word
barrier a writer raises, a retirement list for memory a reader may still hold.
Two copies of a protocol are two places a subtlety has to be got right, and one
of them was not: the route table's ``beginExclusive`` had grown a writers'
mutex inside the claim, while the registry's was still a bare atomic store of
the barrier. One word cannot tell two writers apart. Two callers could both
raise it, both believe they owned the trie, and the first to finish would lower
it while the second was still inserting into a node's child array under live
resolves. Nothing in that file stopped it; what stopped it was that all four of
its callers happened to take a registry mutex first, which was a fact about
those four functions and was written down nowhere.

Both are now instantiations of one ``ReaderEpoch``, parameterised by the three
things they genuinely disagree about, and the writer exclusion is inside
``beginExclusive`` in both — so there is no caller precondition left to lose.

What this file proves
---------------------
The mutual exclusion itself is asserted where two writers can be driven at one
barrier: ``zig/src/reader_epoch.zig``'s own tests run two and then eight
writers at each instantiation's claim and assert the maximum number inside at
once is one, that the second waits, that a borrow taken before the barrier went
up is respected, that a borrow outliving its window still holds a retirement
back, and that a claim which gives up waiting leaves the barrier down and the
mutex free.

This file covers what only a live interpreter can, and it is the property a
served application depends on: that a resolve running while routes are being
added and the trie recompressed underneath it answers either the table as it
was or the table as it became, and never anything in between. Twenty-four
threads resolve a fixed set of probes on one handle while another thread adds
route after route to that same handle and finalizes it. A stable route must
answer exactly, every time — a resolve that saw a half-inserted child array
would answer None or somebody else's record. A route being added must answer
either "not there yet" or its own record, and once a thread has seen it, it
must never go back to "not there yet".

Every wait here is bounded by a deadline that FAILS the test. A barrier left
raised by a writer that believed it had finished, or an exclusion taken twice
on one thread, does not show up as a wrong answer — it shows up as a process
that never returns, and a test that hangs reports nothing at all.

Reverting the change fails this file only if the revert also reintroduces a
second writer, which the registry mutex above it prevents today; what it fails
directly is ``reader_epoch.zig``'s "writers run one at a time however many
arrive at once", which reports eight.

# hyper-test: unit

Measured peak RSS: 72 MB.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _router_add,
    _router_bridge_stats,
    _router_finalize,
    _router_free,
    _router_new,
    _router_resolve,
)

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main

#: Reader threads. The platform's own worker count, so the barrier really is
#: raised against a full complement of live windows.
READER_THREADS = 24

#: Seconds the readers and the rebuilding writer run together.
STRESS_SECONDS = 2.0

#: How long past the stress every thread is given to come back before the run
#: is called a deadlock. Generous — the point is to FAIL rather than hang, not
#: to time anything.
JOIN_DEADLINE_SECONDS = 30.0

#: Routes the writer adds to the live handle during the stress, one at a time,
#: finalizing after each so the trie is recompressed under the readers too.
GROW_ROUTES = 200

#: Routes present before the stress starts, which must answer identically all
#: the way through it.
STABLE_PATTERNS: tuple[str, ...] = (
    "/health",
    "/books",
    "/books/{id:int}",
    "/books/{id:int}/reviews/{review_id:int}",
    "/authors/{slug}",
)

#: (method, path, expected record, expected params) for the stable routes.
STABLE_PROBES: tuple[tuple[str, str, str, dict[str, str]], ...] = (
    ("GET", "/health", "GET:/health", {}),
    ("GET", "/books", "GET:/books", {}),
    ("GET", "/books/4271", "GET:/books/{id:int}", {"id": "4271"}),
    (
        "GET",
        "/books/4271/reviews/91",
        "GET:/books/{id:int}/reviews/{review_id:int}",
        {"id": "4271", "review_id": "91"},
    ),
    ("GET", "/authors/ada-lovelace", "GET:/authors/{slug}", {"slug": "ada-lovelace"}),
    ("GET", "/nothing/here", "", {}),
)

#: The counters the exclusion keeps, on the stats surface for an operator.
EXCLUSIVE_KEYS: tuple[str, ...] = ("exclusive_writer_waits", "exclusive_timeouts")


def _add(handle: int, method: str, pattern: str, record: str) -> None:
    """Register ``record`` as the route's own record, with no converters.

    This file is about the table rather than about records, so the record IS a
    string: a resolve hands it straight back, and declaring no parameter names
    leaves every captured value as the text the trie captured.
    """
    _router_add(handle, method, pattern, record, record, (), ())


def _answer(result: object) -> tuple[object, dict[str, str] | None]:
    """The (record, params) a resolve answered, whichever shape it used.

    A match that captured nothing IS the record — no tuple and nothing
    allocated. One that captured something is the record and the parameters.
    """
    if result is None:
        return None, None
    if type(result) is tuple:
        return result
    return result, {}


@dataclass(slots=True)
class ReaderResult:
    """What one reader thread saw. A wrong answer is recorded, never raised."""

    resolves: int = 0
    torn: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    highest_seen: int = -1


@dataclass(slots=True)
class WriterResult:
    """What the rebuilding thread did, and anything it could not do."""

    added: int = 0
    failures: list[str] = field(default_factory=list)


def _build_table() -> int:
    handle = _router_new()
    for pattern in STABLE_PATTERNS:
        _add(handle, "GET", pattern, f"GET:{pattern}")
    _router_finalize(handle)
    return handle


def _reader(handle: int, stop: threading.Event, out: ReaderResult) -> None:
    """Resolve the stable probes and the growing family until told to stop."""
    probe_index = 0
    while not stop.is_set():
        for method, path, expected, expected_params in STABLE_PROBES:
            try:
                result = _router_resolve(handle, method, path)
            except ValueError as exc:  # blind-except-adjacent: the text IS the finding
                out.errors.append(f"{method} {path}: {exc}")
                continue
            out.resolves += 1
            record, params = _answer(result)
            if not expected:
                if result is not None:
                    out.torn.append(f"{method} {path} → {record!r}, expected no match")
                continue
            if record != expected or params != expected_params:
                out.torn.append(
                    f"{method} {path} → {record!r} {params!r}, "
                    f"expected {expected!r} {expected_params!r}"
                )

        # One route out of the family the writer is adding. Either it is not
        # there yet, or it is exactly its own record; and having once been
        # there it cannot be gone again, because routes are only added.
        n = probe_index % GROW_ROUTES
        probe_index += 1
        try:
            result = _router_resolve(handle, "GET", f"/grow/{n}")
        except ValueError as exc:  # blind-except-adjacent: the text IS the finding
            out.errors.append(f"GET /grow/{n}: {exc}")
            continue
        out.resolves += 1
        record, params = _answer(result)
        if result is None:
            if n <= out.highest_seen:
                out.torn.append(
                    f"GET /grow/{n} → None after /grow/{out.highest_seen} had "
                    "already resolved: a route left the table while it was "
                    "only ever being added to"
                )
            continue
        if record != f"grow:{n}" or params != {}:
            out.torn.append(
                f"GET /grow/{n} → {record!r} {params!r}, expected 'grow:{n}' {{}}"
            )
            continue
        if n > out.highest_seen:
            out.highest_seen = n


def _rebuilder(handle: int, stop: threading.Event, out: WriterResult) -> None:
    """Add a route and recompress the trie, over and over, under the readers."""
    for n in range(GROW_ROUTES):
        if stop.is_set():
            break
        try:
            _add(handle, "GET", f"/grow/{n}", f"grow:{n}")
            _router_finalize(handle)
        except Exception as exc:  # blind-except: a refused registration IS the finding
            out.failures.append(f"/grow/{n}: {type(exc).__name__}: {exc}")
            break
        out.added += 1


def test_the_stats_surface_carries_the_exclusion_counters() -> None:
    """An operator can see whether registrations are queueing or giving up."""
    stats = _router_bridge_stats()
    for key in EXCLUSIVE_KEYS:
        check(
            f"the router bridge stats carry {key}",
            key in stats,
            f"_router_bridge_stats() has no {key!r}; its keys are "
            f"{sorted(stats)}. The exclusion keeps the number and nothing can "
            "read it, so a registration queueing behind another — or giving up "
            "waiting for the resolve windows — is invisible.",
        )
        if key not in stats:
            continue
        value = stats[key]
        check(
            f"{key} is a count",
            isinstance(value, int) and value >= 0,
            f"{key} is {value!r}, which is not a count.",
        )


def test_resolves_stay_whole_while_the_trie_is_rebuilt() -> None:
    """Every answer is the old table's or the new one's, and nothing wedges."""
    before = _router_bridge_stats()
    handle = _build_table()

    stop = threading.Event()
    reads = [ReaderResult() for _ in range(READER_THREADS)]
    readers = [
        threading.Thread(
            target=_reader,
            args=(handle, stop, reads[i]),
            name=f"resolve-{i}",
            daemon=True,
        )
        for i in range(READER_THREADS)
    ]
    writes = WriterResult()
    writer = threading.Thread(
        target=_rebuilder, args=(handle, stop, writes), name="rebuild", daemon=True
    )

    for t in readers:
        t.start()
    writer.start()
    time.sleep(STRESS_SECONDS)
    stop.set()

    deadline = time.monotonic() + JOIN_DEADLINE_SECONDS
    for t in (writer, *readers):
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    stuck = [t.name for t in (writer, *readers) if t.is_alive()]
    check(
        "no thread was left waiting on the table",
        not stuck,
        f"{len(stuck)} thread(s) did not return within {JOIN_DEADLINE_SECONDS}s "
        f"of being told to stop: {stuck}. A barrier lowered by a writer that "
        "thought it had finished, or an exclusive claim taken twice on one "
        "thread, parks every resolve for the life of the process.",
    )
    if stuck:
        return

    torn: list[str] = []
    errors: list[str] = []
    resolves = 0
    for r in reads:
        torn.extend(r.torn)
        errors.extend(r.errors)
        resolves += r.resolves

    check(
        "the readers actually resolved under the rebuild",
        resolves > 0 and writes.added > 0,
        f"{resolves} resolves against {writes.added} registrations — the load "
        "did not overlap, so nothing here was exercised.",
    )
    check(
        "no registration was refused while resolves were in flight",
        not writes.failures,
        "adding routes to a live table raised:\n" + "\n".join(writes.failures[:10]),
    )
    check(
        "every resolve answered the table before the change or the table after",
        not torn,
        f"{len(torn)} resolve(s) answered something that was never in any "
        "version of the table — a trie read while a child array was being "
        "replaced:\n" + "\n".join(torn[:10]),
    )
    check(
        "no resolve was refused by the registry",
        not errors,
        f"{len(errors)} resolve(s) raised while the handle was live:\n"
        + "\n".join(errors[:10]),
    )

    after = _router_bridge_stats()
    check(
        "no registration gave up waiting for the resolve windows",
        after["exclusive_timeouts"] == before["exclusive_timeouts"],
        f"exclusive_timeouts moved from {before['exclusive_timeouts']} to "
        f"{after['exclusive_timeouts']}: a registration was refused because the "
        "read windows would not drain, which is a wedged resolving thread.",
    )
    check(
        "the writer-wait counter never goes backwards",
        after["exclusive_writer_waits"] >= before["exclusive_writer_waits"],
        f"exclusive_writer_waits went from {before['exclusive_writer_waits']} "
        f"to {after['exclusive_writer_waits']}.",
    )
    check(
        "every reading thread was given a slot",
        after["reader_slots_claimed"] >= READER_THREADS,
        f"reader_slots_claimed is {after['reader_slots_claimed']} after "
        f"{READER_THREADS} threads resolved.",
    )

    _router_free(handle)
    # One more registration drives reclamation, which is the only thing that
    # does: the read path never reclaims.
    drain = _router_new()
    _add(drain, "GET", "/drain", "drain")
    _router_free(drain)
    settled = _router_bridge_stats()
    check(
        "nothing is left retired once the resolves have stopped",
        settled["pending_retired"] == 0,
        f"pending_retired is {settled['pending_retired']} after the load "
        "stopped and a registration drove reclamation: a slot is stuck holding "
        "a quiesce generation that never advances.",
    )
    check(
        "no router was stranded",
        settled["stranded_routers"] == before["stranded_routers"],
        f"stranded_routers moved from {before['stranded_routers']} to "
        f"{settled['stranded_routers']}.",
    )


def test_a_finalized_table_answers_every_route_it_was_given() -> None:
    """The rebuild is not silently dropping what it inserted."""
    handle = _router_new()
    for n in range(64):
        _add(handle, "GET", f"/late/{n}", f"late:{n}")
        _router_finalize(handle)
    missing: list[str] = []
    for n in range(64):
        result = _router_resolve(handle, "GET", f"/late/{n}")
        record, _ = _answer(result)
        if record != f"late:{n}":
            missing.append(f"/late/{n} → {record!r}")
    _router_free(handle)
    check(
        "every route survives the recompressions that followed it",
        not missing,
        f"{len(missing)} route(s) are not in a table they were added to:\n"
        + "\n".join(missing[:10]),
    )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    test_the_stats_surface_carries_the_exclusion_counters()
    test_resolves_stay_whole_while_the_trie_is_rebuilt()
    test_a_finalized_table_answers_every_route_it_was_given()
    return finish()


if __name__ == "__main__":
    run_main(main)
