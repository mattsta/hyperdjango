"""Process-lifetime objects are immortal.

An *immortal* object is one the interpreter never reference-counts and never
frees. That is not a memory optimisation — it is a CONCURRENCY one, and on this
platform it is the difference between a path that scales and one that does not.

Why
---
On free-threaded 3.14 every ordinary reference to a shared object writes a
reference count that every thread shares. A module-level settings table, a
route table, a serializer plan: each read of one is a contended atomic, and
twenty-four threads reading it do not go twenty-four times faster. The
platform's own primitives benchmark
(``scripts/bench_per_thread_primitives_scaling.py``) measures both shapes side
by side on this machine — reading a module-level name whose value is immortal
runs at roughly 190 M ops/sec and speeds up 5.66x across twenty-four threads,
while the identical read of an ordinary object runs at 3.5 M ops/sec and
*loses* throughput as threads are added (0.12x). The scaling ledger's whole
deep-dive queue sits under that number.

Pinning the objects that live for the process removes their reference counts
from every read, permanently, for one call at import time.

The four rules
--------------
1. **Only what lives for the process may be pinned.** Settings tables and the
   values they hold, route tables and their route records, serializer plans,
   lookup/field/adapter registries, thread-slot records, status-string caches —
   things created once while the application is being built and read until the
   process exits.
2. **Never a per-request object, never an entry a bounded cache may evict, and
   never an object that owns a connection, file, socket or thread.** Immortal
   means never freed: a pinned request, a pinned cache entry, or a pinned
   object whose ``__del__`` closes a socket is a leak that grows with traffic,
   or a resource that is never released, and there is no un-pin.
3. **Mutating an immortal container stays legal.** A pinned dict can still be
   written to. The values written LATER are ordinary objects and cost what
   ordinary objects cost — so every population path that wants the benefit
   immortalizes what it stores, which is what :func:`immortalize_values` is
   for.
4. **Test override patterns are unchanged.** ``patch.dict(DEFAULTS, ...)`` and
   ``testkit.override_setting`` write ordinary objects into a pinned table and
   read back exactly what they wrote; the table itself being pinned changes
   nothing a test can observe except the cost of reading it.

What pinning actually does to an object
---------------------------------------
``_Py_SetImmortal`` UNTRACKS a GC-tracked object before pinning it (verified
against CPython 3.14.7 — see the header of ``zig/src/lifetime.zig`` for the
source and the collector's own handling). Two observable consequences:
``gc.is_tracked(obj)`` answers False afterwards and ``gc.get_objects()`` stops
listing it. Neither is a hazard — an untracked object is a GC root, so
everything it references keeps its external-reference contribution and is never
collected while the pinned object holds it — but code that introspects the
collector will see the difference, so it is stated here rather than discovered.
"""

from __future__ import annotations

import _asyncio
import dataclasses
import datetime
import decimal
import enum
import fractions
import io
import re
import types
import zlib
from collections.abc import Callable

from hyperdjango import enums
from hyperdjango.native import _immortalize, _is_immortal

__all__ = [
    "PinBudget",
    "ProcessSlot",
    "MAX_PIN_DEPTH",
    "bind",
    "immortal",
    "immortalize_values",
    "is_immortal",
    "object_setattr",
    "pin_class",
    "pin_closure",
    "pin_constants",
    "pin_descriptors",
    "pin_dataclass_fields",
    "pin_frozen_value",
]

#: How deep the tuple/frozenset walk will go before refusing. Nothing this
#: module is pointed at is request-derived — a pinned table is named in module
#: text — but a constant nested past this depth is far more likely to be a
#: mistake about what is being pinned than a real declaration, and refusing
#: with a message that names the ceiling beats a ``RecursionError`` raised in
#: the middle of an import.
MAX_PIN_DEPTH: int = 32

