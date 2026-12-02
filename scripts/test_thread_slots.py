"""
Native thread slots are per-thread, take-and-test, and bounded.

# hyper-test: unit

Run: uv run hyper-test thread_slots
     uv run hyper-test thread_slots --build=debug

What was wrong
--------------
The platform had no per-thread primitive that reads through nothing shared.
Every Python-level answer — ``threading.local``, a ``get_ident()``-keyed module
dict, a tuple indexed by the thread id — reaches a SHARED CONTAINER to find the
thread's own entry, and on free-threaded 3.14 that shared touch is the whole
cost: the same dict lookup in a table no other thread reads runs at nearly the
speed of an attribute load. That is why the two remaining ``threading.local``
sites survived every replacement attempt — each replacement measured the shared
container, not the state.

What this proves
----------------
Every check asserts an OUTCOME, never the absence of an exception:

* **Isolation.** Twenty-four threads each write a distinct object into the SAME
  slot index and read it back after every other thread has written. Each one
  gets its own object back, by identity. A slot that were process-wide would
  hand some thread another thread's object, and a slot that were per-thread by
  accident of timing would fail under the barrier this uses to force every
  write to land before any read.
* **Take-and-test.** ``_tls_flag_enter`` answers True exactly once until the
  matching exit, and the second answer is False on the SAME thread while
  another thread's answer for the same flag is still True. That is the
  re-entrancy contract, asserted as a truth table over both threads.
* **Refusal, never a clamp.** Every hostile index — ``-1``, the ceiling, one
  over it, 2**40, 2**63, 2**64 — raises ``IndexError`` naming the ceiling, and
  the slot the caller legitimately holds is unchanged afterwards. A clamped
  index would be one thread's state served through another module's slot, and
  a clamp raises nothing at all, so the surviving contents are asserted too.
* **The registry refuses a duplicate name and does not spend an index doing
  it**, which is asserted by allocating after the refusal and checking the
  index the allocator hands out.
* **Exhaustion names the ceiling**, and ``release_thread_flag`` makes an index
  allocatable again — asserted by getting the same index back.

Reverting the fix fails this: with the bounds check removed, the hostile-index
checks fail (the refusals stop); with the array made ordinary rather than
``threadlocal``, the isolation checks fail; with ``_tls_flag_enter`` always
answering True, the re-entrancy truth table fails.

Measured peak RSS: 54 MB (one interpreter, 24 threads, no fixtures).
"""

import threading

from hyperdjango.immortal import is_immortal
from hyperdjango.native import (
    _tls_flag_enter,
    _tls_flag_exit,
    _tls_get,
    _tls_set,
    build_mode,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstate import (
    MAX_THREAD_FLAGS,
    MAX_THREAD_SLOTS,
    ThreadSlot,
    ThreadStateExhausted,
    allocated_flags,
    allocated_slots,
    release_thread_flag,
    thread_flag,
    thread_slot,
)

#: Threads for the isolation test. Twenty-four is the platform's worker count.
WORKERS = 24

#: The slots and flags this file allocates, once, at import — the way a module
#: that uses the primitive allocates them.
_ISOLATION_SLOT = thread_slot("test_thread_slots.isolation")
_SECOND_SLOT = thread_slot("test_thread_slots.second")
_REENTRANCY_FLAG = thread_flag("test_thread_slots.reentrancy")
_HOSTILE_FLAG = thread_flag("test_thread_slots.hostile")


class Marker:
    """A distinct object per thread, compared by IDENTITY.

    Deliberately not a dataclass: equality here must be identity, so that a
    slot handing back an equal-but-different object still fails.
    """

    __slots__ = ("owner",)

    def __init__(self, owner: int) -> None:
        self.owner = owner


def test_a_slot_is_this_threads_own() -> None:
    """Twenty-four threads, one slot index, twenty-four different objects."""
    written: dict[int, Marker] = {}
    read_back: dict[int, object] = {}
    lock = threading.Lock()
    all_written = threading.Barrier(WORKERS, timeout=60.0)

    def worker(index: int) -> None:
        mine = Marker(index)
        with lock:
            written[index] = mine
        _tls_set(_ISOLATION_SLOT, mine)
        # Nobody reads until everybody has written: without this the test
        # could pass on a process-wide slot simply because the threads never
        # overlapped.
        all_written.wait()
        with lock:
            read_back[index] = _tls_get(_ISOLATION_SLOT)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=90.0)

    check("every worker finished", all(not t.is_alive() for t in threads))
    check("every worker wrote", len(written) == WORKERS, f"{len(written)}")
    check("every worker read", len(read_back) == WORKERS, f"{len(read_back)}")
    mismatched = [i for i in range(WORKERS) if read_back.get(i) is not written.get(i)]
    check(
        "each thread read back its OWN object, by identity",
        not mismatched,
        f"threads that saw another thread's object: {mismatched}",
    )


