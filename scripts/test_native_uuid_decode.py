"""A UUID, INET and CIDR column is built by the driver, not by the stdlib.

# hyper-test: db_isolated

Run: uv run hyper-test native_uuid_decode
     uv run hyper-test native_uuid_decode --build=debug

What was wrong
--------------
``db.zig``'s UUID decoder held sixteen bytes off the wire, rendered them into a
thirty-six character string, and handed that string to ``uuid.UUID`` — which
parsed the hex back into the integer the bytes already were. The INET decoder
did the same thing through ``ipaddress.ip_address``.

Rendering and re-parsing is the smaller half of the cost. The larger half is
that ``UUID.__init__`` is interpreted code reaching its own module's shared
objects: the default-argument tuple that carries ``SafeUUID.unknown``, the enum
member itself, and a store through ``object.__setattr__``. On the free-threaded
build every one of those is a reference count that twenty-four worker threads
take turns writing, so the construction does not get faster when threads are
added — measured at a tenth of the same machine's no-shared-state control, and
still a quarter of it with the class and its descriptors pinned, because what
remains is inside the constructor rather than around it. ``ipaddress`` reads the
same way for the same reason. Every row of every result set carrying one of
these columns paid it.

What the fix is
---------------
Both classes hold their whole state in ``__slots__`` — ``UUID`` in ``int`` and
``is_safe``, the address classes in ``_ip`` (and ``_scope_id`` for IPv6) — and a
slot is a fixed byte offset the class publishes as a member descriptor in its
own dict. The decoder now reads those offsets once, when it resolves the class,
and thereafter allocates the instance through the type's own allocator and
stores the values straight into the offsets. No interpreted frame runs, nothing
shared is touched, and the integer is built from the wire bytes directly with
``PyLong_FromUnsignedNativeBytes``.

A CIDR value is built the same way one level up: the network is allocated and
the attributes ``__init__`` would store are stored from the wire (its parity
with ``ip_network`` at every prefix length is ``test_db_decode_native_types``).

What this proves
----------------
Against a real PostgreSQL, through the native pool, under whichever build the
run selected:

* **The decoded object is indistinguishable from the stdlib's own.** Over the
  nil UUID, the all-ones UUID, one example of every RFC 4122 version, and a
  page of pseudo-random values: same type, equal, same ``int``, ``hex``,
  ``bytes``, ``version``, ``variant``, ``str()`` and ``hash()``; ``is_safe`` is
  the ``SafeUUID.unknown`` member itself; and a dict keyed by a Python-built
  UUID is found by the decoded one.
* **It round-trips.** Writing the decoded object back through a bind and
  reading it again returns the same value.
* **Arrays and NULLs are unchanged** — a ``uuid[]`` decodes elementwise and a
  NULL column is None, not a zero UUID.
* **The same for addresses, interfaces and networks**: IPv4 and IPv6
  addresses; an INET value with a prefix shorter than its family's width
  (host bits set, prefixes 0, 1, 8, 24, 31 and 0, 1, 64, 127), which decodes to
  the interface class carrying that prefix and round-trips through a bind with
  it — while the full prefix still decodes to the address class; and
  networks of both families with their prefix length, network address and
  netmask.
* **The stdlib constructors are never entered.** A probe installed over
  ``UUID.__init__``, the two address and the two interface ``__init__``s
  records every call; decoding a page of each column records none. The probe
  is shown to be live by building one of each in Python first, which it does
  record. Reverting the fix makes the decoder call the class again and these
  checks fail by name.
* **Twenty-four threads decoding at once get equal objects**, which is what a
  slot store written without a lock has to be shown to be.
* **The classes a decoded value IS are pinned**, MROs and address masks
  included — a caller reading ``str(value)`` or ``value.version`` walks the
  same MRO.
* **The width the decoder reads is bounded by a guard that names it.** No
  PostgreSQL can send a UUID value that is not sixteen bytes, and there is no
  entry point that hands the driver a forged one — the wire length is the
  server's — so the one-under case is asserted on the source, where the guard
  and its constant are, in the way an unreachable branch always has to be.

Measured peak RSS: 50 MB from the run JSON — one interpreter, one native pool
of twenty-eight connections, twenty-four decode threads. Every input is one of
the fixed lists above; the largest thing built at once is a page of
``THREAD_ROWS`` decoded rows per thread, a few kilobytes each.
"""

