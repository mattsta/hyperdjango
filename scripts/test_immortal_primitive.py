"""
The immortal primitive pins an object, and pinning it is observable.

# hyper-test: unit

Run: uv run hyper-test immortal_primitive
     uv run hyper-test immortal_primitive --build=debug

What was wrong
--------------
Nothing in the platform could make an object immortal. On free-threaded 3.14
that is the ceiling under every Python-dominated per-request path: reading a
module-level settings table, route table or serializer plan writes a reference
count every thread shares, so the read does not scale and neither does anything
above it. The platform's own primitives benchmark measures the pinned read at
5.66x across twenty-four threads against 0.12x — losing throughput as threads
are added — for the identical read of an ordinary object.

What this proves
----------------
Every check here asserts an OUTCOME a caller can see, not the absence of an
exception:

* ``is_immortal`` is a truth table, taken before AND after the pin on the same
  object, over every shape a process-lifetime table is built from — dict, list,
  dataclass instance, str, int, tuple.
* The pinned object carries the interpreter's own immortal refcount SIGNATURE:
  ``sys.getrefcount`` reports ``_Py_IMMORTAL_INITIAL_REFCNT`` (3 << 30), which
  is the runtime's answer and not one this test could produce by accident, and
  it does not move when a thousand more references are taken and dropped.
* Pinning UNTRACKS a GC-tracked container (CPython's ``_Py_SetImmortal`` does
  this before pinning), so ``gc.is_tracked`` flips — asserted, because it is a
  real behavioural difference a caller introspecting the collector would meet.
* Eight threads calling ``gc.collect()`` for two seconds while sixteen read and
  mutate pinned containers leave those containers with exactly the contents
  they were given. A collector that treated a pinned container as garbage, or
  decref'd through it, would show up as a wrong count or a crash — not as an
  exception the harness could swallow.
* ``immortalize_values`` pins tuple and frozenset MEMBERS and refuses to
  recurse into dict and list values, which is the rule that keeps a
  per-request object out of a table walk. Both halves are asserted with fresh
  objects that nothing else could have pinned.

Reverting the fix fails this: with ``_immortalize`` a no-op returning its
argument, every truth-table row after the pin, the refcount signature, the
untracking and the recursion checks all fail.

Measured peak RSS: 74 MB (one interpreter, 24 threads, a few thousand small
objects held one list at a time).
"""

import gc
import sys
import threading
import time
from dataclasses import dataclass, field

from hyperdjango.immortal import (
    MAX_PIN_DEPTH,
    immortal,
    immortalize_values,
    is_immortal,
    pin_constants,
)
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main

#: ``_Py_IMMORTAL_INITIAL_REFCNT`` for a 64-bit build — CPython's
#: ``Include/refcount.h``. ``Py_REFCNT`` returns exactly this for any object
#: whose ``ob_ref_local`` is the immortal sentinel, so it is the signature an
#: immortal object reports and nothing else does.
IMMORTAL_REFCNT = 3 << 30

#: Threads for the collector stress, and how long to run it.
COLLECTORS = 8
READERS = 16
STRESS_SECONDS = 2.0

#: How many entries the stressed containers hold. Small: the point is the
#: collector racing the readers, not the size of the heap.
CONTAINER_ENTRIES = 64


@dataclass(slots=True)
class Plan:
    """Stands in for the process-lifetime records the platform pins.

    A slotted dataclass instance, because that is what a serializer plan, a
    route record and a thread-slot record all are, and an instance is the shape
    with the most machinery behind it (a type, a ``__dict__``-less layout, GC
    tracking) for a pin to get wrong.
    """

    name: str
    steps: tuple[str, ...] = ()
    extra: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Key:
    """A hashable record, for the frozenset half of the recursion rules."""

    name: str


def _fresh(text: str) -> str:
    """A str equal to ``text`` that is NOT an interned literal.

    Interned strings are already immortal, so a test that pinned a literal
    would pass with a no-op ``_immortalize``. Every string this file pins is
    built here.
    """
    return "".join([text[:1], text[1:]])