def test_an_unset_slot_is_none_and_set_clears() -> None:
    """None is the empty answer, and None is how a caller empties a slot."""
    check("an unset slot reads as None", _tls_get(_SECOND_SLOT) is None)
    marker = Marker(0)
    _tls_set(_SECOND_SLOT, marker)
    check("the slot holds what was set", _tls_get(_SECOND_SLOT) is marker)
    _tls_set(_SECOND_SLOT, None)
    check("setting None clears the slot", _tls_get(_SECOND_SLOT) is None)

    # Replacing a value releases the old one HERE, on this thread; the caller's
    # own reference must survive that, which is what this asserts.
    first = Marker(1)
    second = Marker(2)
    _tls_set(_SECOND_SLOT, first)
    _tls_set(_SECOND_SLOT, second)
    check("the replacement is what the slot holds", _tls_get(_SECOND_SLOT) is second)
    check("the displaced object is still usable by its owner", first.owner == 1)
    _tls_set(_SECOND_SLOT, None)


def test_flag_reentrancy_truth_table() -> None:
    """Take-and-test, on this thread and independently on another."""
    check("the first enter takes the flag", _tls_flag_enter(_REENTRANCY_FLAG) is True)
    check(
        "a second enter on the same thread is refused",
        _tls_flag_enter(_REENTRANCY_FLAG) is False,
    )
    check(
        "and a third, so the refusal is not a one-shot",
        _tls_flag_enter(_REENTRANCY_FLAG) is False,
    )

    other: dict[str, object] = {}

    def elsewhere() -> None:
        other["enter"] = _tls_flag_enter(_REENTRANCY_FLAG)
        other["second"] = _tls_flag_enter(_REENTRANCY_FLAG)
        _tls_flag_exit(_REENTRANCY_FLAG)
        other["after_exit"] = _tls_flag_enter(_REENTRANCY_FLAG)
        _tls_flag_exit(_REENTRANCY_FLAG)

    thread = threading.Thread(target=elsewhere)
    thread.start()
    thread.join(timeout=60.0)

    check(
        "another thread takes the SAME flag while this one holds it",
        other["enter"] is True,
    )
    check("and is refused its own re-entry", other["second"] is False)
    check("and can take it again after its own exit", other["after_exit"] is True)

    check(
        "this thread still holds it through all of that",
        _tls_flag_enter(_REENTRANCY_FLAG) is False,
    )
    _tls_flag_exit(_REENTRANCY_FLAG)
    check("after exit it is free again", _tls_flag_enter(_REENTRANCY_FLAG) is True)
    _tls_flag_exit(_REENTRANCY_FLAG)

    # Exiting a flag this thread does not hold is a no-op, not a second
    # failure on a cleanup path.
    _tls_flag_exit(_REENTRANCY_FLAG)
    check("a redundant exit leaves the flag free", _tls_flag_enter(_REENTRANCY_FLAG))
    _tls_flag_exit(_REENTRANCY_FLAG)


