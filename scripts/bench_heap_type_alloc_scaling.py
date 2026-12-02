#!/usr/bin/env python3
"""Which interpreter heap types a request path allocates instances of contend.

Run: uv run python scripts/bench_heap_type_alloc_scaling.py > logs/heap_types.log 2>&1

Allocating an instance of a heap type takes a reference on the type
(``PyType_GenericAlloc`` increments it, the dealloc decrements it). A type a
stdlib module owns in its module state is therefore one shared reference
count every thread writes twice per instance, however private the instance
and its arguments are. ``re.Match`` was the measured case: a pinned pattern's
``fullmatch`` on an owned string read five per cent of the machine's control
on twenty-four threads, and pinning nothing but the type moved it to
fifty-one (``logs/b51_ab.log``); it is pinned in ``hyperdjango.immortal`` and
is not re-measured here because it is already immortal by the time this
process can measure anything.

Every other subject below is a one-line allocation the platform performs on
some request path, over per-thread owned inputs, measured unpinned and then
with its type pinned, at 1/8/24 threads against the run's own control. A
subject whose pinned arm is materially above its unpinned arm is a type that
belongs in ``immortal._INTERPRETER_TYPES_ALLOCATED_PER_REQUEST``. A subject
that reads low in BOTH arms has a different binding constraint (a lock inside
the call, an allocation the type pin does not reach) and is reported as such.
The ``datetime`` row is a static type: its allocation takes no type reference
and it is the ceiling an allocation loop can reach here.
"""

import _json
import _sha2
import asyncio
import datetime
import decimal
import hashlib
import io
import ipaddress
import itertools
import json
import operator
import threading
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from benchmarks.scaling.core import ScalingResult, measure_control, measure_scaling
from benchmarks.scaling.workloads._fixtures import own_bytes, own_str
from hyperdjango.immortal import immortal, pin_class

THREADS = (1, 8, 24)
SECONDS = 0.25
REPEATS = 3
#: Allocations per ``work()`` call.
N = 64


#: Loops the Future subject opens, one per thread, closed when the run ends so
#: the interpreter does not tear them down at exit.
_LOOPS: list[asyncio.AbstractEventLoop] = []
_LOOPS_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class Subject:
    """One allocation shape and the types its pin arm makes immortal."""

    name: str
    make_work: Callable[[int], Callable[[int], None]]
    #: Heap types the pinned arm pins with ``immortal``.
    types: tuple[type, ...]
    #: Python classes the pinned arm pins with ``pin_class``.
    classes: tuple[type, ...] = ()
    #: Other shared objects the call reaches that the pinned arm pins, so the
    #: arm isolates the TYPE.
    objects: tuple[object, ...] = ()


