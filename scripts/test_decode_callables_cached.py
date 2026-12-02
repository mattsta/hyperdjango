#!/usr/bin/env python3
"""The decode path resolves its Python callables once, not once per value.

What was wrong: ``pgInetToPython`` imported ``ipaddress`` and read
``ip_network``/``ip_address`` off the module for EVERY decoded INET or CIDR
value, and ``pgTimetzToPython`` imported ``datetime`` and read ``timezone``,
``timedelta`` and ``time`` off it for every TIMETZ value. ``pgIntervalToPy-
Timedelta`` read ``timedelta`` off the cached module object per INTERVAL value.
Every other module import in ``db.zig`` — datetime, decimal, uuid, the bind
path's renderable-type tuple — has sat behind a mutex-guarded ``ensure*`` cache
for years; these did not.

Why it mattered: a ``sys.modules`` lookup plus an attribute read is not free,
and on the free-threaded build the attribute read is the expensive half — the
returned function is an ordinary shared object, so every worker thread increfs
and then decrefs it, and a decref of an object another thread owns is queued
onto that thread's biased-refcount queue behind its mutex. A result set with an
inet column paid that per row, per column, on twenty-four threads at once.

The fix resolves both callables once — with the other groups, at the
extension's module exec (``initPythonTypes``) — and PINS them — ``_Py_SetImmortal`` through
``lifetime.pin`` — so the cached read costs nothing and stays costing nothing
at width. An immortal object is never reference-counted at all.

What this proves:

1. Parity. Every INET, CIDR and TIMETZ value in the table below decodes to
   exactly the object Python's own ``ipaddress`` / ``datetime`` builds from the
   same canonical text — IPv4 and IPv6, host addresses and networks, a /32 and
   a /128 host mask, ``::/0``, positive and NEGATIVE UTC offsets, and the
   ``24:00:00`` value PostgreSQL admits and Python's ``time`` does not.
   Reverting the fix to the per-value import must not change any of these; if
   it did, the cache would be caching the wrong callable, which is the failure
   mode a cache introduces.
2. No per-value import. The source of the three decode functions contains no
   ``PyImport_ImportModule`` and no ``PyObject_GetAttrString`` at all — the
   assertion that the cost is gone rather than merely smaller — and no decode
   function in ``db.zig`` imports a module in its body.
3. The classes the decode path builds from answer ``_is_immortal``: the
   address classes an INET value's slots are filled in, and the network
   classes a CIDR value is allocated from (no decode path calls
   ``ip_network`` any more). ``ipaddress.ip_interface``, a module-level
   function the decode path never touches, is still an ordinary object, which
   is what makes the first answer mean something.
4. Concurrency. Twenty-four threads decode the same parity table at once and
   every one of them gets the same values: the classes are resolved once, at
   the extension's import, before any thread can decode.
5. Bounds. The widest value the fixed buffer on these paths can be handed —
   a ``24:00:00`` with a full ±HH:MM:SS offset for ``sbuf``
   (``TIMETZ_TEXT_MAX``) — decodes to the right value rather than to a
   truncation, and the declaration carries its ``// bounded:`` proof. A CIDR
   value is no longer rendered to text at all, so it has no buffer; the
   widest one (an expanded IPv6 /128) is still in the parity table.

Reverting either function to its per-value import fails check 2 immediately;
reverting a pin fails check 3.

Peak RSS: the run JSON reports 44 MB, which is the interpreter, the extension
and twenty-four threads each holding one pool connection. The largest input the
file itself builds is the source of ``db.zig`` read once as text (about 0.4 MB);
every other value is a short string.

Usage:
    uv run hyper-test decode_callables_cached
"""

# hyper-test: db_isolated

from __future__ import annotations

import ipaddress
import threading
from datetime import time, timedelta, timezone
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_query,
    _db_query_dicts,
    _db_release_thread_conn,
)

from hyperdjango.native import _is_immortal
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DB_ZIG = _REPO_ROOT / "zig" / "src" / "db.zig"

#: Threads in the concurrency phase. Each pins one pool connection for its
#: lifetime, so the pool below is wider than this by the margin pg.zig wants.
_THREADS = 24
_POOL_SIZE = _THREADS + 8

_POOL = isolated_native_pool(_POOL_SIZE)


