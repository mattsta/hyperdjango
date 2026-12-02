"""Per-thread state that reads through nothing shared.

Every Python-level answer to "where does this thread's state live" — a
``threading.local``, a ``get_ident()``-keyed module dict, a tuple indexed by the
thread id — reaches a SHARED CONTAINER to find the thread's own entry, and on
free-threaded 3.14 that shared touch is the entire cost. The platform's
primitives benchmark (``scripts/bench_per_thread_primitives_scaling.py``) makes
the point by isolating it: the same dict lookup in a table no other thread
reads runs at nearly the speed of an attribute load, while the shared one
flattens to a fraction of the machine's own control. The lookup is nearly free;
sharing the container is not.

This module is the shape that measurement never had available. A slot is an
index into a Zig ``threadlocal`` array — the thread's own storage, reached from
the thread pointer, with no Python object and no reference count anywhere on
the path. Reading one is a single C call.

Using it
--------
Allocate at import time, by name, once per module::

    from hyperdjango.native import _tls_get, _tls_set
    from hyperdjango.threadstate import thread_slot

    _TIMELINE_SLOT = thread_slot("standalone_middleware.timeline")

and on the hot path, read it with the native function bound as a module-level
name::

    timeline = _tls_get(_TIMELINE_SLOT)

Both halves matter. ``_tls_get`` imported at module top is one global load of a
name whose value is a builtin function; reaching it through
``hyperdjango.native._tls_get`` per call would put a module object and an
attribute lookup back on the path, which is the shared read this primitive
exists to remove. ``_SLOT`` is a small int, which is immortal, so reading it
costs nothing either.

Flags
-----
A *flag* is a per-thread boolean with take-and-test as one operation::

    if not _tls_flag_enter(_GUARD):
        return          # this thread is already inside
    try:
        ...
    finally:
        _tls_flag_exit(_GUARD)

That is the re-entrancy answer — "am I already in here on this thread" — and it
is a separate primitive from a slot because there is no window between testing
and taking for a re-entrant call to slip through. Flags are counted separately
and there are far more of them, because the natural consumer allocates one per
INSTANCE of something a program may have many of (a guard per log handler)
rather than one per named concept.

Lifetime
--------
Threads live for the serve: there is no destructor, no reaper, no thread-exit
machinery, and none is wanted. The consequence, stated because a caller has to
know it: **a slot's last object stays alive until that thread's next
``_tls_set`` on the same slot**, or forever if there is none. What that bounds
is the slot count per live thread — a number fixed by program text, since slots
are allocated by name at import — and nothing a request can influence. A slot
holding a per-request object would be a misuse of the primitive, not a reason
to build a reaper.

``release_thread_flag`` exists for the one case that is not thread lifecycle: an
explicit API operation that destroys the thing a flag was allocated FOR, such
as ``logger.remove()`` dropping a handler. It returns the index to a free list
so a long-lived process that adds and removes handlers does not exhaust the
flag space. It says nothing about any thread.

When a slot is the WRONG answer
-------------------------------
A slot is for state that belongs to the THREAD. State that belongs to the
REQUEST wants a ``ContextVar`` and nothing else: two requests multiplexed on
one event-loop thread share a thread but must not share a tenant, a span, a
language or a transaction, and a slot would give them one between them.

**A ContextVar is the right shape for request-scoped state, and the ContextVar
object must be pinned.** Build it at module level and wrap the construction::

    from hyperdjango.immortal import immortal

    _current_tenant: contextvars.ContextVar[TenantRef | None] = immortal(
        contextvars.ContextVar("hyper_current_tenant", default=None)
    )

The pin is not an optimisation to weigh — it is part of the shape. The
primitives benchmark's old ContextVar rows read at a fraction of the machine's
control and were taken for a long time as the cost of a ContextVar; they were
measuring the load of the module-level NAME, which held an ordinary object
whose reference count every thread shares. ``ContextVar.get`` caches the
calling thread's answer on the variable itself, so the lookup was thread-local
all along. Pinned, the same set-and-read runs at 93 M/s and 6.75x across eight
threads against 3.9 M/s and 0.66x unpinned, and 130 M/s against 3.8 M/s at
twenty-four — a 24x and a 34x difference from the pin alone.

A ContextVar is process-lifetime by construction: built once at module import
and never rebuilt, which is exactly the eligibility rule in
:mod:`hyperdjango.immortal`. What it HOLDS is per-request and stays an ordinary
object — the pin is on the channel, never on what flows through it. One built
per request or per call is a defect in its own right, pin or no pin: there is
one variable per concept, set per request.

``tests/test_process_lifetime_tables.py`` names the platform's own variables and
``scripts/test_contextvar_pinned.py`` walks their modules, so a new module-level
ContextVar that arrives without the pin fails by name rather than by curve.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.native import _tls_capacity, _tls_get, _tls_set

__all__ = [
    "MAX_THREAD_FLAGS",
    "MAX_THREAD_SLOTS",
    "ThreadSlot",
    "ThreadStateExhausted",
    "allocated_flags",
    "allocated_slots",
    "read_thread_slot",
    "release_thread_flag",
    "thread_flag",
    "thread_slot",
    "write_thread_slot",
]

read_thread_slot = _tls_get
"""The calling thread's object in a slot (``None`` until it writes one) —
the public name of the native read, the SAME builtin function, so binding it
at a module's top costs what ``_tls_get`` does. For code outside the
platform (a service), which may not reach the native module's private
names."""

write_thread_slot = _tls_set
"""Store the calling thread's object in a slot — the public name of the
native write (see :data:`read_thread_slot`)."""

#: The two ceilings, read from the native arrays rather than restated here, so
#: the Python half cannot drift from the storage it hands out indexes into.
MAX_THREAD_SLOTS: int
MAX_THREAD_FLAGS: int
MAX_THREAD_SLOTS, MAX_THREAD_FLAGS = _tls_capacity()


class ThreadStateExhausted(RuntimeError):
    """Every slot (or flag) in the native array is allocated.

    Not a condition to retry or degrade past: the arrays are sized for a
    program's declared per-thread state, so reaching the ceiling means either
    a module is allocating in a loop instead of once at import, or the
    platform genuinely needs a larger array — and both of those are answered by
    a person reading this message, not by the process continuing with a
    borrowed index.
    """


@dataclass(frozen=True, slots=True)
class ThreadSlot:
    """One allocation out of a native thread-local array.

    Args:
        name: What the slot holds, as the registry knows it. Unique across the
            process, and worth spelling ``module.purpose`` so the registry
            listing reads as an inventory.
        index: The integer to pass to ``_tls_get``/``_tls_set`` (or
            ``_tls_flag_enter``/``_tls_flag_exit`` for a flag).
        kind: ``"slot"`` or ``"flag"`` — which native array ``index`` indexes.

    Frozen because the binding of a name to an index is what every reader of
    that slot depends on: a record that could be edited after the fact would
    let one module's writes land in another module's slot.
    """

    name: str
    index: int
    kind: str


@dataclass(slots=True)
class _Allocator:
    """The free list and cursor for one native array.

    Not a registry itself — :data:`_SLOTS` and :data:`_FLAGS` hold the
    name→record bindings and the platform's one duplicate policy with them.
    This owns only the question of which index is next, which is why it is the
    thing the lock guards: a name refused by the registry must not consume an
    index, so the two decisions are taken together under this lock.
    """

    kind: str
    ceiling: int
    registry: Registry[str, ThreadSlot]
    _cursor: int = 0
    _free: list[int] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def allocate(self, name: str) -> int:
        with self._lock:
            existing = self.registry.get(name)
            if existing is not None:
                # The registry's policy is that a name means one thing. Raise
                # the way it raises, before an index is spent, so a duplicate
                # import-time allocation cannot leak the array away one
                # refused call at a time.
                raise ValueError(
                    f"thread_{self.kind}: the thread {self.kind} name {name!r} "
                    f"is already bound to index {existing.index}, and rebinding "
                    f"it would put two modules' state in one place. Pick "
                    f"another name."
                )
            if self._free:
                index = self._free.pop()
            elif self._cursor < self.ceiling:
                index = self._cursor
                self._cursor += 1
            else:
                raise ThreadStateExhausted(
                    f"thread_{self.kind}: all {self.ceiling} thread "
                    f"{self.kind}s are allocated ({name!r} asked for one more). "
                    f"Allocate once per module at import, not per call."
                )
            record = immortal(ThreadSlot(name=name, index=index, kind=self.kind))
            self.registry.register(name, record)
            return index

    def release(self, index: int) -> None:
        with self._lock:
            for name, record in self.registry.snapshot().items():
                if record.index == index:
                    self.registry.unregister(name)
                    self._free.append(index)
                    return
        raise ValueError(
            f"release_thread_{self.kind}: index {index} is not allocated. "
            f"Releasing an index nobody holds would hand it out twice."
        )


#: The two name→record authorities. Pinned: they are read for the life of the
#: process and never rebuilt, and `tests/test_process_lifetime_tables.py` holds
#: them to that.
_SLOTS: Registry[str, ThreadSlot] = immortal(
    Registry(subject="thread slot", call="thread_slot")
)
_FLAGS: Registry[str, ThreadSlot] = immortal(
    Registry(subject="thread flag", call="thread_flag")
)

_SLOT_ALLOCATOR = immortal(
    _Allocator(kind="slot", ceiling=MAX_THREAD_SLOTS, registry=_SLOTS)
)
_FLAG_ALLOCATOR = immortal(
    _Allocator(kind="flag", ceiling=MAX_THREAD_FLAGS, registry=_FLAGS)
)


def thread_slot(name: str) -> int:
    """Allocate the per-thread object slot ``name``, returning its index.

    Call once, at module level, and bind the result to a module constant. The
    index is what ``_tls_get``/``_tls_set`` take.

    Raises:
        ValueError: ``name`` is already allocated. Two modules sharing a slot
            name would share the slot, so the second one is refused rather
            than quietly given the first one's storage.
        ThreadStateExhausted: every slot is allocated.
    """
    return _SLOT_ALLOCATOR.allocate(name)


def thread_flag(name: str) -> int:
    """Allocate the per-thread flag ``name``, returning its index.

    The index is what ``_tls_flag_enter``/``_tls_flag_exit`` take. Unlike a
    slot, a flag may be released with :func:`release_thread_flag` when the
    thing it guards is explicitly destroyed.

    Raises:
        ValueError: ``name`` is already allocated.
        ThreadStateExhausted: every flag is allocated.
    """
    return _FLAG_ALLOCATOR.allocate(name)


def release_thread_flag(index: int) -> None:
    """Return ``index`` to the free list.

    For an explicit API operation that destroys what the flag guarded —
    ``logger.remove()`` dropping a handler is the case this exists for — and
    never for anything to do with a thread ending. After this call the index
    may be handed to a later :func:`thread_flag`, so the caller must be certain
    nothing still reads it.

    Any thread still holding the flag keeps its byte set; the next allocation
    of that index therefore starts from an unknown state on such a thread, so
    release a flag only from the operation that is tearing its owner down.

    Raises:
        ValueError: ``index`` is not currently allocated.
    """
    _FLAG_ALLOCATOR.release(index)


def allocated_slots() -> dict[str, ThreadSlot]:
    """Every allocated object slot, by name. Read-only."""
    return _SLOTS.snapshot()


def allocated_flags() -> dict[str, ThreadSlot]:
    """Every allocated flag, by name. Read-only."""
    return _FLAGS.snapshot()
