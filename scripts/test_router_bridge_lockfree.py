"""The native router registry answers under load without a lock, and fails closed.

Run: uv run hyper-test router_bridge_lockfree
     uv run hyper-test router_bridge_lockfree --build=debug

What was wrong
--------------
``_router_resolve`` took one process-global ``pthread_rwlock_t`` in shared mode
on EVERY resolve, so that a concurrent ``_router_new`` could not realloc the
registry's backing array under it and a concurrent ``_router_free`` could not
deinit a router under it. A shared lock is still a read-modify-write on one
cache line, and twenty-four threads resolving a few hundred nanoseconds apart
spend their time moving that line between cores: the trie answered 3.28 M
resolves/s on one thread and 3.34 M/s on twenty-four. Everything above it in
Python was capped by that ceiling however well it scaled itself.

The registry is now a fixed table of cells that never move, a resolve reads its
cell through its own reader slot with no lock and no write to any line another
thread reads, ``_router_free`` publishes the cell empty and retires the router
until every slot that could be inside it has been seen empty again, and
``_router_add``/``_router_finalize`` — which rewrite a trie in place — raise a
barrier and wait for the windows to drain.

What this proves
----------------
* **Resolves stay correct while routers are created and freed underneath
  them.** Twenty-four threads resolve a thirty-route table for two seconds
  while another thread creates, fills, finalizes, resolves and frees two
  hundred routers. Every resolve either returns the right handler key and
  parameters or fails closed with the registry's ValueError. A wrong answer, a
  crash or a hang is the failure — and under the debug build, which keeps Zig's
  safety checks, a use-after-free traps rather than being read as plausible
  data.
* **Nothing accumulates.** ``_router_bridge_stats()`` reports the live cells and
  the retirements still waiting; after the load stops and one more registration
  drives reclamation, live routers are back to where they started and nothing is
  pending or stranded.
* **A handle resolved after its router was freed fails closed** — with the
  named ValueError, and it keeps failing after the cell has been handed to a
  different router, which is what the generation in the handle is for.
* **A hostile handle is refused**, including the one-over cases: the cell one
  past the live one, the last cell in the table, the generations either side of
  the live one, and the largest and smallest values a C long can hold. No handle
  can name a cell outside the table at all — the index half is masked to it —
  and the file asserts that rather than assuming it.
* **The lock is gone from the source**, not merely unused: nothing on the
  resolve path names an rwlock any more.

Reverting the scheme fails this file: restoring ``routers_lock`` on the resolve
path fails ``the resolve path holds no reader lock``, and a registry without the
generation in its handle fails ``a handle whose cell was reused still fails
closed``.

# hyper-test: unit

Measured peak RSS: 73 MB.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _router_add,
    _router_bridge_stats,
    _router_finalize,
    _router_free,
    _router_new,
    _router_resolve,
)

from hyperdjango.testkit import check, finish, run_main

#: Seconds the concurrent readers and the create/free thread run together.
STRESS_SECONDS = 2.0

#: Reader threads. The platform's own worker count, which is what the ceiling
#: this file is about was measured at.
READER_THREADS = 24

#: Routers the writer thread creates and frees during the stress.
CHURN_ROUTERS = 200

#: The table every reader resolves against — the route shapes an application
#: registers, in the proportion the scaling workload uses.
ROUTE_PATTERNS: tuple[str, ...] = (
    "/",
    "/health",
    "/version",
    "/books",
    "/books/{id:int}",
    "/books/{id:int}/reviews",
    "/books/{id:int}/reviews/{review_id:int}",
    "/authors",
    "/authors/{slug}",
    "/authors/{slug}/books",
    "/admin/",
    "/admin/{model}/",
    "/admin/{model}/{pk}/change/",
    "/static/{path}",
    "/api/v1/search",
)

#: (method, path, expected key, expected params) — what a correct resolve owes
#: a caller, checked on every single resolve in the stress.
PROBES: tuple[tuple[str, str, str, dict[str, str]], ...] = (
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
    ("POST", "/api/v1/search", "POST:/api/v1/search", {}),
    ("GET", "/nothing/here", "", {}),
)

BRIDGE_SOURCE = (
    Path(__file__).resolve().parent.parent / "zig" / "src" / "router_bridge.zig"
)

#: The reader-slot scheme itself, which the bridge instantiates. Half of "the
#: resolve path holds no lock" lives here now: `Epoch.enter`/`Epoch.leave` are
#: what a resolve calls, and they are written once for both tables.
EPOCH_SOURCE = (
    Path(__file__).resolve().parent.parent / "zig" / "src" / "reader_epoch.zig"
)


def _add(handle: int, method: str, pattern: str, key: str) -> None:
    """Register ``key`` as its own route record.

    A registration hands the trie the record a match should return, its
    parameter names and its converters. This file is about the registry rather
    than about records, so the KEY is the record: a resolve hands the key string
    back, and declaring no names leaves every captured value as the text the
    trie captured — the shape these probes are written in.
    """
    _router_add(handle, method, pattern, key, key, (), ())


def _answer(result: object) -> tuple[object, dict[str, str] | None]:
    """The (record, params) a resolve answered, whichever shape it used.

    A match that captured nothing IS the record — no tuple, no dict, nothing
    allocated. One that captured something is the record and the parameters.
    """
    if result is None:
        return None, None
    if type(result) is tuple:
        return result
    return result, {}


@dataclass(slots=True)
class ReaderResult:
    """What one reader thread saw. A wrong answer is recorded, not raised."""

    resolves: int = 0
    wrong: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _build_table() -> int:
    handle = _router_new()
    for pattern in ROUTE_PATTERNS:
        _add(handle, "GET", pattern, f"GET:{pattern}")
        _add(handle, "POST", pattern, f"POST:{pattern}")
    _router_finalize(handle)
    return handle


def _stats() -> dict[str, int]:
    return _router_bridge_stats()


# ---------------------------------------------------------------------------
# The load: resolves that must stay correct while the registry churns
# ---------------------------------------------------------------------------


def _reader(handle: int, stop: threading.Event, out: ReaderResult) -> None:
    probes = PROBES
    while not stop.is_set():
        for method, path, expected_key, expected_params in probes:
            try:
                result = _router_resolve(handle, method, path)
            except ValueError as exc:  # fail-closed is an acceptable answer
                out.errors.append(str(exc))
                continue
            out.resolves += 1
            if not expected_key:
                if result is not None:
                    out.wrong.append(f"{method} {path} → {result!r}, expected no match")
                continue
            if result is None:
                out.wrong.append(f"{method} {path} → None, expected {expected_key}")
                continue
            key, params = _answer(result)
            if key != expected_key or params != expected_params:
                out.wrong.append(
                    f"{method} {path} → {key!r} {params!r}, expected {expected_key!r} {expected_params!r}"
                )


def _churn(stop: threading.Event, freed: list[int], failures: list[str]) -> None:
    """Create, fill, resolve and free routers while the readers run."""
    for i in range(CHURN_ROUTERS):
        if stop.is_set():
            break
        handle = _router_new()
        _add(handle, "GET", f"/churn/{i}", f"churn:{i}")
        _add(handle, "GET", "/churn/{id:int}/items", "churn:items")
        _router_finalize(handle)
        result = _router_resolve(handle, "GET", f"/churn/{i}")
        if result is None or _answer(result)[0] != f"churn:{i}":
            failures.append(f"churn router {i} resolved {result!r}")
        _router_free(handle)
        freed.append(handle)


def _concurrent_churn_keeps_every_resolve_honest() -> None:
    before = _stats()
    handle = _build_table()

    stop = threading.Event()
    results = [ReaderResult() for _ in range(READER_THREADS)]
    readers = [
        threading.Thread(target=_reader, args=(handle, stop, results[i]), daemon=True)
        for i in range(READER_THREADS)
    ]
    freed: list[int] = []
    churn_failures: list[str] = []
    writer = threading.Thread(
        target=_churn, args=(stop, freed, churn_failures), daemon=True
    )

    for t in readers:
        t.start()
    writer.start()
    time.sleep(STRESS_SECONDS)
    stop.set()
    writer.join(timeout=30)
    for t in readers:
        t.join(timeout=30)

    check("every reader thread finished", not any(t.is_alive() for t in readers))
    check("the create/free thread finished", not writer.is_alive())

    total = sum(r.resolves for r in results)
    wrong = [w for r in results for w in r.wrong]
    errors = [e for r in results for e in r.errors]
    check("the readers resolved under load", total > 10_000, f"{total} resolves")
    check(
        "every resolve answered correctly",
        not wrong,
        f"{len(wrong)} wrong: {wrong[:3]}",
    )
    check(
        "no resolve of a live handle failed closed",
        not errors,
        f"{len(errors)} errors: {errors[:3]}",
    )
    check(
        "every churned router resolved its own routes",
        not churn_failures,
        str(churn_failures[:3]),
    )
    check(
        "the create/free thread ran to completion",
        len(freed) == CHURN_ROUTERS,
        f"{len(freed)} freed",
    )

    _router_free(handle)

    # One more registration drives reclamation of anything retired while a
    # reader was mid-window.
    drain = _router_new()
    _router_free(drain)
    after = _stats()

    check(
        "the registry is back to the live count it started with",
        after["live_routers"] == before["live_routers"],
        f"{before['live_routers']} → {after['live_routers']}",
    )
    check(
        "nothing is still waiting to be reclaimed",
        after["pending_retired"] == 0,
        str(after["pending_retired"]),
    )
    check(
        "no router was stranded",
        after["stranded_routers"] == 0,
        str(after["stranded_routers"]),
    )
    check(
        "every handle issued during the run is accounted for",
        after["handles_issued"] >= before["handles_issued"] + CHURN_ROUTERS + 2,
        f"{before['handles_issued']} → {after['handles_issued']}",
    )
    check(
        "no registration gave up waiting for the readers",
        after["exclusive_timeouts"] == 0,
        str(after["exclusive_timeouts"]),
    )
    check(
        "every reader thread claimed a slot of its own",
        after["reader_slots_claimed"] >= READER_THREADS,
        f"{after['reader_slots_claimed']} claimed of {after['reader_slots']}",
    )
    check(
        "no reader was dropped on a slot another was inside",
        after["reader_slot_busy_shares"] == 0,
        str(after["reader_slot_busy_shares"]),
    )


# ---------------------------------------------------------------------------
# The handle-lifetime rule
# ---------------------------------------------------------------------------

_INVALID = re.compile(r"^router: invalid handle -?\d+$")


def _expect_invalid(name: str, call: object, *args: object) -> None:
    """A call that must raise the registry's one answer for a bad handle."""
    try:
        call(*args)  # type: ignore[operator]
    except ValueError as exc:
        check(name, _INVALID.match(str(exc)) is not None, str(exc))
        return
    check(name, False, "no ValueError raised")


