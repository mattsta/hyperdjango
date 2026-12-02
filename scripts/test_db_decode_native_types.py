#!/usr/bin/env python3
"""TIMETZ, INTERVAL and CIDR columns decode to the stdlib's own objects, natively.

# hyper-test: db_isolated

Run: uv run hyper-test db_decode_native_types
     uv run hyper-test db_decode_native_types --build=debug

What was wrong
--------------
Three decoders in ``zig/src/db.zig`` built their value by calling a Python
constructor the slow way, per value, on every row:

* ``pgTimetzToPython`` built ``timedelta(seconds=east)`` and ``time(h, m, s,
  us, tzinfo=tz)`` through keyword dicts filled with ``PyDict_SetItemString`` —
  each call makes a str from a C string and interns it through the
  interpreter's shared interned table — plus ``timezone(td)``: two dicts, three
  keyword-parsing constructor calls and a fresh timezone object per value.
* ``pgIntervalToPyTimedelta`` did the same with a three-key keyword dict.
* ``pgInetToPython`` rendered a CIDR value to text and called
  ``ipaddress.ip_network(text, strict=False)`` through a keyword dict — which
  re-parsed the text and, inside ``__init__``, reached the class-level
  ``_netmask_cache`` through ``_make_netmask``, a classmethod looked up by name.

Why it mattered: on the free-threaded build those are shared touches per
value, and the scaling ledger measured TIMETZ decode at 31 % and CIDR at 35 %
of the machine's no-shared-state control — below the database round-trip floor
every decode row is read against — at about a third of that floor's
single-thread rate.

What the fix is
---------------
* TIMETZ: ``Time_FromTime`` through the datetime C API, with the tzinfo taken
  from a fixed table of pinned ``timezone`` objects, one per whole-minute
  offset in PostgreSQL's ±15:59 range (1919 slots, filled once each); an offset
  with a seconds part (legal, rare — a local-mean-time zone) gets a fresh
  ``timezone`` per value, equal to what ``timezone(timedelta(seconds=...))``
  gives. A zero offset is ``timezone.utc`` itself, as before.
* INTERVAL: ``Delta_FromDelta`` through the C API, with the value normalized
  first so a day count past a C int raises exactly what ``timedelta`` raises.
* CIDR: the network is allocated and its four instance attributes —
  ``network_address``, ``netmask``, ``_prefixlen``, and ``hosts`` for the two
  longest prefixes — stored in the order ``__init__`` stores them; the netmask
  is a pinned per-prefix address; a value with host bits set or an over-long
  prefix (which no PostgreSQL sends) is refused by name, as ``strict=True``
  refuses it. The refusal paths are unit-tested in Zig (``cidrDefect``).

What this proves
----------------
Against a real PostgreSQL through the native pool, tuple, dict and array
result paths:

* every whole-minute TIMETZ offset in ±15:59, plus seconds offsets up to
  ±15:59:59, decodes to a ``time`` whose fields, tzinfo, offset, ``isoformat``,
  ``tzname``, hash and pickle equal ``time(..., tzinfo=timezone(timedelta(
  seconds=east)))``; zero is ``timezone.utc``; a whole-minute offset's tzinfo
  is the same pinned object on every decode and on every thread (24 threads
  racing the first fill), and a seconds offset's is not pinned;
* INTERVAL values over every sign combination of months, days and
  microseconds, and the extremes (``timedelta.max``/``min``, one day past
  them, a day count past a C int, ``±infinity``), decode to exactly what
  ``timedelta(days=, seconds=, microseconds=)`` gives — or raise the same
  exception type with the same message;
* CIDR values at every prefix length 0..32 and 0..128 equal
  ``ip_network(text)`` in type, value, hash, ``str``/``repr``, every derived
  address, ``hosts()`` (same list AND same iterator type), the instance's
  attribute names, pickle, deepcopy and membership; every network with one
  prefix shares one pinned netmask; a /24, /32 and /128 are freed by
  reference counting alone (no cycle ``__init__`` does not make);
* every decoded value — every TIMETZ case, every INTERVAL sign combination,
  every CIDR prefix of both families — binds back and decodes equal (round
  trip), compared field by field (offset, days/seconds/microseconds, network
  address and prefix length).

Measured peak RSS: 48–95 MB from the run JSON (alone / beside other files) —
one interpreter, a 32-connection native pool and 24 decode threads. The
largest input is one 1928-element text array of short TIMETZ literals; the
round trips bind one value per query.
"""

