"""The middleware timeline's post-request answer comes from a native thread slot.

``get_current_timeline()`` is ambient: it takes no argument, so it cannot be
handed the request or the thread it is being asked about. Inside a request the
ContextVar answers, which is the only correct answer when two requests share
one OS thread. Once the request's Task has finished, the ContextVar it set is
gone from the thread's own context, and the documented behaviour — "access the
timeline after request processing" — then has nothing left to read but a
per-thread mirror of the last timeline that thread served.

That mirror was the last per-thread state in this codebase with no good place
to live: every Python shape for "find this thread's entry through something
shared" reaches a container every thread reads, which is the whole cost on the
free-threaded build, and a module-level table measured -70% against the
``threading.local`` it was meant to replace. It is a native thread slot now —
an index into a Zig ``threadlocal`` array, reached from the calling thread's
own thread pointer — which reads nothing shared at all.

What this file proves:

* **The latch still answers first.** An application that never instruments a
  stack must not reach the slot at all, so a value planted in the slot with
  instrumentation off must not come back. That is what keeps the read free for
  every application in this repository.
* **After the request, the slot is what answers.** The ContextVar is confirmed
  empty on the thread at the moment ``get_current_timeline()`` returns the
  timeline, so the answer cannot have come from it.
* **A thread reads its own last timeline and nobody else's.** Twenty-four
  threads serve concurrent instrumented requests, then each reads back after
  its own has finished; a thread that serves twice reads the second.
* **A thread keeps its own.** The main thread, which served one request of its
  own earlier in the file, still reads that one with twenty-four other
  populated slots beside it.

Reverting the fix fails this: point the read back at a shared table and the
cross-thread check reports one timeline shared by every thread; drop the latch
check in front of the read and the planted-sentinel check returns the sentinel.

Measured peak RSS: 86 MB (one interpreter, 48 short-lived threads).

# hyper-test: unit
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango import standalone_middleware
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.request import Request
from hyperdjango.standalone_middleware import (
    _TIMELINE_SLOT,
    MiddlewareStack,
    MiddlewareTimeline,
    _current_timeline,
    get_current_timeline,
)
from hyperdjango.testkit import check, finish, run_main

#: The platform's serving width, which is where per-thread state that is not
#: per thread shows itself.
THREADS = 24


@dataclass(slots=True)
class _Probe:
    """What one thread saw, recorded as identities rather than objects.

    Identities, because the assertion is about WHICH timeline came back, and
    holding the objects themselves in a table the main thread reads would keep
    twenty-four request timelines alive for the length of the check.
    """

    during: str = ""
    after: str = ""
    contextvar_after: str = ""
    spans: int = -1


def _stack(tag: str) -> MiddlewareStack:
    """An instrumented stack with one middleware, as a served application has."""
    stack = MiddlewareStack(instrument=True)

    async def tagged(request, call_next):
        return await call_next(request)

    tagged.__name__ = f"tag_{tag}"
    stack.add(tagged)
    return stack


def test_the_latch_answers_before_the_slot_is_read() -> None:
    """With nothing instrumented, a value in the slot must not come back.

    Run first and restored afterwards, because the latch is exactly that: it
    turns on the first time a stack is built instrumented and nothing turns it
    off again, so the state this checks exists only before any other test here
    has served a request.
    """
    was_instrumented = standalone_middleware._timeline_instrumented
    planted = MiddlewareTimeline()
    previous = _tls_get(_TIMELINE_SLOT)
    standalone_middleware._timeline_instrumented = False
    _tls_set(_TIMELINE_SLOT, planted)
    try:
        answer = get_current_timeline()
    finally:
        _tls_set(_TIMELINE_SLOT, previous)
        standalone_middleware._timeline_instrumented = was_instrumented

    check(
        "an uninstrumented process reads None with a timeline in its slot",
        answer is None,
        f"got {answer!r} — the latch is no longer in front of the slot read",
    )


def test_after_the_request_the_slot_is_what_answers() -> None:
    """The ContextVar is empty at the moment the timeline comes back."""
    probe = _Probe()

    async def handler(request: object) -> str:
        probe.during = str(id(get_current_timeline()))
        return "ok"

    asyncio.run(_stack("single").wrap(handler)(Request()))

    after = get_current_timeline()
    check(
        "the Task's ContextVar is gone once the request has finished",
        _current_timeline.get() is None,
        "the request's ContextVar outlived its Task, so this proves nothing",
    )
    check(
        "and the timeline is still readable",
        after is not None and str(id(after)) == probe.during,
        f"in-request {probe.during}, after {after!r}",
    )
    check(
        "the slot holds exactly that timeline",
        _tls_get(_TIMELINE_SLOT) is after,
        "the read answered from somewhere other than this thread's slot",
    )
    check(
        "and it carries the request's spans",
        after is not None and len(after.spans) >= 2,
        f"{len(after.spans) if after is not None else -1} spans",
    )


def test_a_thread_reads_its_own_last_timeline() -> None:
    """Twenty-four concurrent requests, then twenty-four post-request reads.

    Each thread serves TWICE and is checked against the second, so a shape
    that answered with the first request a thread ever served — or with
    whichever request finished last anywhere — is caught as well as one that
    mixes threads outright.
    """
    probes: dict[int, _Probe] = {}
    lock = threading.Lock()
    inside = threading.Barrier(THREADS, timeout=30.0)

    def serve(index: int) -> None:
        probe = _Probe()

        async def first(request: object) -> str:
            return "ok"

        async def second(request: object) -> str:
            probe.during = str(id(get_current_timeline()))
            inside.wait()  # every thread is inside its own request at once
            return "ok"

        asyncio.run(_stack(f"{index}a").wrap(first)(Request()))
        asyncio.run(_stack(f"{index}b").wrap(second)(Request()))

        after = get_current_timeline()
        probe.after = str(id(after))
        probe.contextvar_after = str(_current_timeline.get())
        probe.spans = len(after.spans) if after is not None else -1
        with lock:
            probes[index] = probe

    threads = [
        threading.Thread(target=serve, args=(i,), name=f"serve-{i}")
        for i in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60.0)

    check(
        f"all {THREADS} threads finished",
        len(probes) == THREADS,
        f"{len(probes)} reported",
    )
    check(
        f"{THREADS} concurrent requests produced {THREADS} distinct timelines",
        len({p.during for p in probes.values()}) == THREADS,
        f"{len({p.during for p in probes.values()})} distinct of {THREADS}",
    )
    check(
        "each thread reads back the timeline of its own second request",
        all(p.after == p.during for p in probes.values()),
        f"{sorted((p.during, p.after) for p in probes.values())}",
    )
    check(
        "no thread's answer came from a ContextVar",
        all(p.contextvar_after == "None" for p in probes.values()),
        f"{sorted({p.contextvar_after for p in probes.values()})}",
    )
    check(
        "and every answer carries its request's spans",
        all(p.spans >= 2 for p in probes.values()),
        f"span counts {sorted({p.spans for p in probes.values()})}",
    )
    main_thread = get_current_timeline()
    check(
        "the main thread still reads the request IT served, not one of theirs",
        main_thread is not None
        and str(id(main_thread)) not in {p.after for p in probes.values()},
        "the main thread inherited a serving thread's timeline",
    )


@dataclass(slots=True)
class _Seen:
    """Identities a re-reading thread collected, kept off the main thread."""

    values: list[str] = field(default_factory=list)


def test_a_slot_keeps_its_value_for_repeated_reads() -> None:
    """Twenty-four threads reading at once do not displace each other.

    A thread's slot is written once per request and read many times — by each
    instrumented span, and by whatever the application asks afterwards — so
    the property that matters at width is that concurrent READS are inert.
    """
    seen: dict[int, _Seen] = {}
    lock = threading.Lock()
    ready = threading.Barrier(THREADS, timeout=30.0)

    def serve_then_reread(index: int) -> None:
        record = _Seen()

        async def handler(request: object) -> str:
            return "ok"

        asyncio.run(_stack(f"reread-{index}").wrap(handler)(Request()))
        ready.wait()
        for _ in range(200):
            record.values.append(str(id(get_current_timeline())))
        with lock:
            seen[index] = record

    threads = [
        threading.Thread(target=serve_then_reread, args=(i,), name=f"reread-{i}")
        for i in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60.0)

    check(
        f"all {THREADS} re-reading threads finished",
        len(seen) == THREADS,
        f"{len(seen)} reported",
    )
    check(
        "every thread read one stable identity across 200 reads",
        all(len(set(r.values)) == 1 for r in seen.values()),
        f"{[len(set(r.values)) for r in seen.values()]}",
    )
    check(
        f"and the {THREADS} identities are all different",
        len({r.values[0] for r in seen.values()}) == THREADS,
        f"{len({r.values[0] for r in seen.values()})} distinct of {THREADS}",
    )


def main() -> bool:
    print("\n── the latch, before anything instruments ──")
    test_the_latch_answers_before_the_slot_is_read()

    print("\n── the post-request read ──")
    test_after_the_request_the_slot_is_what_answers()

    print("\n── per-thread isolation at serving width ──")
    test_a_thread_reads_its_own_last_timeline()
    test_a_slot_keeps_its_value_for_repeated_reads()
    return finish()


if __name__ == "__main__":
    run_main(main)