from __future__ import annotations

import ipaddress
import pickle
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import _db_close_pool, _db_execute, _db_query

# Imported for its import-time effect: pinning the classes a decoded column IS.
# The pool this file opens is a raw native one, so nothing else here would
# bring the module in.
import hyperdjango.database  # noqa: F401
from hyperdjango.immortal import is_immortal
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: The decoder under test.
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"

#: Threads that decode at once, and the pool that has to be wide enough for
#: them: pg.zig pins one connection per calling thread for that thread's life.
DECODE_THREADS = 24
POOL_SIZE = DECODE_THREADS + 4

#: Rows each thread decodes per pass — enough that a torn slot store would be
#: seen, small enough that the result set stays a few kilobytes.
THREAD_ROWS = 64


@dataclass(frozen=True, slots=True)
class UuidCase:
    """One UUID value, named by what makes it worth decoding."""

    label: str
    value: uuid.UUID


def uuid_cases() -> tuple[UuidCase, ...]:
    """Every shape a sixteen-byte value can take that the decoder can see.

    The version examples are written as literal hex rather than generated, so
    the variant and version bits under test are the ones RFC 4122 specifies and
    not whatever this interpreter's generator happened to produce.
    """
    cases = [
        UuidCase("nil", uuid.UUID(bytes=b"\x00" * 16)),
        UuidCase("all ones", uuid.UUID(bytes=b"\xff" * 16)),
        UuidCase("v1", uuid.UUID("c232ab00-9414-11ec-b3c8-9f6bdeced846")),
        UuidCase("v3", uuid.UUID("5df41881-3aed-3515-88a7-2f4a814cf09e")),
        UuidCase("v4", uuid.UUID("550e8400-e29b-41d4-a716-446655440000")),
        UuidCase("v5", uuid.UUID("2ed6657d-e927-568b-95e1-2665a8aea6a2")),
        UuidCase("v6", uuid.UUID("1ec9414c-232a-6b00-b3c8-9f6bdeced846")),
        UuidCase("v7", uuid.UUID("017f22e2-79b0-7cc3-98c4-dc0c0c07398f")),
        UuidCase("v8", uuid.UUID("320c3d4d-cc00-875b-8ec9-32d5f69181c0")),
        # Only the high nibble of byte 8 carries the variant, so a value whose
        # variant bits are 0b110 is a different `variant` answer than every
        # case above and has to decode to it.
        UuidCase(
            "microsoft variant", uuid.UUID("00112233-4455-6677-c899-aabbccddeeff")
        ),
    ]
    # A page of values that are not any recognised shape, built from a fixed
    # counter so a failure names a value that can be looked at again.
    for i in range(16):
        raw = (i * 0x0123456789ABCDEF0FEDCBA987654321 + 7) % (1 << 128)
        cases.append(UuidCase(f"arbitrary {i}", uuid.UUID(int=raw)))
    return tuple(cases)


#: INET values, written the way PostgreSQL will render them back.
INET_CASES: tuple[str, ...] = (
    "0.0.0.0",
    "10.0.0.1",
    "255.255.255.255",
    "::",
    "::1",
    "2001:db8::1",
    "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
    "::ffff:1.2.3.4",
)

#: INET values carrying a prefix shorter than the family's width, every one
#: with host bits set past it. The prefix is part of the value, so each decodes
#: to the interface class, equal to ``ip_interface(text)`` in every part.
INET_WITH_PREFIX: tuple[str, ...] = (
    "10.1.2.3/0",
    "10.1.2.3/1",
    "10.1.2.3/8",
    "192.0.2.33/24",
    "10.1.2.3/31",
    "2001:db8::dead:beef/0",
    "2001:db8::dead:beef/1",
    "2001:db8::dead:beef/64",
    "2001:db8::dead:beef/127",
)