def _fresh_int() -> int:
    """A large int built at run time, so it is not a code-object constant.

    On free-threaded 3.14 the constants a code object carries are immortal
    before any of this platform's code runs, so an integer LITERAL cannot serve
    as an "ordinary object" in a truth table. Summing one makes an object the
    compiler never saw.
    """
    return sum(i * 1_000_000_007 for i in range(11, 17))


# Module-level tables, pinned at the bottom of this file by pin_constants, so
# the function is exercised the way a real module uses it. The dict's values
# are COMPUTED: a small-int or literal-string value is immortal before the pin
# and would let a pin_constants that ignores a dict's values pass this file —
# which is exactly what it did until the settings tables showed 77 computed
# values left ordinary.
TABLE: dict[str, int | str] = {"a": _fresh_int(), "b": _fresh("bee")}
NAMES: tuple[str, ...] = (_fresh("alpha"), _fresh("beta"))


def test_truth_table_before_and_after() -> None:
    """Every shape a process-lifetime table is built from, pinned."""
    subjects: tuple[tuple[str, object], ...] = (
        ("dict", {"k": 1}),
        ("list", [1, 2, 3]),
        ("dataclass instance", Plan(name=_fresh("orders"))),
        ("str", _fresh("hyperdjango-immortal-subject")),
        # A large int, COMPUTED rather than written: CPython's small-int cache
        # stops at 256, and on 3.14t a large integer LITERAL is folded into a
        # code-object constant, which the free-threaded build already pins —
        # either would make this row vacuous.
        ("int", _fresh_int()),
        ("tuple", (object(), object())),
    )
    for label, obj in subjects:
        check(f"{label}: ordinary before pinning", is_immortal(obj) is False)
        returned = immortal(obj)
        check(f"{label}: immortal returns the same object", returned is obj)
        check(f"{label}: immortal after pinning", is_immortal(obj) is True)


def test_pinning_is_idempotent() -> None:
    """A second pin changes nothing a caller can see."""
    obj = {"once": 1}
    immortal(obj)
    signature = sys.getrefcount(obj)
    for _ in range(100):
        check("idempotent pin returns the object", immortal(obj) is obj)
    check("still immortal", is_immortal(obj) is True)
    check(
        "the refcount signature did not move",
        sys.getrefcount(obj) == signature,
        f"{sys.getrefcount(obj)} vs {signature}",
    )


def test_the_interpreters_own_immortals_read_as_immortal() -> None:
    """The truth table's other half: what was ALREADY pinned.

    If ``is_immortal`` simply answered False for everything, the rows above
    would still pass after a pin that did nothing only if the pin worked. These
    rows fail a reader that answers False for everything, and the rows above
    fail one that answers True for everything, so between them no constant
    function passes this file.
    """
    for label, obj in (
        ("None", None),
        ("True", True),
        ("a small int", 5),
        ("the str type", str),
        ("an interned literal", "hyperdjango"),
    ):
        check(f"{label} is immortal before anything pins it", is_immortal(obj) is True)


def test_refcount_signature() -> None:
    """A pinned object reports the runtime's immortal refcount, unchanging."""
    obj = Plan(name=_fresh("signature"))
    before = sys.getrefcount(obj)
    check(
        "an ordinary object's refcount is a small number",
        before < 1000,
        f"getrefcount={before}",
    )
    immortal(obj)
    check(
        "a pinned object reports _Py_IMMORTAL_INITIAL_REFCNT",
        sys.getrefcount(obj) == IMMORTAL_REFCNT,
        f"getrefcount={sys.getrefcount(obj)}, expected {IMMORTAL_REFCNT}",
    )
    # Taking and dropping a thousand references must not move it: that is what
    # "not reference counted" means, and it is the property the whole scaling
    # argument rests on.
    held = [obj] * 1000
    check(
        "a thousand more references do not move it",
        sys.getrefcount(obj) == IMMORTAL_REFCNT,
        f"getrefcount={sys.getrefcount(obj)}",
    )
    del held
    check(
        "dropping them does not move it either",
        sys.getrefcount(obj) == IMMORTAL_REFCNT,
        f"getrefcount={sys.getrefcount(obj)}",
    )


