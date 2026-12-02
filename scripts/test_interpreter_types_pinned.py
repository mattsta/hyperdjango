#!/usr/bin/env python3
# hyper-test: unit
"""The interpreter types request paths allocate instances of are immortal.

Run: uv run hyper-test interpreter_types_pinned

What was wrong
--------------
Allocating an instance of a heap type takes a reference on the type —
``PyType_GenericAlloc`` increments it, the dealloc decrements it — so a
stdlib type owned by a module's state is one shared reference count every
thread writes twice per instance, however private the instance. Measured
with ``scripts/bench_heap_type_alloc_scaling.py`` on twenty-four threads:
``io.StringIO()`` eight per cent of the machine's control, ``io.BytesIO()``
four, ``decimal.Decimal(str)`` ten,
``re.Match`` (a pinned pattern's ``fullmatch``) five — and each at or above
the control with nothing changed but its type made immortal. A request the
Django bridge hands to WSGI allocates a ``BytesIO``; a CSV response a
``StringIO``; every money or percent column a ``Decimal``; every compressed
response a compressor.

What this proves
----------------
* Every type on ``immortal._INTERPRETER_TYPES_ALLOCATED_PER_REQUEST`` is
  immortal once the module is imported (the pin loop ran).
* The measured set is on the list by name, so removing one is a diff here
  and not a quiet regression.
* An instance allocated from each is an ordinary object — the pin is on the
  TYPE, never on what a request builds — and behaves: a ``StringIO`` still
  reads back what it was given, a ``Decimal`` still adds.

Reverting the pin loop fails the first group; dropping a name fails the
second.

Measured peak RSS: 70 MB.
"""

import decimal
import io
import re
import zlib

from hyperdjango import immortal as immortal_mod
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main

#: What the bench measured as fixed by the type pin AND a request path
#: allocates; the list may grow, never shrink below this.
_MEASURED: tuple[tuple[str, type], ...] = (
    ("re.Match", re.Match),
    ("io.StringIO", io.StringIO),
    ("io.BytesIO", io.BytesIO),
    ("decimal.Decimal", decimal.Decimal),
    ("zlib.Compress", type(zlib.compressobj())),
    ("zlib.Decompress", type(zlib.decompressobj())),
)


def check_every_listed_type_is_immortal() -> None:
    listed = immortal_mod._INTERPRETER_TYPES_ALLOCATED_PER_REQUEST
    check("the list is non-empty", len(listed) > 0)
    for heap_type in listed:
        check(
            f"{heap_type.__module__}.{heap_type.__qualname__} is immortal",
            is_immortal(heap_type),
        )


def check_the_measured_set_is_listed() -> None:
    listed = set(immortal_mod._INTERPRETER_TYPES_ALLOCATED_PER_REQUEST)
    for label, heap_type in _MEASURED:
        check(f"{label} is on the list", heap_type in listed)


def check_instances_stay_ordinary_and_work() -> None:
    buffer = io.StringIO()
    buffer.write("abc")
    check("a StringIO instance is not immortal", not is_immortal(buffer))
    check("a StringIO instance reads back", buffer.getvalue() == "abc")
    total = decimal.Decimal("1.10") + decimal.Decimal("2.20")
    check("a Decimal instance is not immortal", not is_immortal(total))
    check("Decimal arithmetic is exact", total == decimal.Decimal("3.30"))
    match = re.compile(r"a+").fullmatch("aaa")
    check(
        "a Match instance is not immortal", match is not None and not is_immortal(match)
    )
    compressor = zlib.compressobj(6, zlib.DEFLATED, 31)
    body = compressor.compress(b"hello") + compressor.flush()
    check(
        "a compressor round-trips through a decompressor",
        zlib.decompress(body, 31) == b"hello",
    )


def main() -> bool:
    check_every_listed_type_is_immortal()
    check_the_measured_set_is_listed()
    check_instances_stay_ordinary_and_work()
    return finish()


if __name__ == "__main__":
    run_main(main)