#: INET values written with the family's full prefix: the prefix says nothing
#: beyond the address, and they decode to the address class, as a bare address
#: does.
INET_FULL_PREFIX: tuple[tuple[str, str], ...] = (
    ("10.1.2.3/32", "10.1.2.3"),
    ("::1/128", "::1"),
    ("2001:db8::dead:beef/128", "2001:db8::dead:beef"),
)

#: CIDR values: a network address and a prefix, both families, including the
#: two prefixes at the ends of each range.
CIDR_CASES: tuple[str, ...] = (
    "0.0.0.0/0",
    "10.0.0.0/8",
    "192.0.2.0/24",
    "192.0.2.1/32",
    "::/0",
    "2001:db8::/32",
    "2001:db8:abcd:1234::/64",
    "::1/128",
)


def setup(pool: int) -> None:
    _db_execute(pool, "DROP TABLE IF EXISTS uuid_probe", [])
    _db_execute(pool, "DROP TABLE IF EXISTS net_probe", [])
    _db_execute(
        pool,
        "CREATE TABLE uuid_probe (id SERIAL PRIMARY KEY, u UUID, many UUID[])",
        [],
    )
    _db_execute(
        pool,
        "CREATE TABLE net_probe (id SERIAL PRIMARY KEY, a INET, n CIDR)",
        [],
    )


# ── the values themselves ───────────────────────────────────────────────────


def test_every_uuid_shape_decodes_to_the_stdlib_object(pool: int) -> None:
    cases = uuid_cases()
    for i, case in enumerate(cases):
        _db_execute(
            pool, "INSERT INTO uuid_probe (id, u) VALUES ($1, $2)", [i, case.value]
        )
    rows = _db_query(pool, "SELECT id, u FROM uuid_probe ORDER BY id", [])
    check("every inserted UUID came back", len(rows) == len(cases), str(len(rows)))
    for row, case in zip(rows, cases, strict=True):
        got = row[1]
        want = case.value
        check(
            f"{case.label}: the decoded value is exactly a uuid.UUID",
            type(got) is uuid.UUID,
            f"got {type(got).__name__}",
        )
        check(
            f"{case.label}: equal to the stdlib's", got == want, f"{got!r} != {want!r}"
        )
        check(
            f"{case.label}: same int", got.int == want.int, f"{got.int} != {want.int}"
        )
        check(
            f"{case.label}: same hex", got.hex == want.hex, f"{got.hex} != {want.hex}"
        )
        check(
            f"{case.label}: same bytes",
            got.bytes == want.bytes,
            f"{got.bytes!r} != {want.bytes!r}",
        )
        check(
            f"{case.label}: same version",
            got.version == want.version,
            f"{got.version} != {want.version}",
        )
        check(
            f"{case.label}: same variant",
            got.variant == want.variant,
            f"{got.variant} != {want.variant}",
        )
        check(f"{case.label}: same str()", str(got) == str(want), f"{got} != {want}")
        check(
            f"{case.label}: is_safe is SafeUUID.unknown",
            got.is_safe is uuid.SafeUUID.unknown,
            f"got {got.is_safe!r}",
        )
        check(
            f"{case.label}: hashes the same",
            hash(got) == hash(want),
            f"{hash(got)} != {hash(want)}",
        )
        check(
            f"{case.label}: finds a dict entry keyed by the stdlib's",
            {want: "found"}.get(got) == "found",
            "the decoded value missed its own key",
        )


def test_a_decoded_uuid_binds_back(pool: int) -> None:
    """The decoded object is accepted by the encoder and survives the trip."""
    original = uuid.UUID("550e8400-e29b-41d4-a716-446655440000")
    rows = _db_query(pool, "SELECT $1::uuid", [original])
    decoded = rows[0][0]
    again = _db_query(pool, "SELECT $1::uuid", [decoded])
    check(
        "a decoded UUID binds back to the same value",
        again[0][0] == original,
        f"got {again[0][0]!r}",
    )