def test_pinning_untracks_a_gc_container() -> None:
    """``_Py_SetImmortal`` untracks before pinning — assert it, don't assume it.

    An untracked object is a GC root, which is the safe direction: everything it
    references keeps its external-reference contribution and cannot be
    collected while the pinned container holds it. It is asserted here because
    it is a real, observable difference — code that reads ``gc.get_objects()``
    will stop seeing the object — and because the collector stress below is
    only meaningful if this is what actually happened.
    """
    container: dict[str, int] = {"k": 1}
    check("tracked before pinning", gc.is_tracked(container) is True)
    immortal(container)
    check("untracked after pinning", gc.is_tracked(container) is False)

    # And the thing it holds is untouched by that: an object reachable ONLY
    # through the pinned container survives a full collection.
    held = Plan(name=_fresh("held-only-by-a-pinned-dict"))
    holder: dict[str, Plan] = {"plan": held}
    immortal(holder)
    del held
    gc.collect()
    check(
        "an object held only by a pinned container survives collection",
        holder["plan"].name == "held-only-by-a-pinned-dict",
        f"{holder['plan']!r}",
    )


def test_collect_races_readers_and_writers() -> None:
    """Eight collectors against sixteen readers/mutators, for two seconds.

    The assertion is on the CONTENTS afterwards, not on "nothing raised": a
    collector that treated a pinned container as garbage, or decref'd through
    one, corrupts what the readers see or crashes the process. Both are
    outcomes; neither is an exception this could swallow.
    """
    shared_list: list[int] = list(range(CONTAINER_ENTRIES))
    shared_dict: dict[int, Plan] = {
        i: Plan(name=f"plan-{i}", steps=(_fresh("load"), _fresh("dump")))
        for i in range(CONTAINER_ENTRIES)
    }
    immortal(shared_list)
    immortal(shared_dict)
    immortalize_values(shared_dict)

    stop = threading.Event()
    failures: list[str] = []
    lock = threading.Lock()
    deadline = time.monotonic() + STRESS_SECONDS

    def collector() -> None:
        while not stop.is_set() and time.monotonic() < deadline:
            gc.collect()

    def reader(index: int) -> None:
        local_key = index % CONTAINER_ENTRIES
        while not stop.is_set() and time.monotonic() < deadline:
            for _ in range(200):
                plan = shared_dict[local_key]
                if plan.name != f"plan-{local_key}" or plan.steps != ("load", "dump"):
                    with lock:
                        failures.append(f"reader {index} saw {plan!r}")
                    return
                if shared_list[local_key] != local_key:
                    with lock:
                        failures.append(
                            f"reader {index} saw list[{local_key}]="
                            f"{shared_list[local_key]}"
                        )
                    return
                # Mutating a pinned container is legal (rule 3) and is part of
                # what must stay correct under a concurrent collection.
                plan.extra[index] = index

    threads = [threading.Thread(target=collector) for _ in range(COLLECTORS)]
    threads += [
        threading.Thread(target=reader, args=(i,)) for i in range(1, READERS + 1)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=STRESS_SECONDS + 30.0)
    stop.set()

    check("no thread is still running", all(not t.is_alive() for t in threads))
    check("no reader saw corrupted contents", not failures, "; ".join(failures[:3]))
    check(
        "the pinned list still holds what it was given",
        shared_list == list(range(CONTAINER_ENTRIES)),
        f"len={len(shared_list)}",
    )
    check(
        "the pinned dict still holds what it was given",
        len(shared_dict) == CONTAINER_ENTRIES
        and all(shared_dict[i].name == f"plan-{i}" for i in range(CONTAINER_ENTRIES)),
        f"len={len(shared_dict)}",
    )
    check(
        "the pinned containers are still immortal after the collections",
        is_immortal(shared_list) and is_immortal(shared_dict),
    )


