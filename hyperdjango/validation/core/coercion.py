"""Lax coercion for the typed scalar fields, and the JSON forms they read back.

A model field annotated ``Decimal``, ``datetime``, ``date``, ``time``,
``timedelta``, ``UUID``, an ``ipaddress`` address or network, ``tuple`` or a
``dict`` whose key type is not ``str`` used to accept ANY value: the validator's
type check had no arm for the type, so ``value: datetime`` held the string
``"garbage"`` and a model read back from its own JSON held the ISO text instead
of the datetime. This module is the one table both validators consult — the
Python closure calls a coercer directly, the native init calls the same
callable for any value whose type is not exactly the declared class — so the
two cannot disagree about what a field accepts.

Every coercer follows one rule. An instance of the declared type is returned
unchanged; the inputs listed on the coercer are converted; anything else raises
``ValueError`` whose text names the type, which the caller turns into the
field's ``ValidationError``.

The JSON forms these coercions read back are written by
``BaseModel._serialize_for_json`` and, byte for byte, by the native model writer
(``zig/src/json_writer.zig`` ``Mode.model``): a Decimal is ``str(value)``, a
date/time/datetime its ``isoformat()``, a timedelta its ISO 8601 duration
(:func:`format_duration`), a UUID or address its ``str``, a tuple a list, a
``frozendict`` (PEP 814, a field type here like ``tuple``) the object of its
items.

A datetime whose ``tzinfo`` is a ``zoneinfo.ZoneInfo`` is its ``isoformat()``
followed by the RFC 9557 zone suffix, ``2024-11-03T01:30:00-05:00[America/New_York]``
(:func:`format_datetime`): the offset alone keeps the instant but loses the
zone, so a reader got a fixed-offset datetime back. :func:`parse_datetime`
reads the suffix back to that ``ZoneInfo`` and uses the offset to pick the
``fold`` of a repeated wall time. A zone with no name the reader can load —
a keyless ``ZoneInfo``, or a tzinfo that is neither ``datetime.timezone`` nor
``ZoneInfo`` (pytz, dateutil) — is refused rather than written as a fixed
offset, and so is a time in a ``ZoneInfo`` zone, whose offset is undefined
without a date (:func:`format_time`).
"""

from __future__ import annotations

import datetime
import enum
import ipaddress
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from hyperdjango._hyperdjango_native import _iso_text
from hyperdjango.civil import zone_info
from hyperdjango.immortal import bind, immortal

# The value a validator is handed is whatever its caller passed: a coercer's
# input is the one place in the engine where the type is genuinely unknown, so
# ``object`` is the honest annotation at this boundary.
type Incoming = object
type Coerce = Callable[[Incoming], Incoming]


def _refuse(expected: str, value: Incoming) -> ValueError:
    return ValueError(
        f"Expected {expected}, got {type(value).__name__}: {value!r}"[:200]
    )


# ── ISO 8601 durations ──────────────────────────────────────────────────────

_DURATION_RE = immortal(
    re.compile(
        r"([-+])?P"
        r"(?:([0-9]+)W)?"
        r"(?:([0-9]+)D)?"
        r"(?:T"
        r"(?:([0-9]+)H)?"
        r"(?:([0-9]+)M)?"
        r"(?:([0-9]+)(?:[.,]([0-9]{1,6}))?S)?"
        r")?"
    )
)


def format_duration(value: datetime.timedelta) -> str:
    """A timedelta as its ISO 8601 duration, exact to the microsecond.

    Days, then a ``T`` part with only the non-zero hours, minutes and seconds;
    the fraction is the microseconds with trailing zeros dropped; zero is
    ``PT0S``; a negative value is ``-`` followed by the duration of its
    magnitude (``-PT0.000001S``). No years or months, whose length a reader
    would have to guess. The native model writer produces the same bytes
    (``time_ops.formatIsoDuration``).
    """
    total = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total < 0 else ""
    all_seconds, micros = divmod(abs(total), 1_000_000)
    days, in_day = divmod(all_seconds, 86_400)
    hours, rest = divmod(in_day, 3_600)
    minutes, seconds = divmod(rest, 60)
    parts = [sign, "P"]
    if days:
        parts.append(f"{days}D")
    if in_day or micros:
        parts.append("T")
        if hours:
            parts.append(f"{hours}H")
        if minutes:
            parts.append(f"{minutes}M")
        if seconds or micros:
            parts.append(str(seconds))
            if micros:
                # zfill, not a format spec: see hyperdjango.padded.
                parts.append("." + str(micros).zfill(6).rstrip("0"))
            parts.append("S")
    elif not days:
        parts.append("T0S")
    return "".join(parts)