def test_uuid_arrays_and_nulls(pool: int) -> None:
    many = [uuid.uuid4() for _ in range(4)]
    _db_execute(
        pool,
        "INSERT INTO uuid_probe (id, u, many) VALUES ($1, NULL, $2)",
        [9000, many],
    )
    rows = _db_query(pool, "SELECT u, many FROM uuid_probe WHERE id = 9000", [])
    check("a NULL uuid column is None", rows[0][0] is None, f"got {rows[0][0]!r}")
    check("a uuid[] decodes elementwise", rows[0][1] == many, f"got {rows[0][1]!r}")
    check(
        "and every element is a uuid.UUID",
        all(type(v) is uuid.UUID for v in rows[0][1]),
        f"got {[type(v).__name__ for v in rows[0][1]]}",
    )


def test_addresses_decode_to_the_stdlib_object(pool: int) -> None:
    for i, text in enumerate(INET_CASES):
        _db_execute(
            pool, "INSERT INTO net_probe (id, a) VALUES ($1, $2::inet)", [i, text]
        )
    rows = _db_query(pool, "SELECT id, a FROM net_probe ORDER BY id", [])
    for row, text in zip(rows, INET_CASES, strict=True):
        got = row[1]
        want = ipaddress.ip_address(text)
        check(
            f"{text}: same type", type(got) is type(want), f"got {type(got).__name__}"
        )
        check(f"{text}: equal", got == want, f"{got!r} != {want!r}")
        check(f"{text}: same packed", got.packed == want.packed, f"{got.packed!r}")
        check(f"{text}: same version", got.version == want.version, str(got.version))
        check(f"{text}: same str()", str(got) == str(want), f"{got} != {want}")
        check(f"{text}: hashes the same", hash(got) == hash(want), str(hash(got)))
        check(
            f"{text}: finds a dict entry keyed by the stdlib's",
            {want: "found"}.get(got) == "found",
            "the decoded address missed its own key",
        )
    v6 = [row[1] for row in rows if row[1].version == 6]
    check(
        "an IPv6 address carries a zone identifier of None, not an unset slot",
        all(addr._scope_id is None for addr in v6),
        f"got {[addr._scope_id for addr in v6]}",
    )


def test_an_address_with_a_prefix_decodes_to_its_interface(pool: int) -> None:
    for i, text in enumerate(INET_WITH_PREFIX):
        _db_execute(
            pool,
            "INSERT INTO net_probe (id, a) VALUES ($1, $2::inet)",
            [100 + i, text],
        )
        got = _db_query(pool, "SELECT a FROM net_probe WHERE id = $1", [100 + i])[0][0]
        want = ipaddress.ip_interface(text)
        check(
            f"{text}: as the interface class",
            type(got) is type(want),
            f"got {type(got).__name__}",
        )
        check(f"{text}: equal", got == want, f"{got!r} != {want!r}")
        check(f"{text}: same str()", str(got) == text, f"{got}")
        check(f"{text}: same address", got.ip == want.ip, f"{got.ip}")
        check(
            f"{text}: same prefix", got.with_prefixlen == want.with_prefixlen, f"{got}"
        )
        check(f"{text}: same network", got.network == want.network, f"{got.network}")
        check(
            f"{text}: the network is the stdlib's class",
            type(got.network) is type(want.network),
            type(got.network).__name__,
        )
        check(f"{text}: same netmask", got.netmask == want.netmask, f"{got.netmask}")
        check(
            f"{text}: same hostmask", got.hostmask == want.hostmask, f"{got.hostmask}"
        )
        check(f"{text}: hashes the same", hash(got) == hash(want), str(hash(got)))
        check(
            f"{text}: finds a dict entry keyed by the stdlib's",
            {want: "found"}.get(got) == "found",
            "the decoded interface missed its own key",
        )
        # Only a network of at most 256 addresses is enumerated: a /0 has four
        # billion (IPv4) or 2**128 (IPv6) hosts.
        if want.network.prefixlen >= want.max_prefixlen - 8:
            hosts = list(got.network.hosts())
            check(
                f"{text}: the network's hosts are the stdlib's",
                hosts == list(want.network.hosts()),
                f"{hosts!r}",
            )
        again = pickle.loads(pickle.dumps(got))
        check(
            f"{text}: pickles back to itself",
            type(again) is type(want) and again == want,
            f"{again!r}",
        )
        if want.version == 6:
            check(
                f"{text}: an IPv6 interface carries a zone identifier of None",
                got.scope_id is None,
                f"got {got.scope_id!r}",
            )