#: Every index a caller can spell that names no slot. The ceiling and one over
#: it are the boundary; the rest are the shapes a hostile or confused caller
#: produces — a negative that would wrap to a huge usize, a value past 32 bits,
#: and two past what a C long long can hold.
HOSTILE_INDEXES: tuple[int, ...] = (
    -1,
    -(2**62),
    MAX_THREAD_SLOTS,
    MAX_THREAD_SLOTS + 1,
    2**40,
    2**63,
    2**64,
)


def test_hostile_slot_indexes_are_refused() -> None:
    """Refused with IndexError naming the ceiling — never clamped."""
    keeper = Marker(99)
    _tls_set(_SECOND_SLOT, keeper)

    for raw in HOSTILE_INDEXES:
        for label, call in (
            ("_tls_get", lambda i=raw: _tls_get(i)),
            ("_tls_set", lambda i=raw: _tls_set(i, keeper)),
        ):
            message = ""
            raised = ""
            try:
                call()
            except IndexError as exc:
                raised = "IndexError"
                message = str(exc)
            except Exception as exc:  # noqa: BLE001 — the point is WHICH type
                raised = type(exc).__name__
            check(
                f"{label}({raw}) raises IndexError",
                raised == "IndexError",
                f"got {raised or 'no exception'}",
            )
            check(
                f"{label}({raw}) names the ceiling",
                str(MAX_THREAD_SLOTS - 1) in message,
                f"message was {message!r}",
            )

    check(
        "the slot the caller legitimately holds is untouched",
        _tls_get(_SECOND_SLOT) is keeper,
        "a clamped index would have written through a real slot and raised nothing",
    )
    _tls_set(_SECOND_SLOT, None)


def test_hostile_flag_indexes_are_refused() -> None:
    """The flag array is checked against ITS OWN length."""
    check("a held flag to check against", _tls_flag_enter(_HOSTILE_FLAG) is True)
    for raw in (-1, MAX_THREAD_FLAGS, MAX_THREAD_FLAGS + 1, 2**40, 2**63, 2**64):
        raised = ""
        message = ""
        try:
            _tls_flag_enter(raw)
        except IndexError as exc:
            raised = "IndexError"
            message = str(exc)
        except Exception as exc:  # noqa: BLE001 — the point is WHICH type
            raised = type(exc).__name__
        check(
            f"_tls_flag_enter({raw}) raises IndexError",
            raised == "IndexError",
            f"got {raised or 'no exception'}",
        )
        check(
            f"_tls_flag_enter({raw}) names the flag ceiling",
            str(MAX_THREAD_FLAGS - 1) in message,
            f"message was {message!r}",
        )
    check(
        "the flag this thread holds is still held",
        _tls_flag_enter(_HOSTILE_FLAG) is False,
    )
    _tls_flag_exit(_HOSTILE_FLAG)

    # An index past the SLOT ceiling but inside the flag array must work as a
    # flag. One shared ceiling would make this refuse, which would silently cost
    # the flag array everything above index 63.
    beyond_slots = MAX_THREAD_SLOTS
    check(
        "an index past the slot ceiling is a valid FLAG",
        _tls_flag_enter(beyond_slots) is True,
        f"index {beyond_slots}, slot ceiling {MAX_THREAD_SLOTS - 1}",
    )
    check(
        "and it is take-and-test like any other",
        _tls_flag_enter(beyond_slots) is False,
    )
    _tls_flag_exit(beyond_slots)
    # The same index is out of range for a SLOT, which is the other half.
    refused = ""
    try:
        _tls_get(beyond_slots)
    except IndexError:
        refused = "IndexError"
    check(
        "the same index is out of range for a slot",
        refused == "IndexError",
        f"got {refused or 'no exception'}",
    )


def test_a_non_integer_index_is_a_type_error() -> None:
    """A wrong TYPE is a TypeError; a wrong VALUE is an IndexError."""
    for bad in ("0", None, 1.5, [0]):
        raised = ""
        try:
            _tls_get(bad)
        except TypeError:
            raised = "TypeError"
        except Exception as exc:  # noqa: BLE001 — the point is WHICH type
            raised = type(exc).__name__
        check(f"_tls_get({bad!r}) raises TypeError", raised == "TypeError", raised)