def parse_duration(text: str) -> datetime.timedelta:
    """Read an ISO 8601 duration back as a timedelta.

    Accepts the form :func:`format_duration` writes and the week, day, hour,
    minute and second designators around it, with an optional sign and a
    fraction of up to six digits on the seconds. Years and months are refused:
    their length is not fixed, so no timedelta is exactly them.
    """
    match = _DURATION_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"Invalid ISO 8601 duration: {text!r}"[:200])
    sign, weeks, days, hours, minutes, seconds, fraction = match.groups()
    has_time = "T" in text
    time_parts = (hours, minutes, seconds)
    if all(p is None for p in (weeks, days, *time_parts)) or (
        has_time and all(p is None for p in time_parts)
    ):
        raise ValueError(f"Invalid ISO 8601 duration: {text!r}"[:200])
    try:
        delta = datetime.timedelta(
            weeks=int(weeks or 0),
            days=int(days or 0),
            hours=int(hours or 0),
            minutes=int(minutes or 0),
            seconds=int(seconds or 0),
            microseconds=int((fraction or "").ljust(6, "0")),
        )
    except OverflowError as exc:
        raise ValueError(f"Duration out of range: {text!r}"[:200]) from exc
    return -delta if sign == "-" else delta


# ── ISO 8601 datetimes with an RFC 9557 zone suffix ────────────────────────


class ZoneSuffixError(ValueError):
    """An RFC 9557 zone suffix the datetime text cannot be read back with: an
    unknown zone, no offset in front of it, or an offset the zone never has at
    that wall time. A ValueError, so every caller that refuses bad datetime
    text refuses this too; its own class so a coercer can keep the reason."""


def format_datetime(value: datetime.datetime) -> str:
    """A datetime as ISO 8601 text that reads back as the same datetime.

    ``isoformat()``, plus — for a ``zoneinfo.ZoneInfo`` zone — the RFC 9557
    suffix naming the zone: ``2024-11-03T01:30:00-05:00[America/New_York]``.
    The offset states the instant and, at a repeated wall time, which of the
    two it is (the ``fold``); the suffix states the zone the offset belongs
    to. A naive or fixed-offset (``datetime.timezone``) datetime is its
    ``isoformat()`` unchanged. Every other zone is refused rather than
    written as a fixed offset that reads back as a different tzinfo: a
    ``ZoneInfo`` built from a file has no key and so no name to write, and a
    tzinfo of any other class (pytz, dateutil, a hand-written one) has no
    name the reader can load — the platform's zone identity is ``ZoneInfo``.
    The native JSON writer refuses the same values with the same text.

    Written natively (``_iso_text``, ``zig/src/json_writer.zig``): CPython's
    ``isoformat()`` formats every number through libc ``sprintf``, which takes
    the process-wide locale lock, so every thread formatting a timestamp queued
    on it. The text of the value's ``isoformat()`` is made first and its zone
    judged after, in that order, so a value wrong twice over is refused for the
    reason it always was; a subclass is asked for its own ``isoformat()``.
    """
    return _iso_text(value)