#: ``object.__setattr__``, bound once and pinned, for a store that CANNOT be
#: made by an assignment statement: the written constructor of a **frozen**
#: dataclass, and the store at the end of the override an assignment would
#: otherwise re-enter.
#:
#: A frozen class cannot assign to itself — that is the whole point of frozen —
#: so its constructor has to write through ``object.__setattr__``, and the
#: generated one reaches that name through a closure cell, once PER FIELD. A
#: written constructor reads this name instead: a module-level global whose
#: value is immortal, which on this interpreter is the cheapest read there is.
#: Same object, same call, no shared cell and no reference count.
#:
#: **That is the whole of what it is for. It is not a general fast path for
#: storing an attribute.** Reading this name costs nothing; CALLING what it
#: holds is a Python-level call of a wrapper descriptor, and no amount of
#: pinning turns that into the store the interpreter would have made. The same
#: field stored onto the same instance measured 8 % of the machine's control
#: called as ``object.__setattr__(instance, name, value)`` and 98 % written
#: ``instance.field = value`` on a class whose ``__setattr__`` is object's —
#: which, since the attribute-write audit, is every class that guards nothing.
#: So reach for this only where no assignment statement would do: a frozen
#: class, a record built once per process and never per request, or the inside
#: of the very override an assignment would enter.
#:
#: The ORM's three hydration constructors used to end in
#: ``object_setattr(instance, "__dict__", d)`` and now end in
#: ``instance.__dict__ = d``, keeping the call only for a model that guards
#: assignment and would refuse or revalidate the plain store.
#: ``scripts/bench_hydration_store_bisect.py`` prices both, and
#: ``scripts/test_hydration_store_shape.py`` holds the list of every module
#: that may still call this name, with what the calls in it are.
#:
#: It is bound here rather than in each module that needs it so the mechanism
#: is documented once and the modules that use it read as a list.
object_setattr = _immortalize(object.__setattr__)


# `obj` is genuinely any Python object: which objects may be pinned is a
# question about LIFETIME (rule 1 above), not about type, and a type bound here
# would be a fiction. This is the one module where `object` is the true
# annotation rather than a missing one.
def immortal[T](obj: T) -> T:
    """Pin ``obj`` for the life of the process and return it.

    Idempotent — pinning an already-pinned object costs one atomic load. Written
    to be used inline at the point a process-lifetime object is created::

        _ROUTE_TABLE: dict[str, Route] = immortal({})

    Read the four rules in this module's docstring before adding a call.
    """
    return _immortalize(obj)


def pin_closure[F: types.FunctionType](fn: F) -> F:
    """Pin a function built once and called from every thread, with its cells.

    A closure reads what it closed over through cell objects, and every call
    copies each cell into its frame: a reference taken on an object all the
    calling threads share. Pinning what a cell HOLDS does not touch that; the
    cell itself has to be pinned. A closure over one bound value called from
    twenty-four threads reads 0.21x with its cells ordinary and 6.63x with
    them pinned, the fastest shape there is for a bound call on 3.15
    (``bind`` below holds the measurement against the others).

    The cells' contents are pinned by :func:`_pin_recursive`'s rules (tuples
    and frozensets walked, mutable containers pinned and not walked), so the
    lifetime rule is the caller's, as for :func:`immortal`: a closure built
    per class or per process, never per request.
    """
    for cell in fn.__closure__ or ():
        _immortalize(cell)
        _pin_recursive(cell.cell_contents)
    return _immortalize(fn)


def bind[R](func: Callable[..., R], *bound: object) -> Callable[[object], R]:
    """``func`` with ``bound`` in front, called with one more argument, pinned.

    The shape for a callable built once (per class, per field, per model) and
    called per value from every thread (``functools.partial`` is forbidden in
    our code — docs/performance-ramp.md rule 18). Measured on 3.15 at
    twenty-four threads: a closure with pinned cells 6.63x, a pinned slotted
    instance's ``__call__`` 6.81x but a third slower per call, a method on a
    pinned spec 6.19x.

    One to three bound arguments, each spelled as its own closure so a call
    builds no argument tuple.
    """
    match bound:
        case (first,):

            def call_one(value: object) -> R:
                return func(first, value)

            return pin_closure(call_one)
        case (first, second):

            def call_two(value: object) -> R:
                return func(first, second, value)

            return pin_closure(call_two)
        case (first, second, third):

            def call_three(value: object) -> R:
                return func(first, second, third, value)

            return pin_closure(call_three)
        case _:
            raise TypeError(
                f"bind takes one to three bound arguments, got {len(bound)}: "
                f"each arity is its own closure so a call builds no tuple"
            )


def is_immortal(obj: object) -> bool:
    """Whether ``obj`` is immortal.

    True for anything this module pinned, and also for the interpreter's own
    permanent objects — ``None``, ``True``, ``False``, small integers, interned
    strings, every type object — which are immortal before any of our code
    runs. A gate asserting that a table was pinned should therefore assert on
    the table, not on a small int it happens to hold.
    """
    return _is_immortal(obj)