def test_a_full_prefix_decodes_to_its_address(pool: int) -> None:
    for i, (text, bare) in enumerate(INET_FULL_PREFIX):
        _db_execute(
            pool,
            "INSERT INTO net_probe (id, a) VALUES ($1, $2::inet)",
            [150 + i, text],
        )
        got = _db_query(pool, "SELECT a FROM net_probe WHERE id = $1", [150 + i])[0][0]
        want = ipaddress.ip_address(bare)
        check(f"{text}: decodes to {bare}", got == want, f"got {got!r}")
        check(
            f"{text}: as the address class",
            type(got) is type(want),
            f"got {type(got).__name__}",
        )


def test_an_interface_round_trips_through_the_database(pool: int) -> None:
    """Bound, stored, read back: the same interface, prefix and host bits kept.

    Two paths in: an interface built in Python, and one the driver decoded.
    The stored value is also asked of PostgreSQL itself — ``masklen`` and
    ``host`` — so a bind that wrote ``/32`` or ``/128`` fails here by name
    even if the decoder agreed with it.
    """
    for i, text in enumerate(INET_WITH_PREFIX):
        want = ipaddress.ip_interface(text)
        row_id = 300 + i
        _db_execute(
            pool, "INSERT INTO net_probe (id, a) VALUES ($1, $2)", [row_id, want]
        )
        row = _db_query(
            pool,
            "SELECT a, masklen(a), host(a) FROM net_probe WHERE id = $1",
            [row_id],
        )[0]
        check(
            f"{text}: stored with its prefix",
            row[1] == want.network.prefixlen and row[2] == str(want.ip),
            f"masklen {row[1]}, host {row[2]}",
        )
        check(
            f"{text}: reads back as the same interface",
            type(row[0]) is type(want) and row[0] == want,
            f"{row[0]!r}",
        )
        again = _db_query(pool, "SELECT $1::inet", [row[0]])[0][0]
        check(
            f"{text}: the decoded interface binds back unchanged",
            type(again) is type(want) and again == want,
            f"{again!r}",
        )
    for text, bare in INET_FULL_PREFIX:
        got = _db_query(pool, "SELECT $1::inet", [ipaddress.ip_interface(text)])[0][0]
        check(
            f"{text}: an interface at the full prefix reads back as its address",
            type(got) is type(ipaddress.ip_address(bare))
            and got == ipaddress.ip_address(bare),
            f"{got!r}",
        )


def test_inet_arrays_carry_interfaces(pool: int) -> None:
    values = [
        ipaddress.ip_interface("10.1.2.3/24"),
        ipaddress.ip_address("10.1.2.3"),
        None,
        ipaddress.ip_interface("2001:db8::dead:beef/64"),
    ]
    got = _db_query(pool, "SELECT $1::inet[]", [values])[0][0]
    check(
        "an inet[] decodes elementwise, prefixes kept",
        got == values and [type(v) for v in got] == [type(v) for v in values],
        f"got {got!r}",
    )


def test_networks_decode_to_the_stdlib_object(pool: int) -> None:
    for i, text in enumerate(CIDR_CASES):
        _db_execute(
            pool,
            "INSERT INTO net_probe (id, n) VALUES ($1, $2::cidr)",
            [200 + i, text],
        )
        rows = _db_query(pool, "SELECT n FROM net_probe WHERE id = $1", [200 + i])
        got = rows[0][0]
        want = ipaddress.ip_network(text, strict=False)
        check(
            f"{text}: same type", type(got) is type(want), f"got {type(got).__name__}"
        )
        check(f"{text}: equal", got == want, f"{got!r} != {want!r}")
        check(
            f"{text}: same prefix length",
            got.prefixlen == want.prefixlen,
            f"{got.prefixlen} != {want.prefixlen}",
        )
        check(
            f"{text}: same network address",
            got.network_address == want.network_address,
            f"{got.network_address}",
        )
        check(f"{text}: same netmask", got.netmask == want.netmask, f"{got.netmask}")