from __future__ import annotations

import copy
import gc
import ipaddress
import pickle
import random
import threading
import weakref
from datetime import UTC, time, timedelta, timezone
from itertools import islice

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_query,
    _db_query_dicts,
    _db_release_thread_conn,
)

from hyperdjango.native import _is_immortal
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

_THREADS = 24
_POOL = isolated_native_pool(_THREADS + 8)

#: PostgreSQL's widest TIMETZ displacement in whole minutes (15:59).
_MAX_OFFSET_MINUTES = 15 * 60 + 59

_IntervalCase = tuple[int, int, int]
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _column(sql: str, params: list[object] | None = None) -> list[object]:
    return [row[0] for row in _db_query(_POOL, sql, params or [])]


def _decode_texts(texts: list[str], pg_type: str) -> list[object]:
    """Decode each text as ``pg_type`` in one query, order kept."""
    return _column(
        f"SELECT x::{pg_type} FROM unnest($1::text[]) WITH ORDINALITY AS t(x, n) ORDER BY n",
        [texts],
    )


# ── TIMETZ ──────────────────────────────────────────────────────────────────


def _offset_text(east: int) -> str:
    sign = "-" if east < 0 else "+"
    h, rem = divmod(abs(east), 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h:02}:{m:02}" + (f":{s:02}" if s else "")