def immortalize_values(mapping: dict[str, object] | frozendict[str, object]) -> None:
    """Pin every value in ``mapping`` (and the members of tuples/frozensets).

    The mapping itself is NOT pinned — pin it where it is created, with
    :func:`immortal` or :func:`pin_constants`. This pins what it holds, which
    is the half that matters for a table whose values are what a request reads.

    The recursion is deliberately asymmetric and the asymmetry is the whole
    design:

    * A ``tuple`` or ``frozenset`` value is immutable, so its members were
      fixed when the table was built and are process-lifetime exactly when the
      table is. They are pinned, recursively.
    * A ``dict`` or ``list`` value is NOT recursed into. Its contents can be
      replaced after this call — that is what makes it a mutable container —
      and something added later may well be per-request. Pinning today's
      contents would be pinning a snapshot and calling it a guarantee. A caller
      that knows a nested dict is itself a process-lifetime table calls this
      again for that dict, which is a visible decision at a call site rather
      than an invisible one in a walk.

    Raises:
        ValueError: a tuple/frozenset nested deeper than :data:`MAX_PIN_DEPTH`.
    """
    for value in mapping.values():
        _pin_recursive(value)


def pin_constants(namespace: dict[str, object], names: tuple[str, ...]) -> None:
    """Pin the module globals ``names`` in ``namespace``, and what they hold.

    The spelling for a module that wants its own process-lifetime tables
    pinned, at the bottom of the module, where the names read as the list they
    are::

        pin_constants(globals(), ("DEFAULTS", "_SETTING_MISSING", "_SENTINELS"))

    Each named object is pinned; a ``dict`` among them additionally has its
    values pinned by :func:`immortalize_values`, and a ``tuple`` or
    ``frozenset`` has its members pinned recursively — the same rules, and the
    same refusal to recurse into mutable containers, as that function.

    Rebinding one of these names afterwards is legal and leaves the OLD object
    pinned; the new one is ordinary until something pins it. That is the
    intended behaviour for a table a test replaces wholesale.

    Raises:
        KeyError: a name that is not in ``namespace``. A typo'd constant name
            would otherwise pin nothing and cost nothing and look exactly like
            success.
    """
    for name in names:
        if name not in namespace:
            raise KeyError(
                f"pin_constants: {name!r} is not defined in this namespace. "
                f"Pin names that exist — a name that does not pins nothing, "
                f"silently, and reads as if it had worked."
            )
        value = namespace[name]
        _pin_recursive(value)
        # A named dict is a table the module declared process-lifetime by
        # naming it here, so its values are pinned too — one level, the same
        # way immortalize_values does it. The recursive walk below stops at
        # mutable containers on purpose (a nested dict reached by chance is
        # not a declaration); a dict named at the call site is one.
        if isinstance(value, dict):
            immortalize_values(value)