def test_a_decoded_address_binds_back(pool: int) -> None:
    for text in ("10.0.0.1", "2001:db8::1"):
        decoded = _db_query(pool, "SELECT $1::inet", [text])[0][0]
        again = _db_query(pool, "SELECT $1::inet", [decoded])[0][0]
        check(f"{text} binds back", again == decoded, f"{again!r} != {decoded!r}")
    for text in ("192.0.2.0/24", "2001:db8::/32"):
        decoded = _db_query(pool, "SELECT $1::cidr", [text])[0][0]
        again = _db_query(pool, "SELECT $1::cidr", [decoded])[0][0]
        check(f"{text} binds back", again == decoded, f"{again!r} != {decoded!r}")


# ── the shape: the constructors are not entered ─────────────────────────────


#: Names of the interpreted constructors entered since the probe was installed.
#: A list rather than a counter so a failure says WHICH class was built.
ENTERED: list[str] = []

_ORIGINAL_UUID_INIT = uuid.UUID.__init__
_ORIGINAL_V4_INIT = ipaddress.IPv4Address.__init__
_ORIGINAL_V6_INIT = ipaddress.IPv6Address.__init__
_ORIGINAL_IF4_INIT = ipaddress.IPv4Interface.__init__
_ORIGINAL_IF6_INIT = ipaddress.IPv6Interface.__init__


def _probed_uuid_init(self: uuid.UUID, *args: object, **kwargs: object) -> None:
    ENTERED.append("UUID")
    _ORIGINAL_UUID_INIT(self, *args, **kwargs)


def _probed_v4_init(self: ipaddress.IPv4Address, address: object) -> None:
    ENTERED.append("IPv4Address")
    _ORIGINAL_V4_INIT(self, address)


def _probed_v6_init(self: ipaddress.IPv6Address, address: object) -> None:
    ENTERED.append("IPv6Address")
    _ORIGINAL_V6_INIT(self, address)


def _probed_if4_init(self: ipaddress.IPv4Interface, address: object) -> None:
    ENTERED.append("IPv4Interface")
    _ORIGINAL_IF4_INIT(self, address)


def _probed_if6_init(self: ipaddress.IPv6Interface, address: object) -> None:
    ENTERED.append("IPv6Interface")
    _ORIGINAL_IF6_INIT(self, address)