# ── The parity table ────────────────────────────────────────────────────────
#
# Each entry is (SQL literal, expected Python object). The expected side is
# built by the stdlib from the same text the native path renders internally, so
# a cache that resolved `ip_network` where `ip_address` belongs — or `timezone`
# where `timedelta` belongs — produces a different object and fails here.

_INET_CASES: list[tuple[str, object]] = [
    ("'192.168.1.5'::inet", ipaddress.ip_address("192.168.1.5")),
    ("'0.0.0.0'::inet", ipaddress.ip_address("0.0.0.0")),  # noqa: S104
    ("'255.255.255.255'::inet", ipaddress.ip_address("255.255.255.255")),
    # A host mask on an inet value: still an address, not a network.
    ("'10.0.0.1/32'::inet", ipaddress.ip_address("10.0.0.1")),
    ("'::1'::inet", ipaddress.ip_address("::1")),
    ("'2001:db8::dead:beef'::inet", ipaddress.ip_address("2001:db8::dead:beef")),
    ("'fe80::1/128'::inet", ipaddress.ip_address("fe80::1")),
    # The widest text an INET value renders as: every IPv6 group written out.
    (
        "'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128'::inet",
        ipaddress.ip_address("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ),
]

_CIDR_CASES: list[tuple[str, object]] = [
    ("'192.168.1.0/24'::cidr", ipaddress.ip_network("192.168.1.0/24")),
    ("'10.0.0.0/8'::cidr", ipaddress.ip_network("10.0.0.0/8")),
    ("'0.0.0.0/0'::cidr", ipaddress.ip_network("0.0.0.0/0")),  # noqa: S104
    ("'10.1.2.3/32'::cidr", ipaddress.ip_network("10.1.2.3/32")),
    ("'2001:db8::/32'::cidr", ipaddress.ip_network("2001:db8::/32")),
    ("'::/0'::cidr", ipaddress.ip_network("::/0")),
    # The widest text a CIDR value renders as.
    (
        "'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128'::cidr",
        ipaddress.ip_network("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff/128"),
    ),
]

_TIMETZ_CASES: list[tuple[str, object]] = [
    ("'00:00:00+00'::timetz", time(0, 0, 0, tzinfo=timezone(timedelta(0)))),
    (
        "'12:34:56.789012+02'::timetz",
        time(12, 34, 56, 789012, tzinfo=timezone(timedelta(hours=2))),
    ),
    # A NEGATIVE offset: PostgreSQL stores seconds WEST and negates them, so a
    # sign error in the cached-timedelta path lands here and nowhere else.
    (
        "'08:15:00-05'::timetz",
        time(8, 15, 0, tzinfo=timezone(timedelta(hours=-5))),
    ),
    (
        "'23:59:59.999999-11:30'::timetz",
        time(23, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-11, minutes=-30))),
    ),
    (
        "'06:00:00+05:45'::timetz",
        time(6, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=45))),
    ),
]

#: The values whose hour is outside Python's ``time`` domain. PostgreSQL admits
#: ``24:00:00``; the decode path renders those as canonical ISO text instead of
#: constructing a ``time`` that would raise and leave the error indicator set.
#: These are also what drives ``sbuf`` to its widest write.
#: ``24:00:00`` is the only time-of-day PostgreSQL admits above 23:59:59 — it
#: refuses a fractional part on it — and ±15:59:59 is the widest offset the
#: TIMETZ domain carries, so the last entry is the widest text this buffer can
#: ever be asked to write.
_TIMETZ_TEXT_CASES: list[tuple[str, str]] = [
    ("'24:00:00+00'::timetz", "24:00:00+00:00"),
    ("'24:00:00+15:59:59'::timetz", "24:00:00+15:59:59"),
    ("'24:00:00-15:59:59'::timetz", "24:00:00-15:59:59"),
]


def _decode_one(handle: int, literal: str) -> object:
    """The tuple result path — ``db_query``'s own column decode switch."""
    rows = _db_query(handle, f"SELECT {literal} AS v", [])
    return rows[0][0]


def _decode_one_dict(handle: int, literal: str) -> object:
    """The dict result path, which carries its own copy of that switch.

    Both call sites of each converter matter: a cache wired into one and not
    the other would pass every assertion made through a single path.
    """
    rows = _db_query_dicts(handle, f"SELECT {literal} AS v", [])
    return rows[0]["v"]


def _all_cases() -> list[tuple[str, object]]:
    return _INET_CASES + _CIDR_CASES + _TIMETZ_CASES


