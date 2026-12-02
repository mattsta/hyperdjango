"""Route registrations take the table one at a time, and say so.

# hyper-test: unit

Run: uv run hyper-test route_epoch_writer_exclusion
     uv run hyper-test route_epoch_writer_exclusion --build=debug

What was wrong
--------------
``route_epoch.beginExclusive`` raised a one-word barrier and waited for the
dispatch windows to drain, and that is all it did. One word cannot tell two
writers apart: two callers could both raise it, both believe they owned the
trie, the entry maps and the dispatch map, and the first to finish would lower
the barrier while the second was still rebuilding a dispatch map under live
traffic. It has never happened, because every call site in ``server.zig`` takes
``route_registry_mutex`` before reaching ``claimRouteTable`` — but that is a
fact about one caller, not a property of the thing being called, and it was
written down nowhere. The next caller, from anywhere else, would have taken the
guarantee away with nothing in the module to stop it.

The exclusion now lives inside ``beginExclusive``, on a writers' mutex released
by ``endExclusive`` and released by ``beginExclusive`` itself when it gives up
waiting. The lock order is registry then writers, and it is the only order
there is.

What this file proves
---------------------
The mutual exclusion itself is asserted where it can be driven — in
``zig/src/route_epoch.zig``'s own tests, which run two and then eight writers
at the same barrier and assert the maximum number inside at once is one, that
the second one waits, and that a writer which gives up waiting leaves the
barrier down and the mutex free. Reverting the mutex makes "writers run one at
a time however many arrive at once" report eight.

This file covers what only a live interpreter can: that the counters the
exclusion keeps are on the registry stats surface for an operator to read, that
they start clean, and that registering routes from many threads at once through
``_server_add_route`` — the entry point ``claimRouteTable`` is reached from —
leaves every one of them in the table with no registration refused. A wedged
registration is the one thing here that becomes a user-visible failure, so
``exclusive_timeouts`` staying zero across a concurrent burst is the assertion
that matters most.

Peak RSS from the run JSON: below the sampler's resolution (0.0 MB, no
sample taken in a 0.3 s run). No server, 12 threads
registering 480 native routes between them.
"""

from __future__ import annotations

import threading

from hyperdjango import _hyperdjango_native as native
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main

#: Threads registering at the same time. Above the machine's core count so the
#: registrations really do overlap rather than run in turn.
REGISTRARS = 12

#: Routes each thread registers.
ROUTES_EACH = 40

#: The two numbers the exclusion keeps, and what they mean.
EXCLUSIVE_KEYS: tuple[str, ...] = ("exclusive_writer_waits", "exclusive_timeouts")


def test_the_stats_surface_carries_the_exclusion_counters() -> None:
    """An operator can see whether registrations are queueing or failing."""
    stats = native._server_route_registry_stats()
    for key in EXCLUSIVE_KEYS:
        check(
            f"the route registry stats carry {key}",
            key in stats,
            f"_server_route_registry_stats() has no {key!r}; its keys are "
            f"{sorted(stats)}. The exclusion keeps the number and nothing can "
            "read it, so a registration queueing behind another — or giving up "
            "— is invisible.",
        )
        if key not in stats:
            continue
        value = stats[key]
        check(
            f"{key} is a count",
            isinstance(value, int) and value >= 0,
            f"{key} is {value!r}, which is not a count.",
        )


def test_concurrent_registration_installs_every_route() -> None:
    """Registering from many threads at once loses nothing and refuses nothing."""
    before = native._server_route_registry_stats()
    errors: list[str] = []
    errors_lock = threading.Lock()
    start = threading.Barrier(REGISTRARS)

    def handler(request: object) -> object:
        return request

    def register(worker: int) -> None:
        start.wait()
        for n in range(ROUTES_EACH):
            path = f"/excl/{worker}/{n}"
            try:
                native._server_add_route("GET", path, handler)
            except Exception as exc:  # blind-except: the refusal text IS the assertion
                with errors_lock:
                    errors.append(f"{path}: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=register, args=(w,), daemon=True)
        for w in range(REGISTRARS)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check(
        "no concurrent registration was refused",
        not errors,
        "native route registrations raised while other registrations were in "
        "flight:\n" + "\n".join(errors[:10]),
    )

    after = native._server_route_registry_stats()
    wanted = REGISTRARS * ROUTES_EACH
    added = after["routes"] - before["routes"]
    check(
        "every route registered concurrently is in the table",
        added == wanted,
        f"{added} routes were added where {wanted} were registered. A "
        "registration that ran while another held the table can lose its trie "
        "insert or its entry-map store, and the route is then simply absent.",
    )
    check(
        "no registration gave up waiting for the dispatch windows",
        after["exclusive_timeouts"] == before["exclusive_timeouts"],
        f"exclusive_timeouts moved from {before['exclusive_timeouts']} to "
        f"{after['exclusive_timeouts']}: a registration was refused because the "
        "read windows would not drain, which is a wedged dispatching thread.",
    )
    check(
        "the writer-wait counter never goes backwards",
        after["exclusive_writer_waits"] >= before["exclusive_writer_waits"],
        f"exclusive_writer_waits went from {before['exclusive_writer_waits']} to "
        f"{after['exclusive_writer_waits']}.",
    )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    test_the_stats_surface_carries_the_exclusion_counters()
    test_concurrent_registration_installs_every_route()
    return finish()


if __name__ == "__main__":
    run_main(main)