def test_the_registry_refuses_a_duplicate_name() -> None:
    """A name means one thing, and a refusal does not spend an index."""
    name = "test_thread_slots.duplicate_probe"
    first = thread_slot(name)
    raised = ""
    try:
        thread_slot(name)
    except ValueError as exc:
        raised = str(exc)
    check(
        "a duplicate slot name is refused, naming the bound index",
        str(first) in raised,
        f"got {raised!r}",
    )

    after = thread_slot("test_thread_slots.after_the_refusal")
    check(
        "the refusal did not consume an index",
        after == first + 1,
        f"first={first}, after={after}",
    )

    check(
        "the record is in the registry, immortal and frozen",
        isinstance(allocated_slots()[name], ThreadSlot)
        and is_immortal(allocated_slots()[name]),
    )
    record = allocated_slots()[name]
    frozen = False
    try:
        record.index = 0  # type: ignore[misc]
    except Exception:  # noqa: BLE001 — frozen dataclasses raise FrozenInstanceError
        frozen = True
    check("the record cannot be re-pointed after the fact", frozen)

    flag_name = "test_thread_slots.duplicate_flag_probe"
    thread_flag(flag_name)
    flag_raised = ""
    try:
        thread_flag(flag_name)
    except ValueError as exc:
        flag_raised = str(exc)
    check("a duplicate flag name is refused too", "already bound" in flag_raised)
    check("the flag registry lists it", flag_name in allocated_flags())


def test_exhaustion_names_the_ceiling() -> None:
    """Running the slot array out raises ThreadStateExhausted, naming it."""
    taken: list[int] = []
    raised = ""
    index = 0
    while True:
        try:
            taken.append(thread_slot(f"test_thread_slots.exhaust_{index}"))
        except ThreadStateExhausted as exc:
            raised = str(exc)
            break
        index += 1
        if index > MAX_THREAD_SLOTS + 8:
            break
    check(
        "the slot array runs out rather than growing forever",
        bool(raised),
        f"allocated {len(taken)} extra slots without exhausting",
    )
    check(
        "the exhaustion message names the ceiling",
        str(MAX_THREAD_SLOTS) in raised,
        f"got {raised!r}",
    )
    check(
        "exactly the array's worth of slots exist",
        len(allocated_slots()) == MAX_THREAD_SLOTS,
        f"{len(allocated_slots())} allocated, ceiling {MAX_THREAD_SLOTS}",
    )


def test_releasing_a_flag_makes_the_index_allocatable() -> None:
    """The free list, for an explicit teardown — not for thread lifecycle."""
    name = "test_thread_slots.releasable"
    index = thread_flag(name)
    release_thread_flag(index)
    check("the released name is gone from the registry", name not in allocated_flags())

    reused = thread_flag("test_thread_slots.reused")
    check(
        "the freed index is handed out again",
        reused == index,
        f"released {index}, next allocation got {reused}",
    )

    raised = ""
    try:
        release_thread_flag(index + 10_000)
    except ValueError as exc:
        raised = str(exc)
    check(
        "releasing an index nobody holds is refused",
        "not allocated" in raised,
        f"got {raised!r}",
    )


def main() -> bool:
    print("=" * 70)
    print(f"Native thread slots — build under test: {build_mode}")
    print(f"ceilings: {MAX_THREAD_SLOTS} slots, {MAX_THREAD_FLAGS} flags")
    print("=" * 70)
    test_a_slot_is_this_threads_own()
    test_an_unset_slot_is_none_and_set_clears()
    test_flag_reentrancy_truth_table()
    test_hostile_slot_indexes_are_refused()
    test_hostile_flag_indexes_are_refused()
    test_a_non_integer_index_is_a_type_error()
    test_the_registry_refuses_a_duplicate_name()
    test_releasing_a_flag_makes_the_index_allocatable()
    # Last: it fills the slot array, so nothing after it can allocate one.
    test_exhaustion_names_the_ceiling()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