def pin_class(cls: type) -> None:
    """Pin a class whose instances are built or type-tested on a request path.

    Three things are pinned, and each one is a read a request makes:

    * **the class itself.** Reading a class by name to instantiate it is
      normally free — the interpreter defers a type's reference count — but a
      reference STORED in another object is a real one, and
      ``Cls.classmethod(...)`` stores the class in the bound method it builds.
    * **``cls.__mro__``, and every class in it (with its own ``__mro__``).**
      This is the expensive one and it is entirely invisible at the call site:
      ``isinstance(x, C)`` that answers **False** does not take the exact-type
      fast path — it walks ``type(x).__mro__``, one shared tuple, per check.
      Six such checks (what one six-field serializer runs per row) measure
      0.59 M/s and 0.15x across twenty-four threads unpinned, and 29.4 M/s at
      7.00x with that one tuple pinned — fifty times, from a pin at class
      creation. ``scripts/bench_per_thread_primitives_scaling.py`` carries the
      pair as ``isinstance_false`` / ``isinstance_false_pinned_mro``.
    * **the process-lifetime constants in the class dict** — tuples,
      frozensets, dicts of constants, and the strings and numbers a class body
      declares. An instance attribute read that finds nothing on the instance
      falls through to the class, and that read carries the class dict's
      value's reference count.

    * **the classmethods, staticmethods and properties in the MRO**, and the
      callables inside them — :func:`pin_descriptors` does this half, and its
      docstring carries the measurement. Reaching one of those by name is a
      request-path read like any other, and it was the last one left ordinary.

    What is deliberately NOT pinned: a plain function in the class body (a
    method reached through an instance is deferred-reference-counted on 3.14t
    and is not the residue), a ``functools.cached_property``, and a slot member
    descriptor (slot members measured 5.7–6.4x unpinned).

    The lifetime rule (this module's rule 1) is the caller's to satisfy: pass a
    class that lives for the process. Every class statement executed at import
    is one; a class built per request is not, and pinning one leaks a type and
    its MRO per request.

    Idempotent, and cheap enough to call from a metaclass: one atomic store per
    object reached, on a set fixed when the class statement finished.
    """
    _immortalize(cls)
    mro = cls.__mro__
    _immortalize(mro)
    for base in mro:
        _immortalize(base)
        # A base answers `isinstance` walks of its own, and a subclass reached
        # through it reads the base's MRO rather than this one's.
        _immortalize(base.__mro__)
    for value in cls.__dict__.values():
        if isinstance(value, (tuple, frozenset, frozendict)):
            _pin_recursive(value)
        elif isinstance(value, dict):
            # A table declared in a class body — a converter map, a compute
            # cache, a field index. Pinned one level, the same way a named
            # module table is: what is written LATER is ordinary, because
            # later is where a per-request value could arrive.
            _immortalize(value)
            immortalize_values(value)
        elif isinstance(value, (str, bytes, int, float)):
            _immortalize(value)
    pin_descriptors(cls)


def pin_descriptors(cls: type) -> None:
    """Pin the classmethods, staticmethods and properties in ``cls``'s MRO.

    A ``classmethod``, a ``staticmethod`` and a ``property`` are ORDINARY
    objects — the deferred reference counting a plain function gets does not
    reach the wrapper around it — so reaching one is the shape this interpreter
    cannot parallelise. ``Model.from_record`` is reached that way once per
    hydrated ROW of every result set, and reaching it (without even calling it)
    measured 13.7 M/s on one thread and 6.1 M/s across eight: the extra threads
    took work away. Every part of the hydration around it scaled; this was what
    held the whole at a third of the machine's control.

    **The wrapper is not the only object on the path, and on its own it is not
    the one that matters.** Reaching a ``classmethod`` hands back a bound
    method built around the function INSIDE the wrapper, and building one takes
    a reference on that function; a ``staticmethod``'s ``__get__`` hands back
    that function itself. Pinning the wrapper alone therefore leaves the read
    exactly where it was — 3.6 M/s at 0.26x across twenty-four threads, against
    4.4 M/s at 0.26x with nothing pinned. With the function pinned too the same
    reach runs at 96 M/s and 17.9x, and a staticmethod's at 115 M/s;
    ``scripts/bench_per_thread_primitives_scaling.py`` carries the pair as
    ``classmethod_by_name_unpinned`` / ``classmethod_by_name_pinned_descriptor``
    and its docstring the one-variable probe behind those numbers. At ONE
    thread the pinned reach is faster as well, by 4.2 per cent for a
    classmethod and 7.4 per cent for a staticmethod.

    So both halves are pinned: the descriptor object and the callable it holds
    (a property's ``fget``, ``fset`` and ``fdel``, whichever it has).

    **What is not pinned, and why.** A ``functools.cached_property`` is skipped.
    The descriptor object itself would be legal — it is a class attribute like
    any other — but what a reader of that name gets back after the first read
    is a value stored on the INSTANCE, computed per object, and on a
    per-request object that value is per-request. Pinning here would pin the
    descriptor and not the thing being read, which is a pin that costs memory
    and buys nothing; treating the two as the same object is the mistake this
    sentence exists to prevent. A plain function in the class body is skipped
    for the opposite reason: reached through an instance it is deferred-
    reference-counted and already scales.

    The MRO is walked because that is where these live — a model reads
    ``from_record`` off ``Model`` and a view reads its configuration off a
    base, never off the leaf. The lifetime rule is the caller's to satisfy, the
    same as :func:`pin_class`: every object reached here is one a class
    statement built at import, and the set is bounded by the number of classes
    in the program times the methods each declares.
    """
    for klass in cls.__mro__:
        for value in klass.__dict__.values():
            # dynamic-attr: a class body is reflected over by TYPE here — this
            # is the one place that asks what kind of descriptor a class
            # declared, and there is no static spelling of "every name in this
            # class's dictionary".
            if isinstance(value, (classmethod, staticmethod)):
                _immortalize(value)
                _immortalize(value.__func__)
            elif isinstance(value, property):
                _immortalize(value)
                for accessor in (value.fget, value.fset, value.fdel):
                    if accessor is not None:
                        _immortalize(accessor)