def test_immortalize_values_recursion_rules() -> None:
    """Tuple/frozenset members are pinned; dict and list values are not."""
    member_a = Plan(name=_fresh("tuple-member-a"))
    member_b = Key(name=_fresh("frozenset-member-b"))
    nested_member = Plan(name=_fresh("nested-tuple-member"))
    dict_value = Plan(name=_fresh("value-inside-a-dict"))
    list_item = Plan(name=_fresh("item-inside-a-list"))

    table: dict[str, object] = {
        "a_tuple": (member_a, (nested_member,)),
        "a_frozenset": frozenset({member_b}),
        "a_dict": {"inner": dict_value},
        "a_list": [list_item],
        "a_plain": Plan(name=_fresh("plain-value")),
    }
    immortalize_values(table)

    check("the table itself is NOT pinned by this call", is_immortal(table) is False)
    check("a plain value is pinned", is_immortal(table["a_plain"]) is True)
    check("the tuple value is pinned", is_immortal(table["a_tuple"]) is True)
    check("a tuple member is pinned", is_immortal(member_a) is True)
    check("a nested tuple member is pinned", is_immortal(nested_member) is True)
    check("the frozenset value is pinned", is_immortal(table["a_frozenset"]) is True)
    check("a frozenset member is pinned", is_immortal(member_b) is True)
    check("the dict value is pinned", is_immortal(table["a_dict"]) is True)
    check(
        "a value INSIDE a dict is left ordinary",
        is_immortal(dict_value) is False,
        "recursing into a mutable container would pin whatever it holds later",
    )
    check("the list value is pinned", is_immortal(table["a_list"]) is True)
    check(
        "an item INSIDE a list is left ordinary",
        is_immortal(list_item) is False,
    )


def test_immortalize_values_refuses_an_over_deep_nest() -> None:
    """The depth ceiling refuses, naming itself, rather than raising RecursionError."""
    deep: object = Plan(name=_fresh("bottom"))
    for _ in range(MAX_PIN_DEPTH + 2):
        deep = (deep,)
    raised = ""
    try:
        immortalize_values({"deep": deep})
    except ValueError as exc:
        raised = str(exc)
    check(
        "an over-deep nest is refused with a ValueError naming the depth",
        str(MAX_PIN_DEPTH) in raised,
        f"got {raised!r}",
    )

    # And one AT the ceiling is accepted, so the refusal is a boundary rather
    # than a blanket.
    shallow: object = Plan(name=_fresh("shallow-bottom"))
    bottom = shallow
    for _ in range(MAX_PIN_DEPTH - 1):
        shallow = (shallow,)
    immortalize_values({"shallow": shallow})
    check("a nest at the ceiling is pinned all the way down", is_immortal(bottom))


def test_pin_constants() -> None:
    """The module tables named at the bottom of this file are pinned."""
    check("a named dict constant is pinned", is_immortal(TABLE) is True)
    check(
        "its computed values are pinned too",
        is_immortal(TABLE["a"]) is True and is_immortal(TABLE["b"]) is True,
    )
    check("a named tuple constant is pinned", is_immortal(NAMES) is True)
    check("its members are pinned", all(is_immortal(n) for n in NAMES))

    raised = ""
    try:
        pin_constants(globals(), ("NOT_A_REAL_CONSTANT",))
    except KeyError as exc:
        raised = str(exc)
    check(
        "a name that is not defined is refused, not silently skipped",
        "NOT_A_REAL_CONSTANT" in raised,
        f"got {raised!r}",
    )


def main() -> bool:
    print("=" * 70)
    print(f"Immortal primitive — native build under test: {build_mode}")
    print("=" * 70)
    test_truth_table_before_and_after()
    test_pinning_is_idempotent()
    test_the_interpreters_own_immortals_read_as_immortal()
    test_refcount_signature()
    test_pinning_untracks_a_gc_container()
    test_collect_races_readers_and_writers()
    test_immortalize_values_recursion_rules()
    test_immortalize_values_refuses_an_over_deep_nest()
    test_pin_constants()
    print()
    return finish()


pin_constants(globals(), ("TABLE", "NAMES"))


if __name__ == "__main__":
    run_main(main)