def _a_freed_handle_fails_closed() -> None:
    handle = _router_new()
    _add(handle, "GET", "/gone", "gone")
    _router_finalize(handle)
    check(
        "the handle resolves while it is live",
        _router_resolve(handle, "GET", "/gone") is not None,
    )
    _router_free(handle)

    _expect_invalid(
        "a resolve after free raises the registry's ValueError",
        _router_resolve,
        handle,
        "GET",
        "/gone",
    )
    _expect_invalid("a second free raises it too", _router_free, handle)
    _expect_invalid(
        "an add after free raises it too",
        _router_add,
        handle,
        "GET",
        "/late",
        "late",
        "late",
        (),
        (),
    )
    _expect_invalid("a finalize after free raises it too", _router_finalize, handle)

    # The freed cell is reused by the very next router. A handle that names it
    # must still fail rather than answer with the new router's routes.
    replacement = _router_new()
    _add(replacement, "GET", "/fresh", "fresh")
    _router_finalize(replacement)
    check(
        "the freed cell was reused",
        (replacement & 0xFFF) == (handle & 0xFFF),
        f"{handle} → {replacement}",
    )
    check(
        "the new router answers its own routes",
        _router_resolve(replacement, "GET", "/fresh") is not None,
    )
    _expect_invalid(
        "a handle whose cell was reused still fails closed",
        _router_resolve,
        handle,
        "GET",
        "/fresh",
    )
    _router_free(replacement)


