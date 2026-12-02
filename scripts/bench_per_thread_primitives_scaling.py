"""Thread scaling of every primitive this codebase can use for per-thread state.

The rule about where per-thread state lives rests on a measurement, and this is
the measurement. It puts every candidate side by side at 1, 8 and 24 threads so
a claim about any of them is a number from this machine rather than a
recollection:

``owned_attribute``   a plain attribute on an object the thread alone holds —
                      the ceiling, and what every shape below degrades into
                      once its lookup has happened.
``global_immortal``   reading a module-level name whose value is immortal
                      (``True``). The load itself, with no reference count.
``pinned_global_object``  the same read where the value is an ordinary object
                      that ``hyperdjango.immortal.immortal`` has PINNED. It
                      sits with the immortal latch rather than with
                      ``global_object``, which is the whole claim of the
                      primitive: what makes the latch free is that its value is
                      immortal, not that it is a bool.
``native_slot_get``   ``_tls_get(SLOT)`` — a Zig ``threadlocal`` array indexed
                      by a small int, reached from the thread pointer. One C
                      call, no Python container, nothing shared on the path.
``native_flag_enter_exit``  one take-and-release of a native per-thread flag,
                      both C calls counted, because a guard is never taken
                      without being released.
``pinned_dict_get``   ``TABLE.get(key)`` where ``TABLE`` is a module-level dict
                      that is pinned along with its values, reached BY NAME on
                      every call. That is the shape of ``get_setting``.
``unpinned_dict_get`` byte-for-byte the same read over a table that is not
                      pinned. The pair is what says what pinning a settings
                      table is worth, and it is the largest gap in this file.
``global_object``     reading a module-level name whose value is an ordinary
                      object, so the load increments a reference count every
                      thread shares. This is the floor under every
                      shared-container shape below, and the reason a hot path's
                      budget for module-global reads is counted rather than
                      waved at.
``get_ident_call``    ``threading.get_ident()`` on its own — one global load
                      and one C call.
``ident_dict_hit``    ``_table.get(get_ident())`` where the entry exists — the
                      shape ``templating._thread_slots`` and its siblings use.
``ident_dict_miss``   the same read where the table is empty, which is what a
                      process that never populated the table pays.
``ident_dict_hit_bound``  the same hit through a module-level bound ``get``,
                      paying the module-global load once instead of twice.
``owned_dict_hit``    the SAME lookup in a dict no other thread reads. This is
                      the control that separates what the lookup costs from
                      what SHARING the container costs, and the answer is that
                      the lookup is nearly free and the sharing is not.
``shared_dict_tuple_key`` / ``shared_dict_str_key`` /
``shared_dict_int_key_small`` / ``shared_dict_int_key_big``
                      the same read over the same shared, pinned table under
                      four different KEY types, with a key each thread built
                      for itself. They came out of the compiled-SQL cache,
                      which a whole package of pinning had left unmoved.
``shared_dict_tuple_key_pinned`` / ``shared_dict_str_key_pinned`` /
``shared_dict_int_key_big_pinned``
                      byte for byte those reads where the keys the table
                      STORES are pinned as well as its values. The pairs are
                      the finding, and the second table below is what they say.
``shared_tuple_index``  a fixed module-level tuple indexed by the low bits of
                      ``get_ident()``, with no dict machinery at all. It does
                      not help, which is how you know the dict is not the
                      problem: the container being shared is.
``contextvar_unset``  ``ContextVar.get()`` on a variable nothing has set,
                      reached through its module-level name. That NAME holds an
                      ordinary object, so the row is a shared-object load with
                      a ContextVar read behind it — which is not what it looks
                      like, and was read for a long time as the cost of a
                      ContextVar.
``contextvar_set``    the same read with a value set per thread.
``contextvar_pinned_unset`` and ``contextvar_pinned_set``
                      byte-for-byte those two reads where the ContextVar OBJECT
                      is pinned. A ContextVar caches the calling thread's answer
                      on itself, so ``get()`` was never the contended part; this
                      pair separates the name load from the variable and settles
                      what a ContextVar actually costs.

The next four rows are about a CLASS rather than a name, and they count SIX
operations each (the number a six-field serializer runs per row), so read them
against each other rather than against the per-read rows above:

``isinstance_false``  six ``isinstance(obj, dict)`` checks that answer False.
                      A False answer is not the exact-type fast path: it walks
                      ``type(obj).__mro__``, a tuple every thread shares.
``isinstance_false_pinned_mro``  the same six checks where the row's class went
                      through ``immortal.pin_class``.
``class_attr_fallthrough``  six reads of an attribute that lives on the class,
                      through an instance that never stored it — what a
                      non-slots dataclass's ``init=False`` defaults are.
``class_attr_fallthrough_pinned_mro``  the same six reads over a pinned class.

``classmethod_by_name_unpinned``  reaching a ``classmethod`` by name, without
                      calling it, off a class whose MRO is already pinned — so
                      the row is the WRAPPER and nothing else.
                      ``classmethod_by_name_pinned_descriptor`` is the same
                      reach where that wrapper went through
                      ``immortal.pin_descriptors``. This pair counts ONE
                      operation, not six, so read it against itself.

The last group is about an OBJECT — what a per-request path does to one it just
built, and what it does to one it shares:

``instance_attr_write_dict``  five names stored onto a fresh instance of a
                      shared class carrying an ordinary managed dictionary.
                      ``instance_attr_write_slots`` is the same class with the
                      five names declared as slots, and
                      ``instance_attr_write_slots_subclass`` reaches those
                      slots from a subclass that declares none — which is what
                      an application writes, and therefore the row that decides
                      whether declaring slots on a framework class is worth
                      anything.
``instance_attr_write_dict_preset``  the same five stores where the class's
                      constructor already stored every one of the names, so
                      the keys exist in the type's shared keys before the
                      measured stores run. Ten stores per operation rather
                      than five: read its SHAPE, not its height.
``instance_dict_materialize``  ``obj.__dict__`` on a fresh instance, and
                      nothing else. ``instance_dict_update`` is that plus the
                      fill; ``instance_dict_assign`` builds the mapping first
                      and gives it to the object instead.
``copy_shared_dict``  ``dict(TABLE)`` over a dict every thread shares, with
                      ``copy_pinned_dict`` the same over a PINNED one and
                      ``copy_owned_dict`` the same over one this thread holds.
                      The three together are the one question in this file the
                      immortal primitive does not answer.
``copy_shared_frozenset`` and ``copy_shared_tuple``
                      ``set(SOURCE)`` over a shared frozenset and over a shared
                      tuple of the same strings.

Read the table as an ORDER to reach for, not as a single winner. Per read,
across 8 threads, on this machine (2026-09-22, control 6.50x at 8 threads,
12.03x at 24; taken under other work, so read the RATIOS — the absolute rates
are roughly half what an idle host gives and every row is scaled alike):

    ``global_immortal``           95 M/s   7.68x
    ``contextvar_pinned_set``     93 M/s   6.75x
    ``contextvar_pinned_unset``   91 M/s  11.46x
    ``owned_attribute``           91 M/s   7.75x
    ``pinned_dict_get``           79 M/s  10.56x
    ``native_slot_get``           75 M/s   8.72x
    ``get_ident_call``            72 M/s  11.81x
    ``pinned_global_object``      63 M/s   8.33x
    ``native_flag_enter_exit``    53 M/s   6.93x
    ``owned_dict_hit``            26 M/s   7.70x
    ----- the cliff: everything below reads a SHARED, UNPINNED object -----
    ``contextvar_unset``          11 M/s   1.02x
    ``global_object``            7.1 M/s   0.45x
    ``ident_dict_hit``           4.7 M/s   0.95x
    ``unpinned_dict_get``        4.6 M/s   0.68x
    ``shared_tuple_index``       4.5 M/s   1.41x
    ``ident_dict_hit_bound``     4.4 M/s   1.23x
    ``contextvar_set``           3.9 M/s   0.66x
    ``ident_dict_miss``          3.1 M/s   0.37x

The key-type rows, one read each, from the same machine (2026-09-22, control
6.00x at 8 threads and 8.22x at 24; the rate is the 24-thread one):

    ``shared_dict_int_key_big_pinned``     96 M/s   11.08x
    ``shared_dict_str_key_pinned``        108 M/s    5.65x
    ``shared_dict_tuple_key_pinned``       93 M/s    6.19x
    ``shared_dict_int_key_small``         133 M/s    5.94x
    ----- the same tables, same reads, keys NOT pinned -----
    ``shared_dict_int_key_big``           9.5 M/s    0.64x
    ``shared_dict_tuple_key``             7.7 M/s    0.60x
    ``shared_dict_str_key``               8.2 M/s    0.46x

Read the pairs, not the list. A shared table's read scales or does not scale
according to whether the key it STORES is immortal, and the type of the key is
not the axis at all: the same table with the same values and the same probe
goes from 0.46x to 5.65x with string keys and from 0.60x to 6.19x with tuple
keys, on nothing but a pin. The lookup reference-counts the stored key on the
way to comparing it against the one it was handed, and that count is a write to
a line every thread shares.

``shared_dict_int_key_small`` is the exception that names the rule: it needs no
pin because CPython immortalises the small integers, and the large-integer row
beside it — same type, same table, same read — does not scale until it is
pinned. That pair is why "keyed by an int" is not a safe description of a
table and "keyed by an immortal object" is.

This reverses a conclusion an earlier bisection reached from a four-cornered
square that read a shared string-keyed dictionary at 86 per cent of control:
that square's probe happened to be the object the table stored, pinned, while
its tuple-keyed corner's key was not — so it measured the pin and reported the
type.

And the class rows, per SIX operations, from the same machine (2026-09-22,
control 5.25x at 8 threads and 6.42x at 24 — a busier host than the table
above, so compare each pair with its own twin and nothing else):

    ``class_attr_fallthrough_pinned_mro``   50.6 M/s   5.95x
    ``isinstance_false_pinned_mro``         22.5 M/s   5.27x
    ----- the same operation, over a class nobody pinned -----
    ``isinstance_false``                    0.77 M/s   0.19x
    ``class_attr_fallthrough``              0.40 M/s   0.08x

Twenty-nine times and a hundred and twenty-eight times, from one call at class
creation that no call site can see. That is the argument for pinning every
class whose instances a request builds or type-tests: what does not scale about
them is nothing the class declares, it is the type machinery every read of one
walks. Note that the pinned fall-through beats the unpinned one at ONE thread
as well (8.5 M/s against 4.7): the read hands back the class-dict value, so
pinning takes that value's reference count off the path along with the MRO's.

The descriptor pair is one operation, not six, and it is measured over classes
whose MRO is already pinned — so what is left in it is the descriptor alone
(2026-09-22, control 3.48x at 8 threads and 4.03x at 24, a heavily loaded
host; read the pair against itself, and note that the pinned row passes the
control because the control is what load does to a machine, not a ceiling):

    ``classmethod_by_name_pinned_descriptor``  91.3 M/s   5.83x
    ----- the same reach, descriptor left ordinary -----
    ``classmethod_by_name_unpinned``            3.7 M/s   0.23x

Reaching a ``classmethod`` by name — not calling it, which is what
``Model.from_record`` costs once per hydrated row — takes work AWAY from a
machine as threads are added while the descriptor is ordinary. Twenty-four
times, at twenty-four threads, and at ONE thread the pinned reach is faster
too: 4.2 per cent for a classmethod and 7.4 per cent for a staticmethod,
measured alternately in a single thread over nine passes each.

What the pin has to reach is BOTH halves. The reach hands back a bound method
built around the FUNCTION inside the wrapper, and building one takes a
reference on that function; a staticmethod's ``__get__`` hands back the
function itself. Pinning the ``classmethod`` OBJECT alone leaves the row where
it started — measured at 3.6 M/s and 0.26x, against 4.4 M/s and 0.26x for the
same class with nothing pinned — which is what ``pin_descriptors`` did until
the one-variable probe behind these rows separated the wrapper from what it
holds.

The two ContextVar pairs are the same read either side of the cliff, and they
are why this list was wrong about ContextVars for as long as it was. Pinning
the variable takes ``contextvar_set`` from 3.9 M/s at 0.66x to 93 M/s at 6.75x
across eight threads — 24x — and at twenty-four threads from 3.8 M/s to
130 M/s, 34x. Nothing about ``ContextVar.get`` changed: it caches the calling
thread's answer on the variable itself, so the lookup was already thread-local.
What changed is that the module-level NAME holding the variable stopped
carrying a reference count every thread shares. The ContextVar rows were
measuring the global, not the ContextVar.

The last group is about an OBJECT rather than a name or a class, and it is the
one place where pinning is not the answer. These rows count one operation each
except the five-store rows, which count five, so read them within the group
(2026-09-22, control 5.52x at 8 threads and 5.90x at 24):

    ``copy_owned_dict``                     52.7 M/s   5.96x
    ``copy_shared_tuple``                   42.5 M/s   5.99x
    ``instance_attr_write_dict``            45.2 M/s   6.31x
    ``instance_attr_write_slots``           44.5 M/s   5.98x
    ``instance_attr_write_slots_subclass``  43.9 M/s   6.22x
    ``instance_dict_assign``                32.4 M/s   5.85x
    ``instance_attr_write_dict_preset``     31.1 M/s   6.61x
    ----- the same work over a SHARED container, pinned or not -----
    ``instance_dict_update``               3.07 M/s   0.77x
    ``instance_dict_materialize``          6.62 M/s   0.73x
    ``copy_shared_frozenset``              5.46 M/s   0.68x
    ``copy_pinned_dict``                   5.09 M/s   0.66x
    ``copy_shared_dict``                   4.85 M/s   0.65x

Two findings, and the second is the one this file did not carry before.

**Storing an attribute onto a fresh instance of a shared class scales.** It was
suspected not to — the keys of a managed instance dictionary belong to the
TYPE, so the first store of a name is not the per-object write it reads as —
and the suspicion was wrong. Five stores onto a fresh object run at 6.31x with
an ordinary dict, 5.98x with ``__slots__``, and 6.22x through a base's slots
from a subclass that declares none, which is the shape an application's view
class has. ``instance_attr_write_dict_preset`` — a constructor that already
stored all five names — scales too and is simply slower, because it does ten
stores instead of five. No class needs to change shape for a write.

**Copying a container every thread shares does not scale, and pinning does not
help.** ``copy_shared_dict`` at 0.65x and ``copy_pinned_dict`` at 0.66x are the
same read either side of the pin and they are the same number: what contends is
the lock the copy takes on the source, not a reference count, and an immortal
object has a lock like any other. This is the one shape in this file the
immortal primitive does not answer. ``copy_owned_dict`` at 5.96x says the copy
itself is fine; ``copy_shared_frozenset`` at 0.68x says immutability is no
defence; ``copy_shared_tuple`` at 5.99x says a tuple is, because a tuple has no
lock. So where a class hands every instance its own copy of a fixed collection,
what it keeps should be a tuple.

``f(**TABLE)`` is a copy. So are ``dict(TABLE)``, ``{**TABLE}``,
``TABLE.copy()`` and ``set(FROZEN)``. And ``obj.__dict__`` on a fresh instance
is the same shape from the other side: ``instance_dict_materialize`` at 0.73x
is one attribute access, and what it does is build a dictionary against the
shared keys object the CLASS owns, taking a reference on it. Fill an ordinary
mapping and give it to the object — ``instance_dict_assign``, 5.85x — rather
than asking the object for one and filling that.

So the order:

1. State the thread already holds — a closure, a local, an entry looked up
   once at the top of the work.
2. A module-level name whose value is PINNED. The ``pinned_dict_get`` /
   ``unpinned_dict_get`` pair is the finding that reorders this list: the same
   settings-shaped read is 17x faster at 8 threads purely because the table is
   immortal. This is no longer a trick that works for a bool latch — it works
   for whole tables, which is what puts it above everything that reaches for
   state by name. A table is pinned WHOLE: the dictionary, its values and its
   KEYS. The ``shared_dict_*`` pairs are there because a table pinned only as
   far as its values reads exactly like a table pinned not at all.
3. A ``ContextVar``, when the state belongs to a REQUEST rather than a thread —
   **and the ContextVar object must be pinned**. It is the only shape that is
   correct when two requests share a thread, and pinned it is also among the
   fastest reads here rather than below the cliff. An unpinned module-level
   ContextVar is not a ContextVar problem, it is rule 2 unapplied.
4. A native thread slot (``_tls_get(SLOT)``), when the state genuinely belongs
   to the THREAD rather than to the request. It reads through nothing shared at
   all, and unlike the shapes below it needs no amortization to be worth it.
5. A ``get_ident()``-keyed table, only when the read is amortized over real
   work. Note what the pairs above prove about these: the container being a
   dict was never the problem, and neither was ``get_ident`` (72 M/s on its
   own, at 11.81x) — reaching a shared unpinned object by name was.

``tests/test_no_threading_local.py`` carries the same order with the numbers.

Usage:
    uv run python scripts/bench_per_thread_primitives_scaling.py --label next
    uv run python scripts/bench_per_thread_primitives_scaling.py --compare a b

Writes ``logs/per_thread_primitives_scaling_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import contextvars
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import get_ident

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.immortal import (  # noqa: E402
    immortal,
    immortalize_values,
    pin_class,
    pin_descriptors,
)
from hyperdjango.native import (  # noqa: E402
    _tls_flag_enter,
    _tls_flag_exit,
    _tls_get,
    _tls_set,
)
from hyperdjango.threadstate import thread_flag, thread_slot  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)


@dataclass(slots=True)
class _Owned:
    """An object one thread holds and nobody else touches."""

    value: int = 0


@dataclass(slots=True)
class _PinnedOwned:
    """``_Owned`` again, with the class pinned the way a Model now is.

    The pair ``isinstance_false`` / ``isinstance_false_pinned_mro`` differs in
    this declaration and nothing else.
    """

    value: int = 0


#: The values the two fall-through rows hand back. COMPUTED rather than written
#: as literals: a tuple of ints in module text is a code constant and already
#: immortal, which would quietly make the unpinned row measure the pinned one.
#: They are two objects for the same reason — pinning one class's constant must
#: not pin the other's.
_FALLTHROUGH_VALUE: tuple[int, ...] = tuple(range(3))
_PINNED_FALLTHROUGH_VALUE: tuple[int, ...] = tuple(range(3))


@dataclass
class _Fallthrough:
    """A row whose constant lives on the CLASS, not on the instance.

    Not slotted, and the field is ``init=False``, so the generated constructor
    emits no assignment for it at all and every read falls through to the class
    — exactly the shape ``Request`` carried for eleven of its fields.
    """

    constant: tuple[int, ...] = field(default=_FALLTHROUGH_VALUE, init=False)


@dataclass
class _PinnedFallthrough:
    """The same fall-through read over a pinned class."""

    constant: tuple[int, ...] = field(default=_PINNED_FALLTHROUGH_VALUE, init=False)


def _pin_type_only(cls: type) -> None:
    """Pin a class and its MRO, and nothing that lives in its body.

    This is the CLASS half of ``immortal.pin_class``, written out here on
    purpose so the descriptor pair below differs in exactly one thing: whether
    the ``classmethod`` object itself is immortal. Calling ``pin_class`` for
    the control arm would not leave that difference — ``pin_class`` reaches the
    descriptors, which is the fix the pair exists to price.
    """
    immortal(cls)
    immortal(cls.__mro__)
    for base in cls.__mro__:
        immortal(base)
        immortal(base.__mro__)


class _ClassmethodHost:
    """A class whose ``classmethod`` a request reaches by name.

    ``Model.from_record`` is the production shape, and it is reached once per
    hydrated ROW of every result set. The class and its MRO are pinned below,
    the way every class on a request path is; the descriptor in this body is
    left ordinary, which is the whole of what the pair measures.
    """

    @classmethod
    def build(cls, value: int) -> int:
        return value


class _PinnedDescriptorHost:
    """``_ClassmethodHost`` again, with the descriptor pinned as well."""

    @classmethod
    def build(cls, value: int) -> int:
        return value


_pin_type_only(_ClassmethodHost)
_pin_type_only(_PinnedDescriptorHost)
pin_descriptors(_PinnedDescriptorHost)


class _WriteDict:
    """A shared class whose instances carry an ordinary managed dictionary.

    The shape every per-request object has by default: a class every thread
    builds instances of, and five names stored onto each fresh instance after
    it is built. The keys of a managed instance dictionary belong to the TYPE,
    not to the object, which is what this row is here to price.
    """


class _WriteSlots:
    """``_WriteDict`` with the five names declared as slots.

    A slot is a fixed offset in the object's own storage reached through a
    descriptor on the class, so the store touches nothing the type owns.
    """

    # slots-required: the row under measurement IS the slot store; a
    # dataclass would add a generated constructor to a class that has no
    # fields to construct.
    __slots__ = ("action", "kwargs", "parent_lookup", "request", "request_map")


class _WriteSlotsSubclass(_WriteSlots):
    """What a user writes: a subclass of a slotted class, with no slots.

    It gets a managed dictionary back — the base's slots save it nothing — but
    the five names are DATA DESCRIPTORS found on the base, and a data
    descriptor wins over the instance dictionary on a store. This row says
    whether declaring slots on a framework base class is worth anything to the
    subclasses applications actually register, which is the only question that
    decides the fix.
    """


class _WriteDictPreset:
    """A dict-carrying class whose constructor already stored the five names.

    If the contention is the first store of a name the type has not seen in
    that position, then a written constructor that declares every attribute is
    a fix and no class has to change shape. This row is that hypothesis.
    """

    def __init__(self) -> None:
        self.request_map: object | None = None
        self.parent_lookup: object | None = None
        self.request: object | None = None
        self.kwargs: object | None = None
        self.action: object | None = None


class _UpdateTarget:
    """A model-shaped class hydrated by ``__dict__.update`` and nothing else.

    ``Model.from_record`` builds an instance without running ``__init__`` and
    hands the whole row to the instance dictionary in one C-level call. Whether
    that is the same defect as five separate stores is a question only a
    measurement answers.
    """


pin_class(_PinnedOwned)
pin_class(_PinnedFallthrough)
# Every class the four write rows use is pinned, because every class they
# stand for is: a view class is pinned at registration and a model class in its
# metaclass. Leaving them ordinary would measure the MRO walk a store makes
# looking for a data descriptor rather than the store itself.
pin_class(_WriteDict)
pin_class(_WriteSlots)
pin_class(_WriteSlotsSubclass)
pin_class(_WriteDictPreset)
pin_class(_UpdateTarget)

#: The four sources the copy rows read. Six entries each, the size of a small
#: registration table or a model's field-name set, and the strings are built
#: rather than written as literals so no two sources share one.
_SHARED_COPY_SOURCE: dict[str, int] = {"".join(["k", str(i)]): i for i in range(6)}
_PINNED_COPY_SOURCE: dict[str, int] = immortal(
    {"".join(["k", str(i)]): i for i in range(6)}
)
immortalize_values(_PINNED_COPY_SOURCE)
_SHARED_FROZEN_SOURCE: frozenset[str] = immortal(
    frozenset("".join(["f", str(i)]) for i in range(6))
)
_SHARED_TUPLE_SOURCE: tuple[str, ...] = immortal(
    tuple("".join(["t", str(i)]) for i in range(6))
)
for _member in _SHARED_FROZEN_SOURCE:
    immortal(_member)
for _member in _SHARED_TUPLE_SOURCE:
    immortal(_member)

_populated: dict[int, _Owned] = {}
_empty: dict[int, _Owned] = {}
_unset_var: contextvars.ContextVar[_Owned | None] = contextvars.ContextVar(
    "hyperdjango_bench_unset", default=None
)
_set_var: contextvars.ContextVar[_Owned | None] = contextvars.ContextVar(
    "hyperdjango_bench_set", default=None
)
# The same two variables, PINNED. A ContextVar caches the calling thread's
# answer on itself, so `get()` is already thread-local; what the unpinned rows
# measure is the load of the module-level NAME that reaches the variable, and
# that name holds an ordinary object whose reference count every thread shares.
# These two rows isolate the pin from the ContextVar: same bytecode, same
# lookup, the only difference being whether the variable is immortal.
_pinned_unset_var: contextvars.ContextVar[_Owned | None] = immortal(
    contextvars.ContextVar("hyperdjango_bench_pinned_unset", default=None)
)
_pinned_set_var: contextvars.ContextVar[_Owned | None] = immortal(
    contextvars.ContextVar("hyperdjango_bench_pinned_set", default=None)
)
_populated_get = _populated.get
_module_object: _Owned = _Owned()
_module_immortal: bool = True

# A fixed table published once and never mutated, indexed by the low bits of
# `get_ident()`. Reaching it is the same module-global load a dict costs; the
# difference under test is what the CONTAINER does when every thread reads it.
_SLOT_BITS = 10
_SLOT_MASK = (1 << _SLOT_BITS) - 1
_SLOT_TABLE: tuple[_Owned, ...] = tuple(_Owned() for _ in range(_SLOT_MASK + 1))

# The native per-thread primitives. One allocation each, at import, which is how
# a module that uses them allocates.
_NATIVE_SLOT: int = thread_slot("bench_per_thread_primitives.slot")
_NATIVE_FLAG: int = thread_flag("bench_per_thread_primitives.flag")

# A module-level object that is PINNED, against `_module_object` which is not.
# The pair is the whole argument for the immortal primitive: the same read, the
# same name, the only difference being whether the value is reference counted.
_module_pinned: _Owned = immortal(_Owned())

# A module-level dict pinned WITH its values, read by a key each thread owns a
# copy of. This is the exact shape of `get_setting`: one shared table, one
# string key, one value out. `ident_dict_hit` above is the same container
# unpinned, so the pair says what pinning a settings table is worth.
_PINNED_TABLE: dict[str, object] = immortal(
    {"APPEND_SLASH": True, "CACHE_KEY_PREFIX": "hyperdjango", "CACHE_VERSION": 1}
)
immortalize_values(_PINNED_TABLE)

# The SAME table, not pinned, so the pair isolates what pinning is worth from
# what reading a shared container costs. Without this control, a flat
# `pinned_dict_get` curve says nothing about the pin.
_UNPINNED_TABLE: dict[str, object] = {
    "APPEND_SLASH": True,
    "CACHE_KEY_PREFIX": "hyperdjango",
    "CACHE_VERSION": 1,
}


# The SAME shared, pinned table under four different key types. Every table
# holds the same number of entries and the same pinned values, and every row
# below reads it BY NAME with a key this thread built for itself — so the only
# thing that varies across the four is what the dictionary's keys ARE.
#
# The question they answer came out of the compiled-SQL cache, which is one
# dictionary every request thread reads on every query and which did not scale
# however much of it was pinned. CPython reads a dictionary whose keys are ALL
# strings through a specialised lookup that compares a cached hash and then
# identity or bytes; a table holding a key of any other type falls back to the
# general path, which calls rich comparison and reference-counts what it
# compares. On the free-threaded interpreter that reference count is a write to
# a cache line every thread shares.
#
# The two integer rows are separate because CPython immortalises small integers
# and nothing else: a key in the small-int range hands back an immortal object
# from the table's entry, and a large one does not, so a single "int key" row
# would report whichever of the two it happened to be built from.
_KEY_ENTRIES = 8


def _tuple_keys() -> list[tuple[int, str, bool]]:
    return [(i, f"field-{i}", i % 2 == 0) for i in range(_KEY_ENTRIES)]


def _str_keys() -> list[str]:
    return [f"{i}\x1ffield-{i}\x1f{i % 2 == 0}" for i in range(_KEY_ENTRIES)]


#: Large enough to be outside CPython's immortal small-integer range, so the
#: row measures an ordinary integer object rather than a latch.
_BIG_INT_BASE = 1 << 40

_SHARED_TUPLE_KEYED: dict[tuple[int, str, bool], str] = immortal(
    dict.fromkeys(_tuple_keys(), "template")
)
_SHARED_STR_KEYED: dict[str, str] = immortal(dict.fromkeys(_str_keys(), "template"))
_SHARED_SMALL_INT_KEYED: dict[int, str] = immortal(
    dict.fromkeys(range(_KEY_ENTRIES), "template")
)
_SHARED_BIG_INT_KEYED: dict[int, str] = immortal(
    dict.fromkeys(
        [_BIG_INT_BASE + i for i in range(_KEY_ENTRIES)],
        "template",
    )
)
for _keyed_table in (
    _SHARED_TUPLE_KEYED,
    _SHARED_STR_KEYED,
    _SHARED_SMALL_INT_KEYED,
    _SHARED_BIG_INT_KEYED,
):
    immortalize_values(_keyed_table)
del _keyed_table


def make_shared_dict_tuple_key(_index: int) -> Callable[[int], None]:
    """A shared pinned table read with a freshly built TUPLE key.

    The key is equal to one the table holds and is not the same object, which
    is the shape a cache lookup has: the caller builds the key that describes
    what it wants and the table already holds an equal one. Comparing them
    walks both tuples and reference-counts each member it touches.
    """
    key = _tuple_keys()[3]

    def work(_i: int) -> None:
        _SHARED_TUPLE_KEYED.get(key)

    return work


def make_shared_dict_str_key(_index: int) -> Callable[[int], None]:
    """The same read where the key is a STRING — byte for byte the same work."""
    key = _str_keys()[3]

    def work(_i: int) -> None:
        _SHARED_STR_KEYED.get(key)

    return work


def make_shared_dict_int_key_small(_index: int) -> Callable[[int], None]:
    """The same read with a SMALL integer key, which CPython immortalises."""
    key = 3

    def work(_i: int) -> None:
        _SHARED_SMALL_INT_KEYED.get(key)

    return work


def make_shared_dict_int_key_big(_index: int) -> Callable[[int], None]:
    """The same read with a LARGE integer key, which it does not.

    Against the small-integer row this says whether an integer-keyed table is a
    safe shape or whether it is safe only for the values that happen to be
    latched — which is not a property a cache keyed by an identity or a hash
    can rely on.
    """
    key = _BIG_INT_BASE + 3

    def work(_i: int) -> None:
        _SHARED_BIG_INT_KEYED.get(key)

    return work


#: The same four tables again with their KEYS pinned as well as their values.
#: A lookup that does not hit the identity fast path compares the key it was
#: given against the one the table stores, and whether that comparison touches
#: the stored key's reference count is the question these controls answer. A
#: table's keys are as much process-lifetime as its values, so pinning them is
#: available wherever pinning the table is.
_PINNED_TUPLE_KEYED: dict[tuple[int, str, bool], str] = immortal(
    dict.fromkeys(_tuple_keys(), "template")
)
_PINNED_STR_KEYED: dict[str, str] = immortal(dict.fromkeys(_str_keys(), "template"))
_PINNED_BIG_INT_KEYED: dict[int, str] = immortal(
    dict.fromkeys([_BIG_INT_BASE + i for i in range(_KEY_ENTRIES)], "template")
)
for _pinned_table in (_PINNED_TUPLE_KEYED, _PINNED_STR_KEYED, _PINNED_BIG_INT_KEYED):
    immortalize_values(_pinned_table)
    for _pinned_key in _pinned_table:
        immortal(_pinned_key)
del _pinned_table, _pinned_key


def make_shared_dict_tuple_key_pinned(_index: int) -> Callable[[int], None]:
    """``shared_dict_tuple_key`` where the stored keys are pinned too."""
    key = _tuple_keys()[3]

    def work(_i: int) -> None:
        _PINNED_TUPLE_KEYED.get(key)

    return work


def make_shared_dict_str_key_pinned(_index: int) -> Callable[[int], None]:
    """``shared_dict_str_key`` where the stored keys are pinned too."""
    key = _str_keys()[3]

    def work(_i: int) -> None:
        _PINNED_STR_KEYED.get(key)

    return work


def make_shared_dict_int_key_big_pinned(_index: int) -> Callable[[int], None]:
    """``shared_dict_int_key_big`` where the stored keys are pinned too."""
    key = _BIG_INT_BASE + 3

    def work(_i: int) -> None:
        _PINNED_BIG_INT_KEYED.get(key)

    return work


def make_owned_dict_hit(_index: int) -> Callable[[int], None]:
    """The same ``get_ident()`` lookup in a dict NO other thread reads.

    Separates the cost of the lookup from the cost of sharing the container.
    """
    owned: dict[int, _Owned] = {get_ident(): _Owned()}
    lookup = owned.get

    def work(_i: int) -> None:
        lookup(get_ident())

    return work


def make_shared_tuple_index(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _SLOT_TABLE[get_ident() & _SLOT_MASK].value  # noqa: B018 — the measurement

    return work


def make_global_immortal(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        if _module_immortal:
            return

    return work


def make_global_object(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        if _module_object:
            return

    return work


def make_get_ident_call(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        get_ident()

    return work


def make_ident_dict_hit(_index: int) -> Callable[[int], None]:
    _populated[get_ident()] = _Owned()

    def work(_i: int) -> None:
        _populated.get(get_ident())

    return work


def make_ident_dict_miss(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _empty.get(get_ident())

    return work


def make_ident_dict_hit_bound(_index: int) -> Callable[[int], None]:
    """The same hit through a module-level BOUND ``.get``.

    Reaching the table costs a module-global load either way; this shape pays
    it once instead of also loading the method off the dict.
    """
    _populated[get_ident()] = _Owned()

    def work(_i: int) -> None:
        _populated_get(get_ident())

    return work


def make_contextvar_unset(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _unset_var.get()

    return work


def make_contextvar_set(_index: int) -> Callable[[int], None]:
    _set_var.set(_Owned())

    def work(_i: int) -> None:
        _set_var.get()

    return work


def make_contextvar_pinned_unset(_index: int) -> Callable[[int], None]:
    """``contextvar_unset`` over a variable that is PINNED.

    The control that says what the unpinned pair was actually measuring. Same
    read, same empty variable; the module-level name now holds an immortal
    object, so the load carries no reference count.
    """

    def work(_i: int) -> None:
        _pinned_unset_var.get()

    return work


def make_contextvar_pinned_set(_index: int) -> Callable[[int], None]:
    """``contextvar_set`` over a variable that is PINNED.

    Each thread sets its own value, so the object handed back is not shared and
    what remains on the path is the name load and the variable's own per-thread
    cache hit.
    """
    _pinned_set_var.set(_Owned())

    def work(_i: int) -> None:
        _pinned_set_var.get()

    return work


def make_owned_attribute(_index: int) -> Callable[[int], None]:
    owned = _Owned()

    def work(_i: int) -> None:
        owned.value  # noqa: B018 — reading it IS the measurement

    return work


def make_native_slot_get(_index: int) -> Callable[[int], None]:
    """``_tls_get(SLOT)`` — the native thread slot's hot read.

    The thread's object is set once, here, the way a real consumer sets it, and
    the measurement is the READ: one C call into this thread's own storage.
    """
    _tls_set(_NATIVE_SLOT, _Owned())
    read = _tls_get
    slot = _NATIVE_SLOT

    def work(_i: int) -> None:
        read(slot)

    return work


def make_native_flag_enter_exit(_index: int) -> Callable[[int], None]:
    """One take-and-release of a native per-thread flag.

    Two C calls per operation rather than one, because a guard is never taken
    without being released and measuring half of it would flatter it.
    """
    enter = _tls_flag_enter
    exit_ = _tls_flag_exit
    flag = _NATIVE_FLAG

    def work(_i: int) -> None:
        enter(flag)
        exit_(flag)

    return work


def make_pinned_global_object(_index: int) -> Callable[[int], None]:
    """The same read as ``global_object`` where the value is PINNED.

    Identical bytecode to ``global_object``; the only difference is whether the
    value carries a reference count every thread shares.
    """

    def work(_i: int) -> None:
        if _module_pinned:
            return

    return work


def make_pinned_dict_get(_index: int) -> Callable[[int], None]:
    """``get`` on a PINNED module table, reached through its module global.

    This is the shape ``get_setting`` has and the reason the row exists: the
    table is reached by name on every call, because a settings read cannot hold
    a bound method from a previous request. The key is this thread's own copy
    of the string, so the table, the ``get`` it is reached through and the value
    it returns are the only shared objects on the path.

    ``unpinned_dict_get`` is byte-for-byte the same read over a table that is
    not pinned, and the pair is what says whether pinning is worth anything on
    this shape. Reaching the table through a per-thread bound ``get`` instead —
    as ``owned_dict_hit`` does — hides the whole question: both curves then
    scale, because the per-call load of the shared name is gone.
    """
    key = "".join(["A", "PPEND_SLASH"])

    def work(_i: int) -> None:
        _PINNED_TABLE.get(key)

    return work


def make_unpinned_dict_get(_index: int) -> Callable[[int], None]:
    """The control for ``pinned_dict_get``: identical, over an unpinned table."""
    key = "".join(["A", "PPEND_SLASH"])

    def work(_i: int) -> None:
        _UNPINNED_TABLE.get(key)

    return work


def make_isinstance_false(_index: int) -> Callable[[int], None]:
    """Six ``isinstance(obj, dict)`` checks that answer False.

    The shape every serializer getter runs before it reads a field, and the
    reason this pair is here: a False answer is NOT the exact-type fast path.
    It walks ``type(obj).__mro__`` — one tuple, owned by a class every thread
    shares, read once per check. Nothing on this path is a container the caller
    declared, which is why the cost was invisible for as long as it was.
    """
    obj = _Owned()

    def work(_i: int) -> None:
        for _ in range(6):
            isinstance(obj, dict)

    return work


def make_isinstance_false_pinned_mro(_index: int) -> Callable[[int], None]:
    """The same six False checks over a class ``pin_class`` has pinned.

    Byte-for-byte the same bytecode; the only difference is that the tuple the
    walk reads is immortal. The gap is what a pin at class creation buys, and
    it belongs to the ROW's class rather than to anything near the code that
    asks the question.
    """
    obj = _PinnedOwned()

    def work(_i: int) -> None:
        for _ in range(6):
            isinstance(obj, dict)

    return work


def make_class_attr_fallthrough(_index: int) -> Callable[[int], None]:
    """Six reads of an attribute that lives on the CLASS, through an instance.

    What a non-slots dataclass's ``init=False`` defaults are: the generated
    constructor never stores them, so every read misses the instance dict,
    walks to the class, and hands back the class's own object — a shared
    reference count per read, on a value that never changes.
    """
    obj = _Fallthrough()

    def work(_i: int) -> None:
        for _ in range(6):
            obj.constant  # noqa: B018 — reading it IS the measurement

    return work


def make_class_attr_fallthrough_pinned_mro(_index: int) -> Callable[[int], None]:
    """The same six fall-through reads over a pinned class.

    Pinned means the ``__mro__`` the miss walks AND the class-dict value the
    read returns. What is left after it is the fall-through itself, which no
    pin removes: the answer to that one is to store the value on the instance,
    which is what a written constructor does.
    """
    obj = _PinnedFallthrough()

    def work(_i: int) -> None:
        for _ in range(6):
            obj.constant  # noqa: B018 — reading it IS the measurement

    return work


def make_classmethod_by_name_unpinned(_index: int) -> Callable[[int], None]:
    """Reach a ``classmethod`` by name — without calling it — off a pinned class.

    The class and its MRO are immortal, so nothing this row measures is the
    type machinery the four rows above price. What is left is the wrapper: a
    ``classmethod`` object is an ORDINARY object, and the deferred reference
    counting a plain function gets on this interpreter stops at the wrapper
    around it. Finding it in the class dictionary takes a reference on it, and
    that reference is a write to one cache line from every thread that hydrates
    a row.

    The class is bound as a local so the module-global load is not in the loop
    — the subject is the attribute, not the name in front of it.
    """
    host = _ClassmethodHost

    def work(_i: int) -> None:
        host.build  # noqa: B018 — reaching it IS the measurement

    return work


def make_classmethod_by_name_pinned_descriptor(_index: int) -> Callable[[int], None]:
    """The same reach where ``pin_descriptors`` has pinned the wrapper.

    Byte for byte the same bytecode over a class pinned the same way. The only
    difference is one ``_immortalize`` call at import over the ``classmethod``
    object, which is what ``immortal.pin_class`` now does for every class a
    request path pins.
    """
    host = _PinnedDescriptorHost

    def work(_i: int) -> None:
        host.build  # noqa: B018 — reaching it IS the measurement

    return work


def make_copy_shared_dict(_index: int) -> Callable[[int], None]:
    """``dict(TABLE)`` where the table is one object every thread shares.

    Copying a container is not reading one. A read hands back what is there; a
    copy walks the source, and on this build walking a shared dict takes that
    dict's own lock, so every thread copying the same dict queues behind the
    same mutex. Pinning cannot help — an immortal object still has a lock — so
    this pair is the one shape in this file that the immortal primitive does
    not answer. ``f(**TABLE)`` is a copy, and so is ``dict(TABLE)``,
    ``{**TABLE}`` and ``TABLE.copy()``.
    """
    table = _SHARED_COPY_SOURCE

    def work(_i: int) -> None:
        dict(table)

    return work


def make_copy_pinned_dict(_index: int) -> Callable[[int], None]:
    """The same copy over a PINNED shared dict — the control for the pin."""
    table = _PINNED_COPY_SOURCE

    def work(_i: int) -> None:
        dict(table)

    return work


def make_copy_owned_dict(_index: int) -> Callable[[int], None]:
    """The same copy over a dict this thread alone holds."""
    table = {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6}

    def work(_i: int) -> None:
        dict(table)

    return work


def make_copy_shared_frozenset(_index: int) -> Callable[[int], None]:
    """``set(FROZEN)`` where the frozenset is shared — the same shape again.

    A frozenset cannot change, which makes it easy to read as free to copy. It
    is not: the copy takes the source's lock exactly the way a dict's does, and
    ``Model.from_record`` built one of these per hydrated row out of a class
    attribute.
    """
    source = _SHARED_FROZEN_SOURCE

    def work(_i: int) -> None:
        set(source)

    return work


def make_copy_shared_tuple(_index: int) -> Callable[[int], None]:
    """``set(TUPLE)`` over a shared tuple of the same strings.

    The answer to the row above, and the reason it is here: a tuple has no
    lock, so building a set out of a shared one is per-thread work. Where a
    class needs to hand every instance its own copy of a fixed collection, the
    thing it keeps should be a tuple.
    """
    source = _SHARED_TUPLE_SOURCE

    def work(_i: int) -> None:
        set(source)

    return work


def make_instance_attr_write_dict(_index: int) -> Callable[[int], None]:
    """Five names stored onto a fresh instance of a shared dict-carrying class.

    Every value written is one this thread built, so nothing shared is
    increfed by the store and what the row measures is the store. The instance
    is fresh on every operation because that is the shape under test: a
    per-request object built and then written to.
    """
    cls = _WriteDict
    a, b, c, d, e = _Owned(), _Owned(), _Owned(), _Owned(), _Owned()

    def work(_i: int) -> None:
        obj = cls()
        obj.request_map = a
        obj.parent_lookup = b
        obj.request = c
        obj.kwargs = d
        obj.action = e

    return work


def make_instance_attr_write_slots(_index: int) -> Callable[[int], None]:
    """The same five stores where the class declares the names as slots."""
    cls = _WriteSlots
    a, b, c, d, e = _Owned(), _Owned(), _Owned(), _Owned(), _Owned()

    def work(_i: int) -> None:
        obj = cls()
        obj.request_map = a
        obj.parent_lookup = b
        obj.request = c
        obj.kwargs = d
        obj.action = e

    return work


def make_instance_attr_write_slots_subclass(_index: int) -> Callable[[int], None]:
    """The same five stores through a subclass that declares no slots.

    An application's view class. The instance has a dictionary again, so this
    row says whether the descriptors on the base still carry the store — and
    therefore whether declaring slots on a framework class reaches the classes
    applications register, or only the one nobody instantiates.
    """
    cls = _WriteSlotsSubclass
    a, b, c, d, e = _Owned(), _Owned(), _Owned(), _Owned(), _Owned()

    def work(_i: int) -> None:
        obj = cls()
        obj.request_map = a
        obj.parent_lookup = b
        obj.request = c
        obj.kwargs = d
        obj.action = e

    return work


def make_instance_attr_write_dict_preset(_index: int) -> Callable[[int], None]:
    """The same five stores where the constructor already stored every name.

    Ten stores per operation rather than five, so it is slower than its
    neighbours by construction; the row is about the SHAPE of the curve, not
    its height. If declaring every attribute in a written constructor were
    enough, this one would scale.
    """
    cls = _WriteDictPreset
    a, b, c, d, e = _Owned(), _Owned(), _Owned(), _Owned(), _Owned()

    def work(_i: int) -> None:
        obj = cls()
        obj.request_map = a
        obj.parent_lookup = b
        obj.request = c
        obj.kwargs = d
        obj.action = e

    return work


def make_instance_dict_materialize(_index: int) -> Callable[[int], None]:
    """``obj.__dict__`` on a fresh instance, and nothing else.

    Asking a managed-dict object for its ``__dict__`` MATERIALISES one: the
    object stops carrying its values inline against the type's shared keys and
    starts carrying a real dictionary, and building that dictionary takes a
    reference on the keys object the TYPE owns. That reference count is one
    word shared by every thread holding an instance of the class, so the
    materialisation contends even though the object is a fresh one this thread
    just built and the dictionary it gets is private to it.

    Against ``instance_attr_write_dict``, which stores five names onto the same
    kind of fresh object and never materialises, this row is the whole cost.
    """
    cls = _UpdateTarget

    def work(_i: int) -> None:
        cls().__dict__  # noqa: B018 — asking for it IS the measurement

    return work


def make_instance_dict_assign(_index: int) -> Callable[[int], None]:
    """Build the dictionary first, then give it to the object.

    The answer to the row above and the shape a bulk hydration wants: the
    mapping is filled while it is still this thread's own ordinary dict, and
    assigning it REPLACES whatever the object had rather than growing a
    dictionary out of the type's shared keys.
    """
    cls = _UpdateTarget
    row: dict[str, _Owned] = {
        "request_map": _Owned(),
        "parent_lookup": _Owned(),
        "request": _Owned(),
        "kwargs": _Owned(),
        "action": _Owned(),
    }

    def work(_i: int) -> None:
        obj = cls()
        obj.__dict__ = dict(row)

    return work


def make_instance_dict_update(_index: int) -> Callable[[int], None]:
    """``obj.__dict__.update(row)`` — how ``Model.from_record`` hydrates.

    The row this thread hands over is its own, built once here, so the update
    increfs nothing shared. What is left is the materialisation of the instance
    dictionary and the five insertions into it.
    """
    cls = _UpdateTarget
    row: dict[str, _Owned] = {
        "request_map": _Owned(),
        "parent_lookup": _Owned(),
        "request": _Owned(),
        "kwargs": _Owned(),
        "action": _Owned(),
    }

    def work(_i: int) -> None:
        cls().__dict__.update(row)

    return work


_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("owned_attribute", make_owned_attribute),
    ("global_immortal", make_global_immortal),
    ("pinned_global_object", make_pinned_global_object),
    ("native_slot_get", make_native_slot_get),
    ("native_flag_enter_exit", make_native_flag_enter_exit),
    ("pinned_dict_get", make_pinned_dict_get),
    ("unpinned_dict_get", make_unpinned_dict_get),
    ("global_object", make_global_object),
    ("get_ident_call", make_get_ident_call),
    ("ident_dict_hit", make_ident_dict_hit),
    ("ident_dict_miss", make_ident_dict_miss),
    ("ident_dict_hit_bound", make_ident_dict_hit_bound),
    ("owned_dict_hit", make_owned_dict_hit),
    ("shared_dict_tuple_key", make_shared_dict_tuple_key),
    ("shared_dict_str_key", make_shared_dict_str_key),
    ("shared_dict_int_key_small", make_shared_dict_int_key_small),
    ("shared_dict_int_key_big", make_shared_dict_int_key_big),
    ("shared_dict_tuple_key_pinned", make_shared_dict_tuple_key_pinned),
    ("shared_dict_str_key_pinned", make_shared_dict_str_key_pinned),
    ("shared_dict_int_key_big_pinned", make_shared_dict_int_key_big_pinned),
    ("shared_tuple_index", make_shared_tuple_index),
    ("contextvar_unset", make_contextvar_unset),
    ("contextvar_set", make_contextvar_set),
    ("contextvar_pinned_unset", make_contextvar_pinned_unset),
    ("contextvar_pinned_set", make_contextvar_pinned_set),
    ("isinstance_false", make_isinstance_false),
    ("isinstance_false_pinned_mro", make_isinstance_false_pinned_mro),
    ("class_attr_fallthrough", make_class_attr_fallthrough),
    ("class_attr_fallthrough_pinned_mro", make_class_attr_fallthrough_pinned_mro),
    ("classmethod_by_name_unpinned", make_classmethod_by_name_unpinned),
    (
        "classmethod_by_name_pinned_descriptor",
        make_classmethod_by_name_pinned_descriptor,
    ),
    ("copy_shared_dict", make_copy_shared_dict),
    ("copy_pinned_dict", make_copy_pinned_dict),
    ("copy_owned_dict", make_copy_owned_dict),
    ("copy_shared_frozenset", make_copy_shared_frozenset),
    ("copy_shared_tuple", make_copy_shared_tuple),
    ("instance_attr_write_dict", make_instance_attr_write_dict),
    ("instance_attr_write_dict_preset", make_instance_attr_write_dict_preset),
    ("instance_attr_write_slots", make_instance_attr_write_slots),
    ("instance_attr_write_slots_subclass", make_instance_attr_write_slots_subclass),
    ("instance_dict_materialize", make_instance_dict_materialize),
    ("instance_dict_update", make_instance_dict_update),
    ("instance_dict_assign", make_instance_dict_assign),
)


@dataclass(frozen=True, slots=True)
class SubjectCurve:
    subject: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[SubjectCurve, ...]


def _curve(name: str, result: ScalingResult) -> SubjectCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return SubjectCurve(
        subject=name,
        ops_per_sec=ops,
        ns_per_op={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float, repeats: int) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(
            name, measure_scaling(make, THREADS, seconds, label=name, repeats=repeats)
        )
        for name, make in _SUBJECTS
    )
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"per-thread primitives — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.subject}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>14,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>8,.0f} ns/op  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads(
        (LOGS / f"per_thread_primitives_scaling_{label}.json").read_text()
    )


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"per-thread primitives — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['subject']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>14,.0f} → {ob:>14,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help=(
            "alternating passes per point, median taken. Raise it when a "
            "comparison has to resolve below the run-to-run band."
        ),
    )
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds, args.repeats)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"per_thread_primitives_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