def format_time(value: datetime.time) -> str:
    """A time as ISO 8601 text that reads back as the same time.

    A naive time, or one whose tzinfo is a fixed-offset ``datetime.timezone``,
    is its ``isoformat()``, which ``time.fromisoformat`` reads back. A time in
    a ``zoneinfo.ZoneInfo`` zone is refused: a time has no date, so the
    zone's offset at it is undefined and ``isoformat()`` writes none — the
    zone would be silently dropped. A tzinfo of any other class is refused
    for the reason :func:`format_datetime` gives. The native JSON writer
    refuses the same values with the same text. Written natively, like
    :func:`format_datetime`; the zone is judged before any text is made.
    """
    return _iso_text(value)


def format_date(value: datetime.date) -> str:
    """A date as its ``isoformat()`` text, ``YYYY-MM-DD`` — written natively,
    like :func:`format_datetime`, off the locale lock ``isoformat()`` takes."""
    return _iso_text(value)


def parse_datetime(text: str) -> datetime.datetime:
    """Read ISO 8601 datetime text back, with an optional RFC 9557 zone suffix.

    Without a suffix this is ``datetime.fromisoformat``. With one
    (``…-05:00[America/New_York]``) the text before it must carry a UTC
    offset — a suffix on a naive or date-only text is refused — and the zone
    must be one ``zoneinfo`` knows. The wall time is attached to that zone
    with the ``fold`` whose offset is the written one; an offset the zone
    never has at that wall time is refused by name, never adjusted.
    """
    base = text
    key: str | None = None
    if text.endswith("]"):
        open_at = text.rfind("[")
        if open_at < 0:
            raise ValueError(f"Invalid ISO 8601 datetime: {text!r}"[:200])
        base = text[:open_at]
        key = text[open_at + 1 : -1]
    try:
        value = datetime.datetime.fromisoformat(base)
    except ValueError:
        raise ValueError(f"Invalid ISO 8601 datetime: {text!r}"[:200]) from None
    if key is None:
        return value
    offset = value.utcoffset()
    if offset is None:
        raise ZoneSuffixError(
            f"a zone suffix needs the UTC offset the time was written with: {text!r}"[
                :200
            ]
        )
    try:
        zone = zone_info(key)
    except ValueError:
        raise ZoneSuffixError(f"Unknown time zone {key!r} in {text!r}"[:200]) from None
    wall = value.replace(tzinfo=None)
    for fold in (0, 1):
        zoned = wall.replace(tzinfo=zone, fold=fold)
        if zoned.utcoffset() == offset:
            return zoned
    raise ZoneSuffixError(
        f"{key} is never at UTC offset {value.strftime('%:z')} "
        f"at wall time {wall.isoformat()}: {text!r}"[:200]
    )


# ── The coercers ────────────────────────────────────────────────────────────


def coerce_decimal(value: Incoming) -> Decimal:
    """Decimal as is; int (not bool) → ``Decimal(int)``; str → ``Decimal(str)``;
    float → ``Decimal(repr(float))``, the shortest text that is that float."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise _refuse("Decimal", value)
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            raise _refuse("Decimal", value) from None
    if isinstance(value, float):
        return Decimal(repr(value))
    raise _refuse("Decimal", value)


def coerce_datetime(value: Incoming) -> datetime.datetime:
    """datetime as is; str → :func:`parse_datetime` (ISO 8601, with an optional
    RFC 9557 zone suffix). No numeric timestamps."""
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, str):
        try:
            return parse_datetime(value)
        except ZoneSuffixError as exc:
            raise ValueError(f"Expected datetime: {exc}"[:200]) from None
        except ValueError:
            raise _refuse("datetime", value) from None
    raise _refuse("datetime", value)


def coerce_date(value: Incoming) -> datetime.date:
    """date as is; str → ``date.fromisoformat``. A datetime is refused: it is a
    date subclass, and taking it would silently drop the time."""
    if isinstance(value, datetime.datetime):
        raise _refuse("date (a datetime would lose its time)", value)
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            raise _refuse("date", value) from None
    raise _refuse("date", value)


def coerce_time(value: Incoming) -> datetime.time:
    """time as is; str → ``time.fromisoformat``."""
    if isinstance(value, datetime.time):
        return value
    if isinstance(value, str):
        try:
            return datetime.time.fromisoformat(value)
        except ValueError:
            raise _refuse("time", value) from None
    raise _refuse("time", value)


def coerce_timedelta(value: Incoming) -> datetime.timedelta:
    """timedelta as is; str → ISO 8601 duration; int/float (not bool) → seconds."""
    if isinstance(value, datetime.timedelta):
        return value
    if isinstance(value, str):
        return parse_duration(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.timedelta(seconds=value)
        except OverflowError, ValueError:
            raise _refuse("timedelta", value) from None
    raise _refuse("timedelta", value)


def coerce_uuid(value: Incoming) -> uuid.UUID:
    """UUID as is; str → ``uuid.UUID(str)``."""
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            raise _refuse("UUID", value) from None
    raise _refuse("UUID", value)


type IpType = type[
    ipaddress.IPv4Address
    | ipaddress.IPv6Address
    | ipaddress.IPv4Network
    | ipaddress.IPv6Network
    | ipaddress.IPv4Interface
    | ipaddress.IPv6Interface
]


def _coerce_ip(cls: IpType, name: str, value: Incoming) -> Incoming:
    """An instance of exactly this address/network class as is (or a subclass
    of it); str → the class's own constructor."""
    if isinstance(value, cls):
        return value
    if isinstance(value, str):
        try:
            return cls(value)
        except ValueError:
            raise _refuse(name, value) from None
    raise _refuse(name, value)