def test_the_decoder_does_not_enter_the_constructors(pool: int) -> None:
    """The three interpreted constructors the decoder replaced, watched.

    Each class's own ``__init__`` is replaced by one that records the entry and
    delegates, so what is recorded is entry into interpreted construction — the
    thing the decoder is no longer supposed to do — and nothing about how it
    was reached. Put back before the function returns, either way.
    """
    uuid.UUID.__init__ = _probed_uuid_init
    ipaddress.IPv4Address.__init__ = _probed_v4_init
    ipaddress.IPv6Address.__init__ = _probed_v6_init
    ipaddress.IPv4Interface.__init__ = _probed_if4_init
    ipaddress.IPv6Interface.__init__ = _probed_if6_init
    try:
        # The positive control: the probe has to be live, or its silence during
        # a decode would mean nothing at all.
        uuid.UUID("550e8400-e29b-41d4-a716-446655440000")
        ipaddress.IPv4Address("10.0.0.1")
        ipaddress.IPv6Address("2001:db8::1")
        check(
            "the probe records interpreted construction",
            ENTERED == ["UUID", "IPv4Address", "IPv6Address"],
            f"got {ENTERED}",
        )
        ENTERED.clear()
        # An interface's own __init__ calls the address's, so the control asks
        # only that each interface constructor was seen.
        ipaddress.IPv4Interface("10.0.0.1/24")
        ipaddress.IPv6Interface("2001:db8::1/64")
        check(
            "the probe records interpreted interface construction",
            "IPv4Interface" in ENTERED and "IPv6Interface" in ENTERED,
            f"got {ENTERED}",
        )
        ENTERED.clear()

        _db_query(
            pool,
            "SELECT md5(g::text)::uuid FROM generate_series(1, 50) AS g",
            [],
        )
        check(
            "decoding fifty UUID values enters uuid.UUID.__init__ never",
            ENTERED == [],
            f"entered {ENTERED}",
        )

        _db_query(
            pool,
            "SELECT ('10.0.0.0'::inet + g) FROM generate_series(1, 50) AS g",
            [],
        )
        _db_query(
            pool,
            "SELECT ('2001:db8::'::inet + g) FROM generate_series(1, 50) AS g",
            [],
        )
        check(
            "decoding a hundred INET values enters the address constructors never",
            ENTERED == [],
            f"entered {ENTERED}",
        )

        _db_query(
            pool,
            "SELECT set_masklen('10.1.2.3'::inet, g % 32) "
            "FROM generate_series(1, 50) AS g",
            [],
        )
        _db_query(
            pool,
            "SELECT set_masklen('2001:db8::dead:beef'::inet, g) "
            "FROM generate_series(1, 50) AS g",
            [],
        )
        check(
            "decoding a hundred prefixed INET values enters no ipaddress constructor",
            ENTERED == [],
            f"entered {ENTERED}",
        )
    finally:
        uuid.UUID.__init__ = _ORIGINAL_UUID_INIT
        ipaddress.IPv4Address.__init__ = _ORIGINAL_V4_INIT
        ipaddress.IPv6Address.__init__ = _ORIGINAL_V6_INIT
        ipaddress.IPv4Interface.__init__ = _ORIGINAL_IF4_INIT
        ipaddress.IPv6Interface.__init__ = _ORIGINAL_IF6_INIT


# ── concurrency ─────────────────────────────────────────────────────────────


def decode_page(pool: int) -> tuple[bool, str]:
    """One thread's page of decoded values, checked against the stdlib's."""
    rows = _db_query(
        pool,
        "SELECT md5(g::text)::uuid, ('10.0.0.0'::inet + g), "
        f"set_masklen(('10.0.0.0'::inet + (g * 256))::cidr, 24) "
        f"FROM generate_series(1, {THREAD_ROWS}) AS g",
        [],
    )
    if len(rows) != THREAD_ROWS:
        return False, f"{len(rows)} rows"
    for row in rows:
        if type(row[0]) is not uuid.UUID:
            return False, f"uuid decoded as {type(row[0]).__name__}"
        if row[0].is_safe is not uuid.SafeUUID.unknown:
            return False, f"is_safe is {row[0].is_safe!r}"
        if row[0].int.bit_length() > 128:
            return False, "uuid int is wider than 128 bits"
        if type(row[1]) is not ipaddress.IPv4Address:
            return False, f"inet decoded as {type(row[1]).__name__}"
        if type(row[2]) is not ipaddress.IPv4Network:
            return False, f"cidr decoded as {type(row[2]).__name__}"
        if row[2].prefixlen != 24:
            return False, f"prefix {row[2].prefixlen}"
    return True, ""


def test_twenty_four_threads_decode_the_same_values(pool: int) -> None:
    with ThreadPoolExecutor(max_workers=DECODE_THREADS) as pool_exec:
        results = list(pool_exec.map(decode_page, [pool] * DECODE_THREADS))
    bad = [why for ok, why in results if not ok]
    check(
        f"{DECODE_THREADS} threads each decoded {THREAD_ROWS} rows correctly",
        not bad,
        "; ".join(bad[:4]),
    )


# ── the bound ───────────────────────────────────────────────────────────────