#: The immutable scalar types :func:`pin_frozen_value` pins when a frozen value
#: holds one. Each is a leaf: it holds nothing a reader reaches through it.
_FROZEN_LEAF_TYPES: tuple[type, ...] = (
    str,
    bytes,
    int,
    float,
    bool,
    decimal.Decimal,
    fractions.Fraction,
    datetime.datetime,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    enum.Enum,
    # A compiled pattern is immutable and owns nothing; a configured pattern
    # list (allowed hosts, exempt paths, blocked agents) is read per request.
    re.Pattern,
)


def pin_frozen_value(root: object) -> None:
    """Pin a process-lifetime value AND the immutable graph it is built from.

    :func:`immortal` pins one object. A value kept for the life of the process
    — what a :class:`~hyperdjango.buildonce.BuildOnceCache` stores — is read
    THROUGH: a quote reads a cached price list's rate card, its entries, each
    entry's price and that price's ``Decimal`` amount, and every one of those
    reads takes a reference on an object every request thread shares. Pinning
    the top object alone left all of them ordinary: one cached ``PriceList``
    costed from eight threads measured 38 % of the machine's control and one
    cached ``WindowedChoice`` picked from eight threads 23 %, where the same
    calls on each thread's own copy read 106 % and 126 %
    (``benchmarks/scaling/workloads/pricing.py``, the ``_shared`` rows).

    What the walk descends into, and why each is safe to pin (rule 1: only
    what lives as long as the root):

    * **a frozen dataclass instance** — every field. A frozen field cannot be
      rebound, so what it holds lives exactly as long as its owner.
    * **a tuple or frozenset** — every member, for the same reason.
    * **a dict or list held by a frozen dataclass field** (directly, or
      through the tuples, dicts and lists such a field holds) — its keys
      and members. The owner is frozen, so the container is never replaced; the
      platform's frozen values build such a container in their constructor
      (a window's ranges by date) and never write it again, and a value that
      did would not be immutable and may not be cached (the
      :mod:`~hyperdjango.buildonce` contract). A dict or list reached any other
      way — the root itself, or one inside an object this walk does not
      descend into — is pinned but NOT walked, as :func:`immortalize_values`
      does not walk one: nothing declares its contents fixed.
    * **an immutable scalar** — ``str``, numbers, ``Decimal``, ``Fraction``,
      dates, times, durations, enum members: pinned, a leaf.

    Everything else — a model row, a zone clock, a lock, a callable — is left
    exactly as it is, neither pinned nor walked: the walk cannot know what
    such an object owns (rule 2 forbids pinning a connection, file, socket or
    thread), and the objects the platform shares that way pin themselves where
    they are made (:func:`hyperdjango.civil.zone_clock`).

    Each object is visited once, so a graph that shares a node (two windows
    over one zone name) or holds a cycle costs one pass.
    """
    seen: set[int] = set()
    stack: list[tuple[object, bool]] = [(root, False)]
    while stack:
        value, declared = stack.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        kind = type(value)
        if isinstance(value, (tuple, frozenset)):
            _immortalize(value)
            stack.extend((member, declared) for member in value)
        elif isinstance(value, frozendict):
            # Immutable like a tuple: its keys and values live as long as it.
            _immortalize(value)
            for key, member in value.items():
                stack.append((key, True))
                stack.append((member, True))
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            # dynamic-attr: a dataclass's parameters are read off its class by
            # the name dataclasses stores them under; there is no other spelling.
            if not kind.__dataclass_params__.frozen:  # type: ignore[attr-defined]
                continue
            _immortalize(value)
            for spec in dataclasses.fields(value):
                # dynamic-attr: the walk reads every field of an arbitrary frozen
                # dataclass by the name its declaration gives; the field set is
                # only known at run time.
                held = getattr(value, spec.name)
                stack.append((held, True))
        elif isinstance(value, dict):
            _immortalize(value)
            if declared:
                for key, member in value.items():
                    stack.append((key, declared))
                    stack.append((member, declared))
        elif isinstance(value, list):
            _immortalize(value)
            if declared:
                stack.extend((member, declared) for member in value)
        elif isinstance(value, _FROZEN_LEAF_TYPES):
            _immortalize(value)