def _ip_coercer(cls: IpType) -> Coerce:
    """An instance of exactly this address/network class as is (or a subclass
    of it); str → the class's own constructor."""
    return bind(_coerce_ip, cls, cls.__name__)


def coerce_tuple(value: Incoming) -> tuple[Incoming, ...]:
    """tuple as is; list → ``tuple(list)`` (JSON has only arrays)."""
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    raise _refuse("tuple", value)


def coerce_frozendict(value: Incoming) -> frozendict[Incoming, Incoming]:
    """frozendict as is; dict → ``frozendict(dict)`` (JSON has only objects,
    and a frozendict's JSON form is the object of its items)."""
    if isinstance(value, frozendict):
        return value
    if isinstance(value, dict):
        return frozendict(value)
    raise _refuse("frozendict", value)


def coerce_bytes(value: Incoming) -> bytes:
    """bytes as is; str → its UTF-8 encoding, the form a bytes field's JSON
    text holds. A str with a lone surrogate has no UTF-8 encoding."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        try:
            return value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(
                "Expected bytes, got a str with no UTF-8 encoding"
            ) from None
    raise ValueError(f"Expected bytes, got {type(value).__name__}")


# ── Dict keys ───────────────────────────────────────────────────────────────

_INT_KEY_RE = immortal(re.compile(r"[-+]?[0-9]+"))


def _int_key(key: Incoming) -> Incoming:
    if isinstance(key, str):
        if _INT_KEY_RE.fullmatch(key) is None:
            raise _refuse("int key", key)
        return int(key)
    if isinstance(key, int) and not isinstance(key, bool):
        return key
    raise _refuse("int key", key)


def _float_key(key: Incoming) -> Incoming:
    if isinstance(key, str):
        try:
            return float(key)
        except ValueError:
            raise _refuse("float key", key) from None
    if isinstance(key, float):
        return key
    if isinstance(key, int) and not isinstance(key, bool):
        return float(key)
    raise _refuse("float key", key)


def _bool_key(key: Incoming) -> Incoming:
    if isinstance(key, bool):
        return key
    if key == "true":
        return True
    if key == "false":
        return False
    raise _refuse("bool key ('true' or 'false')", key)


# The key types whose JSON text is a string that has to be read back as the
# key: JSON object keys are always strings.
_KEY_COERCERS: frozendict[type, Coerce] = frozendict(
    {
        int: _int_key,
        float: _float_key,
        bool: _bool_key,
        Decimal: coerce_decimal,
        uuid.UUID: coerce_uuid,
    }
)


def json_key_text(key: Incoming) -> str | None:
    """The JSON object-key text of a key one of the key coercers above reads
    back, or None for any other key.

    An int is its decimal digits, a bool ``true``/``false``, a float its
    ``repr`` (``NaN``, ``Infinity`` and ``-Infinity`` for the non-finite
    ones, which ``float()`` reads back), a Decimal or UUID its ``str``. The
    types are exact for the scalars: an IntEnum key's text would read back as
    a plain int. The native model writer spells the same keys the same way
    (``json_writer.zig`` ``jsonWriteScalarKey``).
    """
    kind = type(key)
    if kind is bool:
        return "true" if key else "false"
    if kind is int:
        return repr(key)
    if kind is float and isinstance(key, float):
        if math.isnan(key):
            return "NaN"
        if math.isinf(key):
            return "Infinity" if key > 0 else "-Infinity"
        return repr(key)
    if isinstance(key, (Decimal, uuid.UUID)):
        return str(key)
    return None


def _enum_key_texts(enum_cls: enum.EnumType) -> dict[str, enum.Enum] | None:
    """Each member of ``enum_cls`` by the JSON object-key text of its value —
    a str value as itself, any other value as :func:`json_key_text` spells
    it — or None when some value has no such text or two members share one,
    so a key's text could not name exactly one member."""
    texts: dict[str, enum.Enum] = {}
    for member in enum_cls:
        value = member.value
        text = value if type(value) is str else json_key_text(value)
        if text is None or text in texts:
            return None
        texts[text] = member
    return texts