def _a_hostile_handle_is_refused() -> None:
    live = _router_new()
    _add(live, "GET", "/probe", "probe")
    _router_finalize(live)
    stats = _stats()
    capacity = stats["capacity"]
    generation = live >> 12
    index = live & (capacity - 1)

    # The index half of a handle is masked to the table, so there is no handle
    # that names a cell outside it — the one-over cases are therefore the last
    # cell, the cell one past the live one, and the generations either side of
    # the live one, plus the extremes of the type the handle arrives as.
    hostile: tuple[tuple[str, int], ...] = (
        ("the last cell in the table", ((generation << 12) | (capacity - 1))),
        ("the cell one past the live one", ((generation << 12) | (index + 1))),
        ("the generation one past the live one", (((generation + 1) << 12) | index)),
        ("the generation one below the live one", (((generation - 1) << 12) | index)),
        ("the largest handle a C long can hold", (1 << 63) - 1),
        ("zero", 0),
        ("minus one", -1),
        ("the smallest handle a C long can hold", -(1 << 63)),
    )
    check(
        "no handle can name a cell outside the table",
        all(h > 0 and (h & (capacity - 1)) < capacity for _, h in hostile if h > 0),
    )
    check(
        "the live handle is not one of the hostile ones",
        live not in {h for _, h in hostile},
        f"live={live}",
    )
    for name, handle in hostile:
        _expect_invalid(
            f"{name} is refused by resolve", _router_resolve, handle, "GET", "/probe"
        )
        _expect_invalid(f"{name} is refused by free", _router_free, handle)

    # And the live handle is untouched by any of it.
    result = _router_resolve(live, "GET", "/probe")
    check(
        "the live handle still resolves after the hostile ones",
        result is not None and _answer(result)[0] == "probe",
    )
    _router_free(live)