def pin_dataclass_fields(instance: object) -> None:
    """Pin the frozen value each field of a process-lifetime dataclass holds.

    An application pins every middleware it serves through (``immortal`` on
    the instance, ``pin_class`` on its class), but a request reads THROUGH the
    instance: ``self._headers``, ``self._allowed_hosts``,
    ``self.SAFE_METHODS``, the version script's bytes — and each of those was
    an ordinary object every request thread took a reference on. HyperNews
    ``/`` under load had four such reads (a security-header dict, an empty
    blocked-agent list, CSRF's safe-method set, VersionMiddleware's script)
    holding 30 % of the server's Python samples, on lines that do nothing else.

    Each field's value goes through :func:`pin_frozen_value`, so this pins
    only what cannot own a resource — scalars, compiled patterns, tuples,
    frozensets, frozendicts and frozen dataclasses, walked; a dict or list a
    field holds directly is pinned as a container and its contents left as
    they are — and leaves every other object (a lock, a log, a pool, a
    worker thread, a callable) exactly as it is. That is what makes it safe
    to apply to a middleware this module cannot otherwise know the insides
    of: rule 2 is kept by the walk, not by the caller. A field rebound later
    holds an ordinary object again, at the cost ordinary objects have.

    ``instance`` must be a dataclass instance that lives for the process.
    """
    for spec in dataclasses.fields(instance):  # type: ignore[arg-type]
        # dynamic-attr: every declared field of an arbitrary dataclass, by the
        # name its declaration gives; the field set is only known at run time.
        pin_frozen_value(getattr(instance, spec.name))


def _pin_recursive(root: object) -> None:
    """Pin ``root``, then the members of any tuple/frozenset/frozendict reached
    from it (a frozendict's keys and values: it is immutable, so what it holds
    lives exactly as long as it does).

    Iterative with an explicit stack rather than recursive, so the depth
    ceiling is a number this module enforces rather than whatever the
    interpreter's recursion limit happens to be at import time.
    """
    stack: list[tuple[object, int]] = [(root, 0)]
    while stack:
        value, depth = stack.pop()
        _immortalize(value)
        if not isinstance(value, (tuple, frozenset, frozendict)):
            # Mutable containers stop the walk: see immortalize_values.
            continue
        if depth >= MAX_PIN_DEPTH:
            raise ValueError(
                f"pinning stopped at depth {MAX_PIN_DEPTH}: a process-lifetime "
                f"constant nested deeper than that is far more likely to be a "
                f"mistake about what is being pinned than a real declaration."
            )
        if isinstance(value, frozendict):
            for key, member in value.items():
                stack.append((key, depth + 1))
                stack.append((member, depth + 1))
            continue
        for member in value:
            stack.append((member, depth + 1))


#: Interpreter types whose INSTANCES request paths allocate.
#:
#: A heap type is an ordinary object, and allocating an instance of one takes a
#: reference on the type: ``PyType_GenericAlloc`` increments it and the
#: instance's deallocation decrements it. For a type owned by a stdlib module's
#: state that is one shared reference count every thread writes twice per
#: instance, however private the instance itself is. ``re.Match`` was the
#: first measured case: a pinned pattern's ``fullmatch`` on an owned string
#: read five per cent of the machine's control on twenty-four threads, and
#: pinning nothing but this type moved it to fifty-one. Every regex the
#: platform runs per request pays that allocation, so the type is pinned here,
#: once, where every request-path module already imports.
#:
#: The rest of the list is what ``scripts/bench_heap_type_alloc_scaling.py``
#: measured the same way — each one-line allocation at four to ten per cent of
#: control unpinned and at or above the control with only its type pinned —
#: and what a request path allocates: a ``BytesIO`` for every request the
#: Django bridge hands to WSGI, a ``StringIO`` for every CSV response, a
#: ``Decimal`` for every money and percent column, a compressor for every
#: compressed response. ``itertools`` and ``operator`` types were
#: measured the same and are not here because no request path allocates one;
#: the same bench holds the shapes a type pin does NOT fix (OpenSSL hashes,
#: ``asyncio.Future``, ``json.dumps``), each with its own cause.
#:
#: ``_asyncio.Task`` is allocated once per request by every native dispatch
#: (``native._coro.run_coro_on_loop`` wraps each handler coroutine in an eager
#: Task) and ``_asyncio.Future`` by every await on a real future. The eager
#: Task step, measured alone at eight threads, read 61 % of the control with
#: the type ordinary and 70 % with it pinned; the rest of that gap was the
#: measuring thread's inherited context (``benchmarks/scaling/core.py``), and
#: in an empty one the pinned step reads 110-118 %.
#:
#: Only types the interpreter itself owns for the life of the process belong
#: here — a stdlib type is never unloaded — and only ones a request path
#: instantiates: pinning a type nothing allocates changes nothing.
_INTERPRETER_TYPES_ALLOCATED_PER_REQUEST: tuple[type, ...] = (
    _asyncio.Task,
    _asyncio.Future,
    re.Match,
    io.StringIO,
    io.BytesIO,
    decimal.Decimal,
    type(zlib.compressobj()),
    type(zlib.decompressobj()),
)