# ── 1: parity ───────────────────────────────────────────────────────────────


def test_inet_and_cidr_decode_to_the_stdlib_object() -> None:
    for literal, expected in _INET_CASES + _CIDR_CASES:
        got = _decode_one(_POOL, literal)
        check(f"{literal} decodes to {expected!r}", got == expected, f"got {got!r}")
        check(
            f"{literal} decodes to the same TYPE as the stdlib builds",
            type(got) is type(expected),
            f"got {type(got)}, wanted {type(expected)}",
        )
        as_dict = _decode_one_dict(_POOL, literal)
        check(
            f"{literal} decodes the same through the dict result path",
            as_dict == expected and type(as_dict) is type(expected),
            f"got {as_dict!r}",
        )


def test_timetz_decodes_to_the_stdlib_time() -> None:
    for literal, expected in _TIMETZ_CASES:
        got = _decode_one(_POOL, literal)
        check(f"{literal} decodes to {expected!r}", got == expected, f"got {got!r}")
        check(f"{literal} decodes to a time", isinstance(got, time), f"got {type(got)}")
        check(
            f"{literal} carries the offset the literal names",
            isinstance(got, time) and got.utcoffset() == expected.utcoffset(),  # type: ignore[union-attr]
            f"got {got!r}",
        )
        as_dict = _decode_one_dict(_POOL, literal)
        check(
            f"{literal} decodes the same through the dict result path",
            as_dict == expected,
            f"got {as_dict!r}",
        )


def test_hour_24_renders_as_text_rather_than_raising() -> None:
    for literal, expected in _TIMETZ_TEXT_CASES:
        got = _decode_one(_POOL, literal)
        check(f"{literal} decodes to {expected!r}", got == expected, f"got {got!r}")
    # The indicator the old ValueError would have left behind shows up as a
    # failure on the NEXT unrelated query, so ask for one.
    after = _decode_one(_POOL, "'192.168.1.5'::inet")
    check(
        "a query after an out-of-range TIMETZ still decodes",
        after == ipaddress.ip_address("192.168.1.5"),
        f"got {after!r}",
    )


def test_interval_still_decodes_through_the_cached_timedelta() -> None:
    # pgIntervalToPyTimedelta read `timedelta` off the cached module per value;
    # it now reads the cached class. Same object either way — assert it.
    got = _decode_one(_POOL, "'2 days 03:04:05.000006'::interval")
    expected = timedelta(days=2, hours=3, minutes=4, seconds=5, microseconds=6)
    check(f"an interval decodes to {expected!r}", got == expected, f"got {got!r}")


def test_arrays_of_inet_decode_elementwise() -> None:
    # The array element path (decodeArrayElem) calls pgInetToPython per element,
    # which is where the per-value import cost multiplied fastest.
    got = _decode_one(_POOL, "ARRAY['10.0.0.1'::inet, '::1'::inet]")
    expected = [ipaddress.ip_address("10.0.0.1"), ipaddress.ip_address("::1")]
    check(f"an inet[] decodes to {expected!r}", got == expected, f"got {got!r}")


# ── 2: nothing is imported per value ────────────────────────────────────────


def _function_body(source: str, signature: str) -> str:
    """The text of one top-level ``fn`` in a Zig file, brace to matching brace."""
    start = source.index(signature)
    open_brace = source.index("{", start + len(signature))
    depth = 0
    for i in range(open_brace, len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace : i + 1]
    raise AssertionError(f"unbalanced braces after {signature!r}")


def test_the_decode_functions_import_nothing() -> None:
    source = _DB_ZIG.read_text()
    for name in (
        "fn pgInetToPython(",
        "fn pgTimetzToPython(",
        "fn pgIntervalToPyTimedelta(",
    ):
        body = _function_body(source, name)
        check(
            f"{name[3:-1]} does not import a module per value",
            "PyImport_ImportModule" not in body,
            "PyImport_ImportModule is still in the body",
        )
        check(
            f"{name[3:-1]} does not read a module attribute per value",
            "PyObject_GetAttrString" not in body,
            "PyObject_GetAttrString is still in the body",
        )