def make_stringio(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            io.StringIO()

    return work


def make_bytesio(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            io.BytesIO()

    return work


def make_chain(_index: int) -> Callable[[int], None]:
    left = (own_str("a"), own_str("b"))
    right = (own_str("c"),)

    def work(_i: int) -> None:
        for _ in range(N):
            itertools.chain(left, right)

    return work


def make_islice(_index: int) -> Callable[[int], None]:
    items = [own_str(f"v{i}") for i in range(8)]

    def work(_i: int) -> None:
        for _ in range(N):
            itertools.islice(items, 4)

    return work


def make_itemgetter(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            operator.itemgetter(1)

    return work


def make_decimal(_index: int) -> Callable[[int], None]:
    text = own_str("1234.56")

    def work(_i: int) -> None:
        for _ in range(N):
            decimal.Decimal(text)

    return work


def make_sha256_object(_index: int) -> Callable[[int], None]:
    data = own_bytes(b"x" * 32)

    def work(_i: int) -> None:
        for _ in range(N):
            hashlib.sha256(data)

    return work


def make_sha2_object(_index: int) -> Callable[[int], None]:
    data = own_bytes(b"x" * 32)

    def work(_i: int) -> None:
        for _ in range(N):
            _sha2.sha256(data)

    return work


_OBJECT_SETATTR = vars(object)["__setattr__"]


@dataclass(frozen=True, slots=True)
class _FrozenPair:
    """A frozen dataclass a request path would build per call: its generated
    ``__init__`` stores every field through ``object.__setattr__``."""

    a: int
    b: str


def make_object_setattr(_index: int) -> Callable[[int], None]:
    owned_class = type("Owned", (), {})
    inst = owned_class()

    def work(_i: int) -> None:
        for _ in range(N):
            object.__setattr__(inst, "k", 1)

    return work


def make_frozen_dataclass(_index: int) -> Callable[[int], None]:
    text = own_str("value")

    def work(_i: int) -> None:
        for _ in range(N):
            _FrozenPair(1, text)

    return work


def make_future(_index: int) -> Callable[[int], None]:
    loop = asyncio.new_event_loop()
    with _LOOPS_LOCK:
        _LOOPS.append(loop)

    def work(_i: int) -> None:
        for _ in range(N):
            asyncio.Future(loop=loop)

    return work


def make_uuid(_index: int) -> Callable[[int], None]:
    raw = own_bytes(bytes(range(16)))

    def work(_i: int) -> None:
        for _ in range(N):
            uuid.UUID(bytes=raw)

    return work


def make_ipv4(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            ipaddress.IPv4Address(167772161)

    return work


def make_json_dumps(_index: int) -> Callable[[int], None]:
    payload = {own_str("id"): 7, own_str("name"): own_str("alice")}

    def work(_i: int) -> None:
        for _ in range(N):
            json.dumps(payload)

    return work


def make_compressobj(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            zlib.compressobj(6, zlib.DEFLATED, 31)

    return work


def make_datetime(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        for _ in range(N):
            datetime.datetime(2026, 9, 22, 12, 0, 0)

    return work


SUBJECTS: tuple[Subject, ...] = (
    Subject("datetime (static type, ceiling)", make_datetime, ()),
    Subject("io.StringIO()", make_stringio, (io.StringIO,)),
    Subject("io.BytesIO()", make_bytesio, (io.BytesIO,)),
    Subject("itertools.chain()", make_chain, (itertools.chain,)),
    Subject("itertools.islice()", make_islice, (itertools.islice,)),
    Subject("operator.itemgetter()", make_itemgetter, (operator.itemgetter,)),
    Subject("decimal.Decimal(str)", make_decimal, (decimal.Decimal,)),
    Subject(
        "hashlib.sha256(32B) object", make_sha256_object, (type(hashlib.sha256()),)
    ),
    Subject("_sha2.sha256(32B) object (HACL*)", make_sha2_object, (_sha2.SHA256Type,)),
    Subject("asyncio.Future(loop=)", make_future, (asyncio.Future,)),
    Subject(
        "object.__setattr__(owned inst) + descriptor pinned",
        make_object_setattr,
        (),
        (),
        (_OBJECT_SETATTR,),
    ),
    Subject(
        "frozen dataclass(1, str) + class and descriptor pinned",
        make_frozen_dataclass,
        (),
        (_FrozenPair,),
        (_OBJECT_SETATTR,),
    ),
    Subject(
        "uuid.UUID(bytes=) + class and descriptor pinned",
        make_uuid,
        (),
        (uuid.UUID,),
        (_OBJECT_SETATTR,),
    ),
    Subject("ipaddress.IPv4Address(int)", make_ipv4, (), (ipaddress.IPv4Address,)),
    Subject(
        "json.dumps(2-key dict) + shared encoder objects",
        make_json_dumps,
        (_json.make_encoder,),
        (json.JSONEncoder,),
        (
            json._default_encoder,
            json.encoder.encode_basestring_ascii,
            json.encoder.encode_basestring,
            json.encoder.c_encode_basestring_ascii,
        ),
    ),
    Subject("zlib.compressobj(gzip)", make_compressobj, (type(zlib.compressobj()),)),
)


def _row(label: str, result: ScalingResult, control: ScalingResult) -> str:
    c24 = control.speedup_at(24) or 1.0
    c8 = control.speedup_at(8) or 1.0
    return (
        f"{label:44} {result.baseline * N:>14,.0f} "
        f"{result.speedup_at(8) / c8:>7.2f} {result.speedup_at(24) / c24:>7.2f}"
    )


def main() -> None:
    control = measure_control(THREADS, SECONDS)
    print(
        f"control: 8 threads {control.speedup_at(8):.2f}x, "
        f"24 threads {control.speedup_at(24):.2f}x"
    )
    print(f"{'subject / arm':44} {'1t ops/s':>14} {'frac@8':>7} {'frac@24':>7}")
    # Paired per subject — unpinned, pin, pinned — so the two arms of one
    # subject see the same host minute; the host is never idle for this.
    for subject in SUBJECTS:
        before = measure_scaling(
            subject.make_work, THREADS, SECONDS, subject.name, REPEATS
        )
        print(_row(f"{subject.name}  unpinned", before, control), flush=True)
        if not subject.types and not subject.classes and not subject.objects:
            continue
        for heap_type in subject.types:
            immortal(heap_type)
        for klass in subject.classes:
            pin_class(klass)
        for shared in subject.objects:
            immortal(shared)
        after = measure_scaling(
            subject.make_work, THREADS, SECONDS, subject.name, REPEATS
        )
        print(_row(f"{subject.name}  pinned", after, control), flush=True)
    for loop in _LOOPS:
        loop.close()


if __name__ == "__main__":
    main()