def _coerce_enum_key(
    enum_cls: enum.EnumType, texts: dict[str, enum.Enum], expected: str, key: Incoming
) -> Incoming:
    """A member as is; its value's key text → that member; any other value
    the enum's own constructor takes (the raw value) → its member."""
    if isinstance(key, enum_cls):
        return key
    if isinstance(key, str):
        member = texts.get(key)
        if member is not None:
            return member
    try:
        return enum_cls(key)
    except ValueError, TypeError:
        raise _refuse(expected, key) from None


def _enum_key_coercer(enum_cls: enum.EnumType, texts: dict[str, enum.Enum]) -> Coerce:
    """A member as is; its value's key text → that member; any other value
    the enum's own constructor takes (the raw value) → its member."""
    for text, member in texts.items():
        immortal(text)
        immortal(member)
    return bind(_coerce_enum_key, enum_cls, texts, f"{enum_cls.__name__} key")


def spelled_key_text(key: Incoming, key_type: type) -> str | None:
    """The JSON object-key text of ``key`` under a ``dict[key_type, V]`` field
    whose reader coerces the text back (:func:`dict_key_coercer` answers for
    ``key_type``), or None when the key has none there.

    An enum key type takes a member of exactly that enum, spelled as its
    value's text — which the enum key coercer maps back to the member; every
    other key type is :func:`json_key_text`, whose exact scalar checks keep an
    IntEnum key under ``dict[int, V]`` from being spelled as a plain int.
    """
    if isinstance(key_type, enum.EnumType):
        if not isinstance(key, key_type):
            return None
        value = key.value
        return value if type(value) is str else json_key_text(value)
    return json_key_text(key)


def key_coercer(key_type: type) -> Coerce | None:
    """The coercer for ONE key of a ``dict[K, V]`` field whose keys need
    reading back, or None when K is ``str`` (or any type with no key rule).

    K is int, float, bool, Decimal or UUID, or an enum whose every member's
    value has a distinct key text (:func:`spelled_key_text`) — a StrEnum, an
    IntEnum — so a key read back from JSON text is the member, not its text."""
    coerce_key = _KEY_COERCERS.get(key_type)
    if coerce_key is None and isinstance(key_type, enum.EnumType):
        texts = _enum_key_texts(key_type)
        if texts is not None:
            coerce_key = _enum_key_coercer(key_type, texts)
    return coerce_key


def dict_key_coercer(key_type: type) -> Coerce | None:
    """The coercer for a ``dict[K, V]`` field whose keys need reading back and
    whose values need nothing, or None when K has no key rule
    (:func:`key_coercer`). A field whose values need reading too is built by
    the model's container coercer, which uses the same key rule."""
    coerce_key = key_coercer(key_type)
    if coerce_key is None:
        return None
    return bind(_coerce_dict_keys, coerce_key)