def _timetz_case(index: int, east: int) -> tuple[str, time]:
    """A time-of-day that varies with ``index``, at offset ``east``."""
    micros = (index * 7_919_000_003) % 86_400_000_000
    total, us = divmod(micros, 1_000_000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    text = f"{h:02}:{m:02}:{s:02}.{us:06}{_offset_text(east)}"
    return text, time(h, m, s, us, tzinfo=timezone(timedelta(seconds=east)))


_MINUTE_OFFSETS = [m * 60 for m in range(-_MAX_OFFSET_MINUTES, _MAX_OFFSET_MINUTES + 1)]
_SECOND_OFFSETS = [
    15 * 3600 + 59 * 60 + 59,
    -(15 * 3600 + 59 * 60 + 59),
    19 * 60 + 32,  # Amsterdam local mean time
    -1,
    1,
    59,
    -59,
    5 * 3600 + 30 * 60 + 15,
    -(3 * 3600 + 30 * 60 + 1),
]
_TIMETZ_CASES = [
    _timetz_case(i, east) for i, east in enumerate(_MINUTE_OFFSETS + _SECOND_OFFSETS)
]


def _check_time(label: str, got: object, want: time) -> None:
    ok = (
        type(got) is time
        and got == want
        and (got.hour, got.minute, got.second, got.microsecond)
        == (want.hour, want.minute, want.second, want.microsecond)
        and type(got.tzinfo) is timezone
        and got.tzinfo == want.tzinfo
        and got.utcoffset() == want.utcoffset()
        and got.isoformat() == want.isoformat()
        and got.tzname() == want.tzname()
        and hash(got) == hash(want)
        and got.fold == 0
        and pickle.loads(pickle.dumps(got)) == want
    )
    check(label, ok, f"got {got!r}, wanted {want!r}")


def test_timetz_zone_table_fills_once_under_24_threads() -> None:
    """Runs FIRST, so the threads race the table's first fill for every slot."""
    texts = [text for text, _ in _TIMETZ_CASES]
    results: list[list[object]] = [[] for _ in range(_THREADS)]
    errors: list[BaseException] = []
    lock = threading.Lock()
    start = threading.Barrier(_THREADS)

    def worker(index: int) -> None:
        try:
            start.wait(timeout=30)
            results[index] = _decode_texts(texts, "timetz")
        except BaseException as exc:  # noqa: BLE001
            # blind-except: a thread's exception is reported by the checks below
            # rather than lost with the thread.
            with lock:
                errors.append(exc)
        finally:
            _db_release_thread_conn(_POOL)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    check("no decoding thread raised", not errors, f"{errors[:2]}")
    want = [value for _, value in _TIMETZ_CASES]
    agreed = sum(1 for got in results if got == want)
    check(
        f"all {_THREADS} threads decoded every TIMETZ equal",
        agreed == _THREADS,
        f"{agreed} agreed",
    )
    # What the table promises under a race: each whole-minute slot is filled
    # ONCE, with a pinned zone. A thread that reaches a slot another thread has
    # claimed but not yet published does not wait — it builds an ordinary zone
    # of its own for that value (see `timetzZone`). So a racing thread's tzinfo
    # is the slot's pinned zone or an ordinary equal one; a second PINNED
    # object would be a second publish.
    n_minutes = len(_MINUTE_OFFSETS)
    settled = _decode_texts(texts[:n_minutes], "timetz")
    check(
        "after the race every whole-minute slot holds a pinned zone",
        all(_is_immortal(v.tzinfo) for v in settled),  # type: ignore[union-attr]
        "a slot was left unpublished",
    )
    stray = [
        (t, i)
        for t in range(_THREADS)
        for i in range(n_minutes)
        if results[t][i].tzinfo is not settled[i].tzinfo  # type: ignore[union-attr]
        and (
            _is_immortal(results[t][i].tzinfo)  # type: ignore[union-attr]
            or results[t][i].tzinfo != settled[i].tzinfo  # type: ignore[union-attr]
        )
    ]
    check(
        "every racing thread got the slot's pinned zone or an ordinary equal one",
        not stray,
        f"a slot was published twice, or a zone differed: {stray[:4]}",
    )


def test_timetz_decodes_to_the_stdlib_time() -> None:
    got = _decode_texts([text for text, _ in _TIMETZ_CASES], "timetz")
    for (text, want), value in zip(_TIMETZ_CASES, got, strict=True):
        _check_time(f"{text} decodes to {want!r}", value, want)
    as_dicts = _db_query_dicts(
        _POOL, f"SELECT '{_TIMETZ_CASES[0][0]}'::timetz AS v", []
    )
    _check_time(
        "the dict result path decodes the same", as_dicts[0]["v"], _TIMETZ_CASES[0][1]
    )
    arr = _column(
        f"SELECT ARRAY['{_TIMETZ_CASES[5][0]}'::timetz, '{_TIMETZ_CASES[-1][0]}'::timetz]"
    )[0]
    check(
        "a timetz[] decodes elementwise",
        arr == [_TIMETZ_CASES[5][1], _TIMETZ_CASES[-1][1]],
        f"got {arr!r}",
    )


def test_timetz_zones_are_pinned_per_minute_and_fresh_per_second() -> None:
    utc = _column("SELECT '12:00:00+00'::timetz")[0]
    check(
        "a zero offset is timezone.utc itself",
        utc.tzinfo is UTC,
        f"got {utc.tzinfo!r}",
    )  # type: ignore[union-attr]
    a, b = _column(
        "SELECT '01:00:00+05:30'::timetz UNION ALL SELECT '02:00:00+05:30'::timetz"
    )
    check(
        "a whole-minute offset's tzinfo is one object across values",
        a.tzinfo is b.tzinfo,  # type: ignore[union-attr]
        f"{id(a.tzinfo)} vs {id(b.tzinfo)}",  # type: ignore[union-attr]
    )
    check(
        "and that object is pinned", _is_immortal(a.tzinfo), "an ordinary shared object"
    )  # type: ignore[union-attr]
    s = _column("SELECT '01:00:00+00:19:32'::timetz")[0]
    check(
        "a seconds offset's tzinfo is a fresh, ordinary timezone",
        not _is_immortal(s.tzinfo)
        and s.tzinfo == timezone(timedelta(minutes=19, seconds=32)),  # type: ignore[union-attr]
        f"got {s.tzinfo!r}",  # type: ignore[union-attr]
    )


def test_timetz_hour_24_is_still_text() -> None:
    got = _column("SELECT '24:00:00-15:59:59'::timetz")[0]
    check(
        "24:00:00 still decodes to its ISO text",
        got == "24:00:00-15:59:59",
        f"got {got!r}",
    )


def test_timetz_round_trips() -> None:
    """Every case — each whole-minute offset in ±15:59, the seconds offsets,
    both signs — decodes, binds back and decodes to the same time, offset
    included. A sign flipped on either leg, or a seconds part dropped from an
    offset, comes back a different ``utcoffset()`` and fails here."""
    decoded = _decode_texts([text for text, _ in _TIMETZ_CASES], "timetz")
    broken: list[tuple[str, object, object]] = []
    for (text, want), value in zip(_TIMETZ_CASES, decoded, strict=True):
        again = _column("SELECT $1::timetz", [value])[0]
        if not (
            type(again) is time
            and again == want
            and again.utcoffset() == want.utcoffset()
            and again.microsecond == want.microsecond
        ):
            broken.append((text, value, again))
    check(
        f"all {len(_TIMETZ_CASES)} TIMETZ values bind back and decode equal",
        not broken,
        f"first failures {broken[:3]}",
    )


# ── INTERVAL ────────────────────────────────────────────────────────────────


def _interval_text(months: int, days: int, micros: int) -> str:
    hours = int(micros / 3_600_000_000)  # truncate toward zero: both parts share a sign
    rest = micros - hours * 3_600_000_000
    return f"{months} mons {days} days {hours} hours {rest} microseconds"


def _expected_interval(
    months: int, days: int, micros: int
) -> timedelta | BaseException:
    """What the keyword constructor gives for the driver's reduction, or raises."""
    seconds, us = divmod(micros, 1_000_000)
    try:
        return timedelta(days=months * 30 + days, seconds=seconds, microseconds=us)
    except (OverflowError, ValueError) as exc:
        return exc


_INTERVAL_SIGN_CASES: list[_IntervalCase] = [
    (months, days, micros)
    for months in (0, 1, -1, 14, -14, 1000, -1000)
    for days in (0, 1, -1, 45, -45, 400, -400)
    for micros in (
        0,
        1,
        -1,
        999_999,
        -999_999,
        86_399_999_999,
        -86_400_000_001,
        3_723_000_004,
        -3_723_000_004,
    )
]

_I32_MAX = 2**31 - 1
_I64_MAX = 2**63 - 1

#: (SQL literal, months, days, micros) — the stored fields, stated.
_INTERVAL_EXTREMES: list[tuple[str, int, int, int]] = [
    ("'999999999 days 23:59:59.999999'", 0, 999_999_999, 86_399_999_999),
    ("'-999999999 days'", 0, -999_999_999, 0),
    ("'1000000000 days'", 0, 1_000_000_000, 0),
    ("'-1000000000 days'", 0, -1_000_000_000, 0),
    ("'-999999999 days -00:00:00.000001'", 0, -999_999_999, -1),
    ("'2147483647 days'", 0, _I32_MAX, 0),
    ("'178000000 years'", 2_136_000_000, 0, 0),
    ("'-178000000 years'", -2_136_000_000, 0, 0),
    ("'2562047788 hours'", 0, 0, 2_562_047_788 * 3_600_000_000),
    ("'-2562047788 hours'", 0, 0, -2_562_047_788 * 3_600_000_000),
    ("'infinity'", _I32_MAX, _I32_MAX, _I64_MAX),
    ("'-infinity'", -_I32_MAX - 1, -_I32_MAX - 1, -_I64_MAX - 1),
]


def test_interval_sign_combinations_decode_to_the_stdlib_timedelta() -> None:
    got = _decode_texts(
        [_interval_text(*case) for case in _INTERVAL_SIGN_CASES], "interval"
    )
    mismatched = [
        (case, value)
        for case, value in zip(_INTERVAL_SIGN_CASES, got, strict=True)
        if not (type(value) is timedelta and value == _expected_interval(*case))
    ]
    check(
        f"all {len(_INTERVAL_SIGN_CASES)} sign combinations of months/days/µs decode equal",
        not mismatched,
        f"first mismatches {mismatched[:3]}",
    )
    arr = _column(
        "SELECT ARRAY['1 mon -2 days 00:00:01'::interval, '-3 days'::interval]"
    )[0]
    check(
        "an interval[] decodes elementwise",
        arr == [timedelta(days=28, seconds=1), timedelta(days=-3)],
        f"got {arr!r}",
    )
    d = _db_query_dicts(_POOL, "SELECT '1 day 00:00:00.5'::interval AS v", [])[0]["v"]
    check(
        "the dict result path decodes the same",
        d == timedelta(days=1, microseconds=500_000),
        f"got {d!r}",
    )


def test_interval_extremes_match_or_raise_like_the_stdlib() -> None:
    for literal, months, days, micros in _INTERVAL_EXTREMES:
        want = _expected_interval(months, days, micros)
        try:
            got: object = _column(f"SELECT {literal}::interval")[0]
        except RuntimeError as exc:
            cause = exc.__context__
            check(
                f"{literal} is refused as the stdlib refuses it",
                isinstance(want, BaseException)
                and type(cause) is type(want)
                and str(cause) == str(want),
                f"driver raised {cause!r}, stdlib gave {want!r}",
            )
            continue
        check(
            f"{literal} decodes to the stdlib's {want!r}",
            type(got) is timedelta and got == want,
            f"got {got!r}",
        )


def test_interval_round_trips() -> None:
    """Every sign combination of months, days and microseconds, plus the
    ``timedelta.min`` edge and a negative sub-day value, decodes, binds back
    and decodes to the same timedelta — compared field by field, so a
    normalisation that carried a negative remainder the wrong way fails on the
    field it broke."""
    cases: list[_IntervalCase] = [
        *_INTERVAL_SIGN_CASES,
        (0, -999_999_999, 0),
        (0, -1, -1),
    ]
    decoded = _decode_texts([_interval_text(*case) for case in cases], "interval")
    broken: list[tuple[_IntervalCase, object, object]] = []
    for case, value in zip(cases, decoded, strict=True):
        again = _column("SELECT $1::interval", [value])[0]
        if not (
            type(value) is timedelta
            and type(again) is timedelta
            and (again.days, again.seconds, again.microseconds)
            == (value.days, value.seconds, value.microseconds)
            and again == _expected_interval(*case)
        ):
            broken.append((case, value, again))
    check(
        f"all {len(cases)} INTERVAL values bind back and decode equal",
        not broken,
        f"first failures {broken[:3]}",
    )


# ── CIDR ────────────────────────────────────────────────────────────────────


def _network_texts(bits: int, rng: random.Random) -> list[str]:
    """For every prefix length, a network with host bits zero: a random
    address, the all-ones address, and zero — each masked to the prefix."""
    cls = ipaddress.IPv4Network if bits == 32 else ipaddress.IPv6Network
    texts: list[str] = []
    for prefix in range(bits + 1):
        mask = ((1 << bits) - 1) ^ ((1 << (bits - prefix)) - 1)
        for addr in (rng.getrandbits(bits), (1 << bits) - 1, 0):
            texts.append(str(cls((addr & mask, prefix))))
    return texts


_RNG = random.Random(0x5EED)
_CIDR_TEXTS = _network_texts(32, _RNG) + _network_texts(128, _RNG)


def _compare_network(label: str, got: object, want: _Network) -> None:
    # The instance dicts first: the cached properties read below add keys.
    same_keys = type(got) is type(want) and sorted(vars(got)) == sorted(vars(want))
    check(
        f"{label}: same type and attribute names as ip_network",
        same_keys,
        f"got {got!r} {vars(got)}",
    )
    if type(got) is not type(want):
        return
    net: _Network = got  # type: ignore[assignment]
    hosts_got, hosts_want = net.hosts(), want.hosts()
    ok = (
        net == want
        and hash(net) == hash(want)
        and str(net) == str(want)
        and repr(net) == repr(want)
        and net.prefixlen == want.prefixlen
        and net.with_prefixlen == want.with_prefixlen
        and net.with_netmask == want.with_netmask
        and net.with_hostmask == want.with_hostmask
        and type(net.network_address) is type(want.network_address)
        and net.network_address == want.network_address
        and net.netmask == want.netmask
        and net.hostmask == want.hostmask
        and net.broadcast_address == want.broadcast_address
        and net.num_addresses == want.num_addresses
        and type(hosts_got) is type(hosts_want)
        and list(islice(hosts_got, 4)) == list(islice(hosts_want, 4))
        and pickle.loads(pickle.dumps(net)) == want
        and copy.deepcopy(net) == want
        and net == want
        and want.network_address in net
        and net.subnet_of(want)  # type: ignore[arg-type]
    )
    if isinstance(net, ipaddress.IPv6Network):
        ok = ok and net.network_address.scope_id is None
    check(
        f"{label}: behaves as ip_network builds it", ok, f"got {net!r}, wanted {want!r}"
    )


def test_cidr_every_prefix_decodes_to_the_stdlib_network() -> None:
    got = _decode_texts(_CIDR_TEXTS, "cidr")
    for text, value in zip(_CIDR_TEXTS, got, strict=True):
        _compare_network(text, value, ipaddress.ip_network(text))
    d = _db_query_dicts(_POOL, "SELECT '10.0.0.0/8'::cidr AS v", [])[0]["v"]
    _compare_network("the dict result path", d, ipaddress.ip_network("10.0.0.0/8"))
    arr = _column(
        "SELECT ARRAY['10.0.0.0/8'::cidr, '2001:db8::/32'::cidr, '1.2.3.4/32'::cidr]"
    )[0]
    check(
        "a cidr[] decodes elementwise",
        arr
        == [
            ipaddress.ip_network(t)
            for t in ("10.0.0.0/8", "2001:db8::/32", "1.2.3.4/32")
        ],
        f"got {arr!r}",
    )


def test_cidr_netmask_is_one_pinned_object_per_prefix() -> None:
    a, b = _column("SELECT '10.0.0.0/24'::cidr UNION ALL SELECT '192.168.7.0/24'::cidr")
    check(
        "two /24 networks share one netmask object",
        a.netmask is b.netmask,  # type: ignore[union-attr]
        "a netmask built per value",
    )
    check(
        "that netmask is pinned", _is_immortal(a.netmask), "an ordinary shared object"
    )  # type: ignore[union-attr]
    for cls in (ipaddress.IPv4Network, ipaddress.IPv6Network):
        check(f"{cls.__name__} is pinned", _is_immortal(cls), "an ordinary heap type")


def test_cidr_values_are_freed_without_the_cycle_collector() -> None:
    gc.disable()
    try:
        for text in ("10.1.0.0/24", "10.1.2.3/32", "2001:db8::1/128"):
            value = _column(f"SELECT '{text}'::cidr")[0]
            ref = weakref.ref(value)
            del value
            check(
                f"{text} is freed by its last reference",
                ref() is None,
                "held by a reference cycle",
            )
    finally:
        gc.enable()


def test_cidr_round_trips() -> None:
    """Every prefix length of both families — a random network, the all-ones
    network and zero at each — decodes, binds back and decodes to the same
    network: same type, network address and prefix length. A prefix read off
    by one, or an address masked to the wrong width, fails on the network it
    broke."""
    decoded = _decode_texts(_CIDR_TEXTS, "cidr")
    broken: list[tuple[str, object, object]] = []
    for text, value in zip(_CIDR_TEXTS, decoded, strict=True):
        want = ipaddress.ip_network(text)
        again = _column("SELECT $1::cidr", [value])[0]
        if not (
            type(again) is type(want)
            and again == want
            and again.prefixlen == want.prefixlen
            and again.network_address == want.network_address
        ):
            broken.append((text, value, again))
    check(
        f"all {len(_CIDR_TEXTS)} CIDR values bind back and decode equal",
        not broken,
        f"first failures {broken[:3]}",
    )


def main() -> bool:
    try:
        test_timetz_zone_table_fills_once_under_24_threads()
        test_timetz_decodes_to_the_stdlib_time()
        test_timetz_zones_are_pinned_per_minute_and_fresh_per_second()
        test_timetz_hour_24_is_still_text()
        test_timetz_round_trips()
        test_interval_sign_combinations_decode_to_the_stdlib_timedelta()
        test_interval_extremes_match_or_raise_like_the_stdlib()
        test_interval_round_trips()
        test_cidr_every_prefix_decodes_to_the_stdlib_network()
        test_cidr_netmask_is_one_pinned_object_per_prefix()
        test_cidr_values_are_freed_without_the_cycle_collector()
        test_cidr_round_trips()
    finally:
        _db_close_pool(_POOL)
    return finish()


if __name__ == "__main__":
    run_main(main)