for _interpreter_type in _INTERPRETER_TYPES_ALLOCATED_PER_REQUEST:
    _immortalize(_interpreter_type)


def _pin_enum(cls: type[enum.Enum]) -> None:
    """A platform enum class (:mod:`hyperdjango.enums`) and every member:
    process-lifetime, read on request paths (rule 1)."""
    pin_class(cls)
    for member in cls:
        immortal(member)


for _descriptor in enums.descriptors():
    immortal(_descriptor)
enums.install_pinner(_pin_enum)


# `isinstance(x, C)` or `issubclass(X, C)` for a class C whose metaclass is not
# `type` itself — every model, enum, form and serializer class — does not take
# the plain-type fast path when the answer is not an exact type match: the
# interpreter looks `__instancecheck__`/`__subclasscheck__` up on the metaclass
# and takes a reference on what it finds, which is `type`'s own method
# descriptor, and on the metaclass it looked through. Either one ordinary puts
# a reference count every checking thread writes in each call: 5 % of the
# machine's control at 24 threads for a bare `class Meta(type)` class, and for
# an enum class, against 96-106 % with the descriptor and the metaclass pinned.
# The descriptors are pinned here, once for every process; each metaclass the
# platform defines is pinned where it is defined
# (tests/test_metaclasses_pinned.py), and the two the platform's enums are
# built on are pinned here.
immortal(type.__dict__["__instancecheck__"])
immortal(type.__dict__["__subclasscheck__"])
pin_class(enum.EnumType)
pin_class(type(enums.Enum))

# Calling an enum class — `Color("red")`, every coercion of a value to its
# member that misses the fast map read — runs `EnumType.__call__`, whose
# `names` parameter defaults to the enum module's `_not_given` sentinel: an
# ordinary module-level object, so every call took a reference on it from
# every thread. 3 % of the machine's control at 24 threads; 110 % pinned. The
# sentinel lives as long as the module, which lives as long as the process.
immortal(enum._not_given)


@dataclasses.dataclass(slots=True)
class PinBudget:
    """How many objects one cache may still pin over the life of the process.

    Every cache that pins what it stores (the compiled-SQL caches, the quoted
    identifiers, the per-model answers) bounds the pins with a ceiling that a
    clear never resets. The count is state on this object — never a module
    global the cache rebinds: a module global written after import bumps the
    module's dict version and invalidates every specialised global load in that
    module (the strict-module rule, held by
    scripts/test_no_module_writes_after_boot.py). Callers take a pin under
    their cache's own lock.
    """

    ceiling: int
    pinned: int = 0

    def take(self) -> bool:
        """Whether one more object may be pinned (and count it if so)."""
        if self.pinned >= self.ceiling:
            return False
        self.pinned += 1
        return True


pin_class(PinBudget)


@dataclasses.dataclass(slots=True)
class ProcessSlot[T]:
    """One value a module builds on first use (or a test installs) and keeps
    for the process.

    The module binds the slot once, at import; building, installing and
    clearing write ``value`` — never the module's namespace, for the reason
    :class:`PinBudget` gives. Callers keep their own lock for build-once; a
    read is one attribute load on a pinned slotted object.
    """

    value: T | None = None


pin_class(ProcessSlot)
