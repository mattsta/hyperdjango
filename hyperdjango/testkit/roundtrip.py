"""Round-trip audit: every value a platform codec takes comes back as itself, or is refused.

A codec here is any encode/decode pair the platform owns — a JSON writer and
its parser, a column type written as a parameter and read back, a model dumped
and validated, a token signed and verified, a custom field stored and loaded.
The rule it is held to has exactly two acceptable answers per value:

* **LOSSLESS** — the value that comes back is the value that went in: the same
  type, the same value, and every part of the value that makes it that value
  (a float's sign bit and NaN-ness, a Decimal's exponent, a datetime's UTC
  offset and ``fold``, a string's every code point).
* **REFUSED** — the codec raised an exception of a type it names, before or
  instead of producing anything.

Anything else is **CHANGED** — ``null`` for a NaN, ``"NaN"`` for a float, a
truncated microsecond, a dropped offset, ``"1.1"`` for ``Decimal("1.10")``, a
replaced surrogate — and is a failure whatever the kind, because a changed
value is a lie the caller cannot detect. A codec also declares the kinds it
CARRIES: for those, a refusal is a failure too.

A codec whose encoded form is untyped (JSON has no Decimal or datetime) states
how its documented textual form is read back — ``Decimal(text)``,
``coercion.parse_datetime(text)`` — inside its ``trip``. That typed read is the
proof that the text holds everything the value was; if it does not, the value
that comes back differs and the codec fails on it.

The corpus is bounded: no single value is larger than 64 KiB, and every value
is built once at import.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import ipaddress
import math
import uuid
import zoneinfo
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from hyperdjango.civil import zone_info
from hyperdjango.enums import IntEnum, StrEnum
from hyperdjango.validation.core.coercion import parse_datetime

from .harness import check

__all__ = [
    "CORPUS",
    "Codec",
    "Finding",
    "Kind",
    "Outcome",
    "Sample",
    "Value",
    "Colour",
    "Level",
    "audit",
    "difference",
    "jsonb_value_space",
    "lift_untyped",
    "run_audit",
    "samples_of",
]


class Colour(StrEnum):
    """A str-valued enum in the corpus."""

    RED = "red"
    NAN_LOOKALIKE = "NaN"


class Level(IntEnum):
    """An int-valued enum in the corpus."""

    LOW = 1
    HIGH = 2**40


type Scalar = (
    None
    | bool
    | int
    | float
    | str
    | bytes
    | decimal.Decimal
    | _dt.datetime
    | _dt.date
    | _dt.time
    | _dt.timedelta
    | uuid.UUID
    | ipaddress.IPv4Address
    | ipaddress.IPv6Address
    | ipaddress.IPv4Network
    | ipaddress.IPv6Network
    | ipaddress.IPv4Interface
    | ipaddress.IPv6Interface
    | Colour
    | Level
)
type Key = str | int | float | bool | None
type Value = (
    Scalar | list[Value] | tuple[Value, ...] | dict[Key, Value] | frozendict[Key, Value]
)


class Kind(StrEnum):
    NONE = "none"
    BOOL = "bool"
    INT = "int"  # fits a signed 32-bit integer
    INT64 = "int64"  # past 32 bits, inside the signed 64-bit range
    BIGINT = "bigint"  # outside the signed 64-bit range
    FLOAT = "float"
    NONFINITE = "nonfinite"  # NaN and the infinities
    STR = "str"
    STR_LARGE = "str_large"  # 64 KiB — past a size-bounded format's ceiling
    STR_NUL = "str_nul"  # holds U+0000, which PostgreSQL text cannot store
    # C0 controls other than NUL: ordinary text to a raw column or a JSON
    # document, refused by default by a model str field (Field allows them only
    # with allow_control_chars=True), so a model-backed codec does not carry it.
    STR_CONTROL = "str_control"
    SURROGATE = "surrogate"  # a str holding a lone surrogate — not encodable as UTF-8
    BYTES = "bytes"
    DECIMAL = "decimal"
    DECIMAL_SPECIAL = "decimal_special"  # NaN / sNaN / ±Infinity
    DATETIME = "datetime"
    DATETIME_AWARE = "datetime_aware"
    DATETIME_ZONED = "datetime_zoned"  # a ZoneInfo zone, not a fixed offset
    DATE = "date"
    TIME = "time"
    TIME_AWARE = "time_aware"
    TIMEDELTA = "timedelta"
    UUID = "uuid"
    IP = "ip"
    NETWORK = "network"
    # An address with a prefix shorter than its family's width (an INET value
    # such as 10.1.2.3/24): the prefix is part of the value.
    INTERFACE = "interface"
    ENUM = "enum"
    LIST = "list"
    NONFINITE_NESTED = "nonfinite_nested"  # a container holding NaN or an infinity
    TUPLE = "tuple"
    # PEP 814's immutable mapping, which is NOT a dict subclass. Its JSON form
    # is an object, so — like a tuple's array — it comes back as itself only
    # through a typed reader (a `frozendict[K, V]` field).
    FROZENDICT = "frozendict"
    DICT = "dict"
    DICT_NONSTR_KEY = "dict_nonstr_key"
    # Keys that are enum members: a typed `dict[SomeEnum, V]` reader restores
    # them. Held by the JSON family's own sample set, not the shared corpus.
    DICT_ENUM_KEY = "dict_enum_key"


@dataclass(frozen=True, slots=True)
class Sample:
    kind: Kind
    label: str
    value: Value


def _tz(hours: int, minutes: int = 0, seconds: int = 0) -> _dt.timezone:
    sign = -1 if hours < 0 else 1
    return _dt.timezone(
        sign * _dt.timedelta(hours=abs(hours), minutes=minutes, seconds=seconds)
    )


_LONG = "x" * 65536

CORPUS: tuple[Sample, ...] = (
    Sample(Kind.NONE, "None", None),
    Sample(Kind.BOOL, "True", True),
    Sample(Kind.BOOL, "False", False),
    Sample(Kind.INT, "0", 0),
    Sample(Kind.INT, "-1", -1),
    Sample(Kind.INT, "i32 max", 2**31 - 1),
    Sample(Kind.INT, "i32 min", -(2**31)),
    Sample(Kind.INT64, "2**31", 2**31),
    Sample(Kind.INT64, "2**53 + 1", 2**53 + 1),
    Sample(Kind.INT64, "i64 max", 2**63 - 1),
    Sample(Kind.INT64, "i64 min", -(2**63)),
    Sample(Kind.BIGINT, "2**64", 2**64),
    Sample(Kind.BIGINT, "-(10**40)", -(10**40)),
    Sample(Kind.FLOAT, "0.0", 0.0),
    Sample(Kind.FLOAT, "-0.0", -0.0),
    Sample(Kind.FLOAT, "0.1", 0.1),
    Sample(Kind.FLOAT, "1/3", 1 / 3),
    Sample(Kind.FLOAT, "1e16", 1e16),
    Sample(Kind.FLOAT, "1e-05", 1e-05),
    Sample(Kind.FLOAT, "123456.789", 123456.789),
    Sample(Kind.FLOAT, "max", 1.7976931348623157e308),
    Sample(Kind.FLOAT, "min normal", 2.2250738585072014e-308),
    Sample(Kind.FLOAT, "min subnormal", 5e-324),
    Sample(Kind.FLOAT, "2**53 as float", 9007199254740992.0),
    Sample(Kind.NONFINITE, "NaN", math.nan),
    Sample(Kind.NONFINITE, "Infinity", math.inf),
    Sample(Kind.NONFINITE, "-Infinity", -math.inf),
    Sample(Kind.STR, "empty", ""),
    Sample(Kind.STR, "ascii", "hello"),
    Sample(Kind.STR, "the text NaN", "NaN"),
    Sample(Kind.STR, "the text null", "null"),
    Sample(Kind.STR, "the text 1.10", "1.10"),
    Sample(Kind.STR_NUL, "NUL", "a\x00b"),
    Sample(Kind.STR_NUL, "C0 controls", "".join(chr(c) for c in range(32)) + "\x7f"),
    Sample(
        Kind.STR_CONTROL,
        "C0 controls but NUL",
        "".join(chr(c) for c in range(1, 32)) + "\x7f",
    ),
    Sample(Kind.STR, "the text {1,2}", "{1,2}"),
    Sample(Kind.STR, "the text {}", "{}"),
    Sample(Kind.STR, "quotes and backslash", "\"'\\/"),
    Sample(Kind.STR, "U+2028 U+2029", chr(0x2028) + chr(0x2029)),
    Sample(Kind.STR, "BOM", chr(0xFEFF) + "x"),
    Sample(Kind.STR, "non-BMP", "🎉𝄞"),
    Sample(Kind.STR, "combining", "e" + chr(0x301)),
    Sample(Kind.STR, "RTL", "שלום"),
    Sample(Kind.STR, "CJK", "日本語"),
    Sample(Kind.STR_LARGE, "64 KiB", _LONG),
    Sample(Kind.STR, "trailing space", "a "),
    Sample(Kind.SURROGATE, "lone high surrogate", "a\ud800b"),
    Sample(Kind.BYTES, "empty", b""),
    Sample(Kind.BYTES, "NUL and 0xff", b"\x00\xff"),
    Sample(Kind.BYTES, "not UTF-8", b"\xc3\x28\xa0\xa1"),
    Sample(Kind.BYTES, "every byte", bytes(range(256))),
    Sample(Kind.DECIMAL, "0", decimal.Decimal(0)),
    Sample(Kind.DECIMAL, "-0", decimal.Decimal("-0")),
    Sample(Kind.DECIMAL, "1.10 (scale 2)", decimal.Decimal("1.10")),
    Sample(Kind.DECIMAL, "-0.00", decimal.Decimal("-0.00")),
    Sample(
        Kind.DECIMAL,
        "40 significant digits",
        decimal.Decimal("123456789012345678901234567890.1234567890"),
    ),
    Sample(Kind.DECIMAL, "1E+30", decimal.Decimal("1E+30")),
    Sample(Kind.DECIMAL, "1E-30", decimal.Decimal("1E-30")),
    Sample(Kind.DECIMAL_SPECIAL, "NaN", decimal.Decimal("NaN")),
    Sample(Kind.DECIMAL_SPECIAL, "Infinity", decimal.Decimal("Infinity")),
    Sample(Kind.DECIMAL_SPECIAL, "-Infinity", decimal.Decimal("-Infinity")),
    Sample(Kind.DATETIME, "naive", _dt.datetime(2024, 2, 29, 12, 30, 45, 123456)),
    Sample(Kind.DATETIME, "naive year 1", _dt.datetime(1, 1, 1)),
    Sample(
        Kind.DATETIME, "naive year 9999", _dt.datetime(9999, 12, 31, 23, 59, 59, 999999)
    ),
    Sample(Kind.DATETIME, "naive fold=1", _dt.datetime(2024, 11, 3, 1, 30, fold=1)),
    Sample(
        Kind.DATETIME_AWARE,
        "UTC",
        _dt.datetime(2024, 2, 29, 12, 30, 45, 123456, tzinfo=_dt.UTC),
    ),
    Sample(
        Kind.DATETIME_AWARE,
        "+05:30",
        _dt.datetime(2024, 2, 29, 12, 30, 45, 1, tzinfo=_tz(5, 30)),
    ),
    Sample(Kind.DATETIME_AWARE, "-08:00", _dt.datetime(2000, 1, 1, tzinfo=_tz(-8))),
    Sample(
        Kind.DATETIME_AWARE,
        "+05:30:15 (seconds in the offset)",
        _dt.datetime(2024, 1, 1, tzinfo=_tz(5, 30, 15)),
    ),
    Sample(
        Kind.DATETIME_ZONED,
        "America/New_York, second 01:30 (fold=1)",
        _dt.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=zone_info("America/New_York")),
    ),
    Sample(Kind.DATE, "2024-02-29", _dt.date(2024, 2, 29)),
    Sample(Kind.DATE, "year 1", _dt.date(1, 1, 1)),
    Sample(Kind.DATE, "year 9999", _dt.date(9999, 12, 31)),
    Sample(Kind.TIME, "midnight", _dt.time(0, 0)),
    Sample(Kind.TIME, "last microsecond", _dt.time(23, 59, 59, 999999)),
    Sample(Kind.TIME_AWARE, "+05:30", _dt.time(12, 0, tzinfo=_tz(5, 30))),
    Sample(Kind.TIMEDELTA, "0", _dt.timedelta(0)),
    Sample(Kind.TIMEDELTA, "-1 µs", _dt.timedelta(microseconds=-1)),
    Sample(Kind.TIMEDELTA, "1 day 1 µs", _dt.timedelta(days=1, microseconds=1)),
    Sample(Kind.TIMEDELTA, "-1 day +1 s", _dt.timedelta(days=-1, seconds=1)),
    Sample(Kind.TIMEDELTA, "max", _dt.timedelta.max),
    Sample(Kind.UUID, "nil", uuid.UUID(int=0)),
    Sample(Kind.UUID, "max", uuid.UUID(int=2**128 - 1)),
    Sample(Kind.UUID, "v4", uuid.UUID("7d444840-9dc0-11d1-b245-5ffdce74fad2")),
    Sample(Kind.IP, "IPv4", ipaddress.IPv4Address("192.0.2.1")),
    Sample(Kind.IP, "IPv6", ipaddress.IPv6Address("2001:db8::1")),
    Sample(Kind.NETWORK, "IPv4 /24", ipaddress.IPv4Network("192.0.2.0/24")),
    Sample(Kind.NETWORK, "IPv6 /64", ipaddress.IPv6Network("2001:db8::/64")),
    Sample(Kind.INTERFACE, "IPv4 /24", ipaddress.IPv4Interface("192.0.2.33/24")),
    Sample(
        Kind.INTERFACE, "IPv6 /64", ipaddress.IPv6Interface("2001:db8::dead:beef/64")
    ),
    Sample(Kind.ENUM, "StrEnum", Colour.RED),
    Sample(Kind.ENUM, "StrEnum valued NaN", Colour.NAN_LOOKALIKE),
    Sample(Kind.ENUM, "IntEnum past 2**32", Level.HIGH),
    Sample(Kind.LIST, "empty", []),
    Sample(Kind.LIST, "mixed", [1, 1.5, "a", None, True, [2], {"k": "v"}]),
    Sample(Kind.NONFINITE_NESTED, "list", [math.nan, math.inf, -math.inf]),
    Sample(Kind.LIST, "floats that look integral", [1.0, -0.0, 2.0]),
    Sample(
        Kind.LIST, "strings that look like literals", ["1", "true", "null", "NaN", ""]
    ),
    Sample(Kind.LIST, "ints and a big int", [1, 2**40, 10**30]),
    Sample(Kind.LIST, "nested 64 deep", _nest := [[]]),
    Sample(Kind.TUPLE, "pair", (1, "a")),
    Sample(Kind.FROZENDICT, "empty", frozendict()),
    Sample(Kind.FROZENDICT, "str keys", frozendict({"a": 1, "b": "x"})),
    Sample(Kind.DICT, "empty", {}),
    Sample(Kind.DICT, "nested", {"a": {"b": [1, {"c": None}]}, "": 0, "é": "ü"}),
    Sample(Kind.DICT, "values that look like tokens", {"n": "NaN", "i": "Infinity"}),
    Sample(Kind.NONFINITE_NESTED, "dict", {"n": math.nan, "i": math.inf}),
    Sample(Kind.DICT_NONSTR_KEY, "int key", {1: "a"}),
    Sample(Kind.DICT_NONSTR_KEY, "float key", {1.5: "a"}),
    Sample(Kind.DICT_NONSTR_KEY, "None key", {None: "a"}),
    Sample(Kind.DICT_NONSTR_KEY, "bool key", {True: "a"}),
)

# Deepen the nested sample in place: 64 levels, built once.
_inner = _nest
for _ in range(63):
    _next: list[Value] = []
    _inner.append(_next)
    _inner = _next


def samples_of(*kinds: Kind) -> tuple[Sample, ...]:
    """The corpus restricted to ``kinds``."""
    wanted = frozenset(kinds)
    return tuple(s for s in CORPUS if s.kind in wanted)


# ── Comparison ───────────────────────────────────────────────────────────────


def _describe(v: Value) -> str:
    text = repr(v)
    return text if len(text) <= 120 else text[:117] + "..."


def difference(want: Value, got: Value) -> str | None:
    """None when ``got`` is ``want`` in every part that makes it that value.

    Types must match exactly (``bool`` is not ``int``, a ``StrEnum`` member is
    not its ``str``, a ``list`` is not a ``tuple``). Floats compare NaN-ness and
    the sign bit. Decimals compare with ``compare_total``, so the exponent and
    the NaN kind count. Datetimes and times compare the wall clock and the UTC
    offset; a ``ZoneInfo`` zone must come back as the same zone, and only then
    does ``fold`` count — on a naive or fixed-offset value Python's own
    equality ignores it, because it selects nothing.
    """
    if type(want) is not type(got):
        return (
            f"type {type(want).__name__} became {type(got).__name__}: "
            f"{_describe(want)} → {_describe(got)}"
        )
    match want:
        case float():
            assert isinstance(got, float)
            if math.isnan(want) and math.isnan(got):
                return None
            if want != got or math.copysign(1.0, want) != math.copysign(1.0, got):
                return f"{want!r} → {got!r}"
            return None
        case decimal.Decimal():
            assert isinstance(got, decimal.Decimal)
            if want.compare_total(got) != 0:
                return f"Decimal {want!s} → {got!s}"
            return None
        case _dt.datetime():
            assert isinstance(got, _dt.datetime)
            if (
                want.replace(tzinfo=None) != got.replace(tzinfo=None)
                or want.utcoffset() != got.utcoffset()
            ):
                return f"{want.isoformat()} → {got.isoformat()}"
            if isinstance(want.tzinfo, zoneinfo.ZoneInfo):
                if (
                    not isinstance(got.tzinfo, zoneinfo.ZoneInfo)
                    or got.tzinfo.key != want.tzinfo.key
                ):
                    return f"zone {want.tzinfo.key} → {got.tzinfo!r} (same instant, zone lost)"
                if want.fold != got.fold:
                    return f"fold {want.fold} → {got.fold}"
            return None
        case _dt.time():
            assert isinstance(got, _dt.time)
            if (
                want.replace(tzinfo=None) != got.replace(tzinfo=None)
                or want.utcoffset() != got.utcoffset()
            ):
                return f"{want.isoformat()} → {got.isoformat()}"
            return None
        case list() | tuple():
            assert isinstance(got, (list, tuple))
            if len(want) != len(got):
                return f"length {len(want)} → {len(got)}"
            for i, (w, g) in enumerate(zip(want, got, strict=True)):
                d = difference(w, g)
                if d is not None:
                    return f"[{i}] {d}"
            return None
        case dict() | frozendict():
            assert isinstance(got, (dict, frozendict))
            # Order is not part of a dict's value (dict equality ignores it and
            # jsonb stores keys sorted); every key and its type are. The same
            # holds for a frozendict, whose exact type was compared above.
            got_types = {k: type(k) for k in got}
            if set(want) != set(got) or any(got_types[k] is not type(k) for k in want):
                return f"keys {list(want)!r} → {list(got)!r}"
            for k in want:
                d = difference(want[k], got[k])
                if d is not None:
                    return f"[{k!r}] {d}"
            return None
        case _:
            if want != got:
                return f"{_describe(want)} → {_describe(got)}"
            return None


# ── Codecs and the audit ─────────────────────────────────────────────────────


class Outcome(StrEnum):
    LOSSLESS = "lossless"
    REFUSED = "refused"
    CHANGED = "changed"
    CRASHED = "crashed"  # raised something that is not one of its named refusals


@dataclass(frozen=True, slots=True)
class Codec:
    """One platform encode/decode pair under audit.

    ``trip`` encodes the sample's value and decodes it with the platform's own
    reader, returning what came back. ``carries`` are the kinds the codec
    promises to carry: refusing one of them is a failure. ``refusals`` are the
    exception types that count as a named, loud refusal; anything else raised
    is a crash. ``covers`` names the source entry points (``path:qualname``)
    this codec exercises, for the coverage gate.
    """

    name: str
    trip: Callable[[Sample], Value]
    carries: frozenset[Kind]
    covers: tuple[str, ...]
    refusals: tuple[type[BaseException], ...] = (TypeError, ValueError, OverflowError)
    kinds: frozenset[Kind] = field(default_factory=lambda: frozenset(Kind))


@dataclass(frozen=True, slots=True)
class Finding:
    codec: str
    sample: Sample
    outcome: Outcome
    detail: str

    @property
    def failed(self) -> bool:
        return self.outcome in (Outcome.CHANGED, Outcome.CRASHED)

    def title(self) -> str:
        return f"{self.codec}: {self.sample.kind} {self.sample.label}"


def audit(codec: Codec, corpus: Iterable[Sample] = CORPUS) -> list[Finding]:
    """Run ``codec`` over every sample of a kind it takes; one finding per sample.

    A finding fails when the value came back changed, the codec raised
    something it does not name as a refusal, or it refused a kind it carries.
    """
    findings: list[Finding] = []
    for sample in corpus:
        if sample.kind not in codec.kinds:
            continue
        try:
            got = codec.trip(sample)
        # blind-except: a named refusal is one of the two answers; recorded, never dropped
        except codec.refusals as exc:
            outcome = (
                Outcome.CHANGED if sample.kind in codec.carries else Outcome.REFUSED
            )
            detail = f"refused a kind it carries: {type(exc).__name__}: {exc}"
            if outcome is Outcome.REFUSED:
                detail = f"{type(exc).__name__}: {exc}"
            findings.append(Finding(codec.name, sample, outcome, detail[:300]))
            continue
        # blind-except: an unnamed raise is recorded CRASHED, which fails the audit
        except Exception as exc:  # noqa: BLE001 — the answer under audit
            findings.append(
                Finding(
                    codec.name,
                    sample,
                    Outcome.CRASHED,
                    f"{type(exc).__name__}: {exc}"[:300],
                )
            )
            continue
        diff = difference(sample.value, got)
        if diff is None:
            findings.append(Finding(codec.name, sample, Outcome.LOSSLESS, ""))
        else:
            findings.append(Finding(codec.name, sample, Outcome.CHANGED, diff[:300]))
    return findings


def run_audit(
    codecs: Iterable[Codec],
    known_open: Mapping[tuple[str, Kind], str] | None = None,
    corpus: Iterable[Sample] = CORPUS,
) -> None:
    """Audit every codec and record one check per failing value.

    ``known_open`` maps ``(codec name, kind)`` to the plan row that owns a
    failure not fixed yet. Such a failure prints ``OPEN <row>`` and does not
    fail the file — but an entry whose codec and kind now pass everywhere
    fails it, so the table cannot outlive the defect it names.
    """
    known = dict(known_open or {})
    corpus = tuple(corpus)
    still_open: set[tuple[str, Kind]] = set()
    for codec in codecs:
        print(f"\n── {codec.name} ──")
        findings = audit(codec, corpus)
        failed = 0
        for f in findings:
            if not f.failed:
                continue
            row = known.get((codec.name, f.sample.kind))
            if row is not None:
                still_open.add((codec.name, f.sample.kind))
                print(f"  OPEN  {row}  {f.title()}  {f.outcome}: {f.detail}")
                continue
            failed += 1
            check(f.title(), False, f"{f.outcome}: {f.detail}")
        lossless = sum(1 for f in findings if f.outcome is Outcome.LOSSLESS)
        refused = sum(1 for f in findings if f.outcome is Outcome.REFUSED)
        check(
            f"{codec.name}: every value lossless or refused by name "
            f"({lossless} lossless, {refused} refused)",
            failed == 0,
            f"{failed} changed or crashed",
        )
    for key, row in known.items():
        check(
            f"known-open {row} still fails for {key[0]} / {key[1]}",
            key in still_open,
            "it passes now — remove the entry and close the row",
        )


def lift_untyped(sample: Sample, decoded: Value) -> Value:
    """Read an untyped JSON value back as the sample's own type, by the reader
    the platform documents for that type's JSON text.

    JSON has no Decimal, datetime, UUID, address, enum, tuple, frozendict or bytes; the
    platform writes each as its documented text (``str(Decimal)``, ISO 8601
    with the RFC 9557 zone name for a ZoneInfo datetime, the canonical UUID
    and address forms, the enum's value, an array, an object, UTF-8
    text) and a typed reader restores it. Running that reader here is what
    proves the text held the whole value — a value it cannot restore comes
    back different and the codec fails on it. A value already of a JSON-native
    type is returned as it is.
    """
    want = sample.value
    match sample.kind:
        case Kind.TUPLE if isinstance(decoded, list):
            return tuple(decoded)
        case Kind.FROZENDICT if isinstance(decoded, dict):
            return frozendict(decoded)
        case Kind.DECIMAL | Kind.DECIMAL_SPECIAL if isinstance(decoded, str):
            return decimal.Decimal(decoded)
        case Kind.DATETIME | Kind.DATETIME_AWARE | Kind.DATETIME_ZONED if isinstance(
            decoded, str
        ):
            return parse_datetime(decoded)
        case Kind.DATE if isinstance(decoded, str):
            return _dt.date.fromisoformat(decoded)
        case Kind.TIME | Kind.TIME_AWARE if isinstance(decoded, str):
            return _dt.time.fromisoformat(decoded)
        case Kind.UUID if isinstance(decoded, str):
            return uuid.UUID(decoded)
        case Kind.IP if isinstance(decoded, str):
            return ipaddress.ip_address(decoded)
        case Kind.NETWORK if isinstance(decoded, str):
            return ipaddress.ip_network(decoded)
        case Kind.INTERFACE if isinstance(decoded, str):
            return ipaddress.ip_interface(decoded)
        case Kind.ENUM if isinstance(want, (Colour, Level)) and not isinstance(
            decoded, type(want)
        ):
            return type(want)(decoded)
        case Kind.BYTES if isinstance(decoded, str):
            return decoded.encode("utf-8")
    return decoded


def jsonb_value_space(value: Value) -> Value:
    """What a ``jsonb`` document holds for ``value`` — its documented value space.

    jsonb stores a JSON number as ``numeric``, and the platform reads a number
    back by its text: digits alone are an int, a fraction or an exponent a
    float. So ``-0.0`` reads ``0.0`` (numeric has no negative zero), an
    integral float written in exponent form (``1e+16``) reads back an int
    (numeric prints it as digits), and a Decimal reads back as the JSON number
    its text spells. Nothing else about the document may change. (A ``json``
    column keeps the text and is exempt.)
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if value == 0.0:
            return 0.0
        if math.isfinite(value) and value == int(value) and "e" in repr(value):
            # numeric holds the decimal the float's text spells, not the
            # float's binary value: 1.7976931348623157e+308 is 17976931348623157
            # followed by 292 zeros.
            return int(decimal.Decimal(repr(value)))
        return value
    if isinstance(value, decimal.Decimal) and value.is_finite():
        text = str(value)
        if "E" in text or "e" in text:
            return int(value) if value == value.to_integral_value() else float(value)
        if "." in text:
            as_float = float(value)
            return 0.0 if as_float == 0.0 else as_float
        return int(value)
    if isinstance(value, list):
        return [jsonb_value_space(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonb_value_space(v) for k, v in value.items()}
    return value