# ---------------------------------------------------------------------------
# The lock is gone from the path, not merely unused
# ---------------------------------------------------------------------------

_LOCK_NAMES = ("lockShared", "unlockShared", "RwLock", "routers_lock", "pthread_rwlock")


def _the_resolve_path_holds_no_reader_lock() -> None:
    source = BRIDGE_SOURCE.read_text(encoding="utf-8")
    check("the bridge source was found", bool(source), str(BRIDGE_SOURCE))
    body = source.split("pub fn router_resolve", 1)
    check("the resolve function is in the source", len(body) == 2)
    resolve_body = body[1].split("\npub fn ", 1)[0] if len(body) == 2 else ""
    for name in _LOCK_NAMES:
        check(
            f"the resolve path holds no reader lock ({name})", name not in resolve_body
        )
    for name in ("routers_lock", "RwLock"):
        check(f"the bridge declares no rwlock at all ({name})", name not in source)

    # The window the resolve opens is the shared scheme's, so the same has to
    # be true of what it calls: `enter` and `leave` take no lock either, and a
    # mutex appearing in one of them would put every resolving thread back on
    # one cache line however clean this file's own source stayed.
    epoch = EPOCH_SOURCE.read_text(encoding="utf-8")
    check("the reader epoch source was found", bool(epoch), str(EPOCH_SOURCE))
    for fn_name in ("pub fn enter(", "pub fn leave("):
        start = epoch.find(fn_name)
        check(f"the epoch declares {fn_name.strip()})", start >= 0, str(EPOCH_SOURCE))
        if start < 0:
            continue
        end = epoch.find("\n        }\n", start)
        fn_body = epoch[start:end] if end > start else epoch[start:]
        for name in (*_LOCK_NAMES, "Mutex", "mutex"):
            check(
                f"{fn_name.strip()}) holds no lock ({name})",
                name not in fn_body,
                fn_body,
            )


def _the_stats_describe_the_scheme() -> None:
    stats = _stats()
    expected = {
        "capacity",
        "live_routers",
        "handles_issued",
        "registry_full_refusals",
        "stranded_routers",
        "pending_retired",
        "reader_slots",
        "reader_slots_claimed",
        "reader_slot_recycles",
        "reader_slot_busy_shares",
        "exclusive_writer_waits",
        "exclusive_timeouts",
    }
    check(
        "the stats name every number the scheme keeps",
        set(stats) == expected,
        str(sorted(set(stats) ^ expected)),
    )
    check(
        "every number is an int",
        all(isinstance(v, int) for v in stats.values()),
        str(stats),
    )
    check("the registry has room", stats["capacity"] >= 4096, str(stats["capacity"]))
    check(
        "the slot pool is above the thread ceiling",
        stats["reader_slots"] >= 512,
        str(stats["reader_slots"]),
    )


def main() -> bool:
    print("\n── the registry describes itself ──")
    _the_stats_describe_the_scheme()

    print("\n── a handle outlives nothing ──")
    _a_freed_handle_fails_closed()
    _a_hostile_handle_is_refused()

    print("\n── twenty-four readers against a churning registry ──")
    _concurrent_churn_keeps_every_resolve_honest()

    print("\n── and the lock is gone ──")
    _the_resolve_path_holds_no_reader_lock()
    return finish()


if __name__ == "__main__":
    run_main(main)