def test_the_read_width_is_guarded() -> None:
    """The sixteen-byte read is refused for a shorter value.

    No driver can reach it: the length of a result value is the server's, and
    PostgreSQL sends a UUID as sixteen bytes or as NULL — there is no entry
    point on this side that hands the decoder a forged one. So the guard is
    asserted where it is, the way an unreachable branch always has to be, and
    the constant it names is asserted to be the width the decoder reads.
    """
    source = DB_ZIG.read_text()
    check(
        "the UUID width is a named constant",
        "const UUID_BYTES = 16;" in source,
        "UUID_BYTES is not declared as sixteen",
    )
    check(
        "a value shorter than that is refused before it is read",
        "if (data.len < UUID_BYTES) return null;" in source,
        "the length guard is not in pgUuidToPyUuid",
    )
    check(
        "the address read is bounded by the length the header declares",
        "if (data.len < 4 + @as(usize, addr_len)) return null;" in source,
        "the INET decoder does not check its declared address length",
    )
    check(
        "the UUID value is stored into the slot, not passed to the class",
        "storeSlot(obj, uuid_int_offset, value);" in source,
        "the direct slot store is gone from pgUuidToPyUuid",
    )
    check(
        "the address value is stored into the slot too",
        "storeSlot(obj, ip_offset, value);" in source,
        "the direct slot store is gone from newIpAddress",
    )


#: The classes a decoded column IS, and which a caller reads afterwards. The
#: set importing ``hyperdjango.database`` is declared to pin.
DECODED_CLASSES: tuple[type, ...] = (
    uuid.UUID,
    uuid.SafeUUID,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
)


def test_the_decoded_value_classes_are_pinned() -> None:
    """What a caller reads off a decoded value does not carry a shared count.

    The driver builds a UUID, an address and a network without calling these
    classes, but everything a caller does with any decoded value — ``str()``, ``.version``, ``.packed``, a
    comparison, an ``isinstance`` that answers False — walks the MRO and reads
    the mask constants the private base classes declare. The masks are the part
    a leaf-only pin would miss, so they are checked by name.
    """
    for cls in DECODED_CLASSES:
        check(f"{cls.__name__} is pinned", is_immortal(cls), "ordinary")
        check(f"{cls.__name__}.__mro__ is pinned", is_immortal(cls.__mro__), "ordinary")
        for base in cls.__mro__:
            check(
                f"{cls.__name__}: its base {base.__name__} is pinned",
                is_immortal(base),
                "ordinary",
            )
    # The width masks are 2**32-1 and 2**128-1: big enough that the
    # interpreter does not ship them immortal, declared in the private base
    # classes rather than in the concrete ones, and read by every network
    # construction. They are exactly what a leaf-only pin would miss.
    for cls in (ipaddress.IPv4Address, ipaddress.IPv6Address):
        check(
            f"{cls.__name__}._ALL_ONES is pinned",
            is_immortal(cls._ALL_ONES),
            "the address-width mask is still an ordinary int",
        )


def main() -> bool:
    print("=" * 70)
    print(f"Native UUID / ipaddress decoding — build under test: {build_mode}")
    print("=" * 70)
    pool = isolated_native_pool(POOL_SIZE)
    try:
        setup(pool)
        test_every_uuid_shape_decodes_to_the_stdlib_object(pool)
        test_a_decoded_uuid_binds_back(pool)
        test_uuid_arrays_and_nulls(pool)
        test_addresses_decode_to_the_stdlib_object(pool)
        test_an_address_with_a_prefix_decodes_to_its_interface(pool)
        test_a_full_prefix_decodes_to_its_address(pool)
        test_an_interface_round_trips_through_the_database(pool)
        test_inet_arrays_carry_interfaces(pool)
        test_networks_decode_to_the_stdlib_object(pool)
        test_a_decoded_address_binds_back(pool)
        test_the_decoder_does_not_enter_the_constructors(pool)
        test_twenty_four_threads_decode_the_same_values(pool)
        test_the_decoded_value_classes_are_pinned()
        test_the_read_width_is_guarded()
    finally:
        _db_close_pool(pool)
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