def _coerce_dict_keys(coerce_key: Coerce, value: Incoming) -> Incoming:
    """A ``dict[K, V]`` value whose keys are read back and values left as is.
    A frozendict is a mapping like a dict and is read into the dict the field
    declares."""
    if not isinstance(value, (dict, frozendict)):
        raise _refuse("dict", value)
    return {coerce_key(k): v for k, v in value.items()}


# ── The table ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LaxCoercion:
    """How a declared type is coerced, in the shape both validators use.

    ``exact`` is the class whose EXACT instances are already the answer — the
    native init passes them with one pointer compare and calls ``coerce`` only
    for anything else. None means every value goes through ``coerce`` (a
    ``dict[int, V]``, where being a dict says nothing about the keys).

    ``spells_keys`` is True for a ``dict[K, V]`` field whose reader turns a
    key's JSON text back into a K (:func:`key_coercer`): the one field whose
    top-level non-str keys a model writer may spell as text. A container
    coercer with no key rule (``dict[str, Decimal]``, ``list[Status]``) has no
    exact class either, so the absence of one says nothing about the keys.
    """

    exact: type | None
    coerce: Coerce
    spells_keys: bool = False

    @property
    def carrier(self) -> tuple[type | None, Coerce, bool]:
        """The native spec's carrier slot for a type code 16 field."""
        return (self.exact, self.coerce, self.spells_keys)


LAX_COERCIONS: frozendict[type, LaxCoercion] = frozendict(
    {
        Decimal: LaxCoercion(Decimal, coerce_decimal),
        datetime.datetime: LaxCoercion(datetime.datetime, coerce_datetime),
        datetime.date: LaxCoercion(datetime.date, coerce_date),
        datetime.time: LaxCoercion(datetime.time, coerce_time),
        datetime.timedelta: LaxCoercion(datetime.timedelta, coerce_timedelta),
        uuid.UUID: LaxCoercion(uuid.UUID, coerce_uuid),
        ipaddress.IPv4Address: LaxCoercion(
            ipaddress.IPv4Address, _ip_coercer(ipaddress.IPv4Address)
        ),
        ipaddress.IPv6Address: LaxCoercion(
            ipaddress.IPv6Address, _ip_coercer(ipaddress.IPv6Address)
        ),
        ipaddress.IPv4Network: LaxCoercion(
            ipaddress.IPv4Network, _ip_coercer(ipaddress.IPv4Network)
        ),
        ipaddress.IPv6Network: LaxCoercion(
            ipaddress.IPv6Network, _ip_coercer(ipaddress.IPv6Network)
        ),
        ipaddress.IPv4Interface: LaxCoercion(
            ipaddress.IPv4Interface, _ip_coercer(ipaddress.IPv4Interface)
        ),
        ipaddress.IPv6Interface: LaxCoercion(
            ipaddress.IPv6Interface, _ip_coercer(ipaddress.IPv6Interface)
        ),
        tuple: LaxCoercion(tuple, coerce_tuple),
        frozendict: LaxCoercion(frozendict, coerce_frozendict),
    }
)


def json_form(value: Incoming) -> Incoming | None:
    """The JSON form of a value this module owns a form for, or None.

    Decimal, UUID and the address types are their ``str``; a timedelta is its
    ISO 8601 duration. (Dates and times take ``isoformat()`` in the caller,
    which also covers any other object that has one.)
    """
    if isinstance(value, datetime.timedelta):
        return format_duration(value)
    if isinstance(
        value,
        (
            Decimal,
            uuid.UUID,
            ipaddress.IPv4Address,
            ipaddress.IPv6Address,
            ipaddress.IPv4Network,
            ipaddress.IPv6Network,
            ipaddress.IPv4Interface,
            ipaddress.IPv6Interface,
        ),
    ):
        return str(value)
    return None