def test_no_import_remains_outside_an_ensure_function() -> None:
    """Every ``PyImport_ImportModule`` in db.zig is inside a resolver run once
    at module exec (``resolve*``) or a publish-once installer (``ensure*Fn``)."""
    source = _DB_ZIG.read_text()
    installer_bodies = "".join(
        _function_body(source, f"fn {name}(")
        for name in (
            "resolveDatetime",
            "resolveDecimal",
            "resolveUuid",
            "resolveIpaddress",
            "resolvePgTextTypes",
            "ensureSocketSettingsFn",
            "ensurePoolAcquireTimeoutFn",
        )
    )
    total = source.count("PyImport_ImportModule")
    inside = installer_bodies.count("PyImport_ImportModule")
    check(
        "every module import in db.zig sits inside a cache installer",
        total == inside,
        f"{total} imports, {inside} of them inside a resolve*/ensure* function",
    )


def test_the_fixed_buffer_carries_its_proof() -> None:
    source = _DB_ZIG.read_text()
    for fn_name, buffer_decl, constant in (
        ("fn pgTimetzToPython(", "sbuf", "TIMETZ_TEXT_MAX"),
    ):
        body = _function_body(source, fn_name)
        check(
            f"{buffer_decl} is sized by {constant}",
            f"{buffer_decl}: [pg_render.{constant}]u8" in body,
            "the declaration changed shape",
        )
        check(
            f"{buffer_decl} carries a bounded proof naming {constant}",
            f"// bounded: {constant}" in body,
            "no bounded: proof naming the constant",
        )


# ── 3: the cached callables are pinned ──────────────────────────────────────


def test_the_cached_callables_are_immortal() -> None:
    # The classes were resolved when the extension was imported.
    # An address column is filled into an IPv4Address / IPv6Address through
    # their slots, not built by calling ip_address, so the two classes are what
    # the decode path resolves and pins.
    for cls in (ipaddress.IPv4Address, ipaddress.IPv6Address):
        check(
            f"ipaddress.{cls.__name__} is pinned",
            _is_immortal(cls),
            "the decode path's address class is still an ordinary object",
        )
    # A CIDR column is allocated as an IPv4Network / IPv6Network and its
    # attributes stored, so those two heap types are resolved and pinned.
    for cls in (ipaddress.IPv4Network, ipaddress.IPv6Network):
        check(
            f"ipaddress.{cls.__name__} is pinned",
            _is_immortal(cls),
            "the decode path's network class is still an ordinary object",
        )
    # The control: a sibling in the same module that no decode path reaches.
    # Without it, "is immortal" could be an accident of the interpreter rather
    # than a statement about this cache.
    check(
        "ipaddress.ip_interface — which no decode path touches — is not pinned",
        not _is_immortal(ipaddress.ip_interface),
        "something is pinning the whole module; this check proves nothing",
    )


# ── 4: twenty-four threads decode at once ───────────────────────────────────


def test_threads_decode_the_same_values() -> None:
    cases = _all_cases()
    results: list[list[object]] = [[] for _ in range(_THREADS)]
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    start = threading.Barrier(_THREADS)

    def worker(index: int) -> None:
        try:
            start.wait(timeout=30)
            got = [_decode_one(_POOL, literal) for literal, _ in cases]
            results[index] = got
        except BaseException as exc:  # noqa: BLE001
            # blind-except: a thread's exception is reported by the assertions
            # below rather than lost on a dead thread's stack.
            with errors_lock:
                errors.append(exc)
        finally:
            # pg.zig pins one connection per calling thread for that thread's
            # lifetime; a harness thread that exits without this leaves the
            # slot held for the process.
            _db_release_thread_conn(_POOL)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    check(f"no thread raised ({len(errors)} did)", not errors, f"{errors[:2]}")
    expected = [value for _, value in cases]
    agreed = sum(1 for got in results if got == expected)
    check(
        f"all {_THREADS} threads decoded every value identically",
        agreed == _THREADS,
        f"{agreed}/{_THREADS} agreed",
    )


def main() -> bool:
    try:
        test_inet_and_cidr_decode_to_the_stdlib_object()
        test_timetz_decodes_to_the_stdlib_time()
        test_hour_24_renders_as_text_rather_than_raising()
        test_interval_still_decodes_through_the_cached_timedelta()
        test_arrays_of_inet_decode_elementwise()
        test_the_decode_functions_import_nothing()
        test_no_import_remains_outside_an_ensure_function()
        test_the_fixed_buffer_carries_its_proof()
        test_the_cached_callables_are_immortal()
        test_threads_decode_the_same_values()
    finally:
        _db_close_pool(_POOL)
    return finish()


if __name__ == "__main__":
    run_main(main)
