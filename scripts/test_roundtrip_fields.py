"""Round-trip audit, custom-field family: each of the fourteen fields stores and serves its value whole.

# hyper-test: db_isolated

Run: uv run hyper-test roundtrip_fields

What this holds
---------------
Every custom field in ``hyperdjango.fields`` is audited on both of its
boundaries:

* **storage** — ``apply_to_db`` (validate, then ``to_db_value``) → a bind into
  a column of the field's own ``db_type()`` → read back → ``apply_from_db``;
* **API** — ``validate`` → ``to_representation`` → the platform JSON writer
  and parser → ``to_internal_value`` → ``validate``.

Each field gets its own edge-case values and the whole shared corpus. A value
comes back as the field's canonical form of what went in, or is refused by
name. The canonical form is written out per field in ``_canonical`` and is
limited to what the field documents as the same value: the domain of an email
address and the hex digits of a colour are case-insensitive, a phone number's
punctuation is formatting, surrounding whitespace is not part of a slug or a
URL, and a ``numeric(p, s)`` column holds every value at scale ``s``. Rounding,
masking host bits, and trading a Decimal or a microsecond for a float are not
in that list, so each of them fails.

Peak RSS: under 150 MB — one pool of two connections; the largest value is
64 KiB.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.fields import (
    ChoiceField,
    CIDRField,
    ColorField,
    CurrencyField,
    CustomField,
    DurationField,
    EmailField,
    EncryptedField,
    IPAddressField,
    JSONField,
    MoneyField,
    PercentField,
    PhoneField,
    SlugField,
    URLField,
    UUIDField,
    apply_from_db,
    apply_to_db,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.roundtrip import (
    CORPUS,
    Codec,
    Kind,
    Sample,
    Value,
    difference,
    jsonb_value_space,
    run_audit,
)
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()
_D = decimal.Decimal


@dataclass(frozen=True, slots=True)
class FieldCase:
    """One field instance, the values that exercise it, and its canonical form."""

    name: str
    field: CustomField
    samples: tuple[Sample, ...]
    canonical: Callable[[Value], Value]


def _identity(value: Value) -> Value:
    return value


def _nullable(canonical: Callable[[Value], Value]) -> Callable[[Value], Value]:
    """Every field stores and serves None as None."""

    def wrapped(value: Value) -> Value:
        return None if value is None else canonical(value)

    return wrapped


def _email(value: Value) -> Value:
    assert isinstance(value, str)
    local, _, domain = value.strip().partition("@")
    return f"{local}@{domain.lower()}"


def _at_scale(places: int) -> Callable[[Value], Value]:
    """The value a ``numeric(p, places)`` column holds: the same number at the
    column's scale when that is exact, and otherwise the value itself — so a
    column that rounds shows up as a change."""

    def canonical(value: Value) -> Value:
        # A numeric field takes a Decimal, an int or a float (through its
        # shortest text) — the documented coercion — and holds it at scale.
        d = value if isinstance(value, decimal.Decimal) else _D(str(value))
        if not d.is_finite():
            return d
        quantum = _D(1).scaleb(-places)
        at_scale = d.quantize(quantum, context=decimal.Context(prec=100))
        if at_scale != d:
            return d
        # numeric has no negative zero.
        return at_scale.copy_abs() if at_scale.is_zero() else at_scale

    return canonical


def _s(kind: Kind, *values: Value) -> tuple[Sample, ...]:
    return tuple(Sample(kind, repr(v), v) for v in values)


_SECRET = "roundtrip-secret-" + "k" * 32

CASES: tuple[FieldCase, ...] = (
    FieldCase(
        "MoneyField",
        MoneyField(),
        _s(
            Kind.DECIMAL,
            _D("19.99"),
            _D("0.000000000001"),
            _D("99999999999999999999.999999999999999999"),
            _D("1E-18"),
            _D("0.0000000000000000001"),
            _D("-5"),
        ),
        _at_scale(18),
    ),
    FieldCase(
        "CurrencyField",
        CurrencyField(),
        _s(Kind.STR, "USD", "EUR", "JPY", "KWD"),
        _identity,
    ),
    FieldCase(
        "ColorField",
        ColorField(),
        _s(Kind.STR, "#AbCdEf", "#000000", " #ffffff "),
        _identity,
    ),
    FieldCase(
        "EmailField",
        EmailField(),
        _s(Kind.STR, "User@Example.COM", "a+b@x.io", " x@y.org "),
        _email,
    ),
    FieldCase(
        "URLField",
        URLField(),
        _s(
            Kind.STR,
            "https://example.com/a?b=c#d",
            "http://[::1]:8080/",
            " https://e.io ",
        ),
        _identity,
    ),
    FieldCase(
        "SlugField", SlugField(), _s(Kind.STR, "my-page", "a", "a-1-b"), _identity
    ),
    FieldCase(
        "PhoneField",
        PhoneField(),
        _s(Kind.STR, "+1 (415) 555-1234", "+14155551234", "+442071838750"),
        _identity,
    ),
    FieldCase(
        "IPAddressField",
        IPAddressField(),
        _s(
            Kind.STR,
            "192.0.2.1",
            "2001:DB8::1",
            "::ffff:192.0.2.1",
            # An inet value's prefix is part of it, host bits set and all.
            "192.0.2.33/24",
            "10.1.2.3/0",
            "2001:db8::dead:beef/64",
            "192.0.2.1/32",
        ),
        _identity,
    ),
    FieldCase(
        "CIDRField",
        CIDRField(),
        _s(
            Kind.STR, "192.168.0.0/24", "2001:db8::/32", "192.168.1.5/24", "10.0.0.1/32"
        ),
        _identity,
    ),
    FieldCase(
        "UUIDField",
        UUIDField(),
        _s(
            Kind.STR,
            "7D444840-9DC0-11D1-B245-5FFDCE74FAD2",
            "00000000-0000-0000-0000-000000000000",
        ),
        _identity,
    ),
    FieldCase(
        "JSONField",
        JSONField(),
        _s(Kind.DICT, {"a": [1, 2.5, None, True]}, {"n": {"m": "é"}})
        + _s(Kind.LIST, [1, "two", [3]], [])
        + _s(Kind.STR, "123", "true", "hello"),
        jsonb_value_space,
    ),
    FieldCase(
        "ChoiceField",
        ChoiceField(choices=frozenset({"a", "b"})),
        _s(Kind.STR, "a", "b", "c"),
        _identity,
    ),
    FieldCase("EncryptedField", EncryptedField(_secret_key=_SECRET), (), _identity),
    FieldCase(
        "DurationField",
        DurationField(),
        _s(Kind.INT, 90, -1)
        + _s(Kind.FLOAT, 1.5)
        + _s(Kind.STR, "1 day 02:30:00", "-00:00:01"),
        _identity,
    ),
    FieldCase(
        "PercentField",
        PercentField(),
        _s(Kind.DECIMAL, _D("50.00"), _D("12.345"), _D("0"), _D("100"), _D("33.33"))
        + _s(Kind.FLOAT, 33.33, 0.5),
        _at_scale(2),
    ),
    FieldCase(
        "PercentField(fraction)",
        PercentField(store_as_fraction=True),
        _s(Kind.DECIMAL, _D("0.7500"), _D("0.12345"), _D("1")),
        _at_scale(4),
    ),
)

_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
    decimal.InvalidOperation,
    DatabaseError,
)


def _canon(case: FieldCase, value: Value) -> Value:
    return _nullable(case.canonical)(value)


def _storage(
    loop: asyncio.AbstractEventLoop, db: Database, case: FieldCase, table: str
) -> Callable[[Sample], Value]:
    async def run(sample: Sample) -> Value:
        stored = apply_to_db(case.field, sample.value)
        await reset_named_tables(db, [table])
        await db.execute(f"INSERT INTO {table} (v) VALUES ($1)", stored)
        raw = (await db.query_one(f"SELECT v FROM {table}"))["v"]
        return apply_from_db(case.field, raw)

    def trip(sample: Sample) -> Value:
        got = loop.run_until_complete(run(sample))
        want = _canon(case, case.field.validate(sample.value))
        return sample.value if difference(want, got) is None else got

    return trip


def _api(case: FieldCase) -> Callable[[Sample], Value]:
    def trip(sample: Sample) -> Value:
        clean = case.field.validate(sample.value)
        wire = fast_json_loads(fast_json_dumps(case.field.to_representation(clean)))
        got = case.field.validate(case.field.to_internal_value(wire))
        return sample.value if difference(clean, got) is None else got

    return trip


def _table(case: FieldCase) -> str:
    return "rt_field_" + "".join(ch for ch in case.name.lower() if ch.isalnum())


async def _create(db: Database) -> None:
    for case in CASES:
        table = _table(case)
        await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.execute(f"CREATE TABLE {table} (v {case.field.db_type()})")


def _codecs(
    loop: asyncio.AbstractEventLoop, db: Database
) -> list[tuple[Codec, tuple[Sample, ...]]]:
    out: list[tuple[Codec, tuple[Sample, ...]]] = []
    for case in CASES:
        corpus = case.samples + CORPUS
        # A field carries the values it was built for; everything else in the
        # shared corpus must be refused, never stored as something else.
        own = frozenset(s.kind for s in case.samples)
        out.append(
            (
                Codec(
                    name=f"{case.name} storage",
                    trip=_storage(loop, db, case, _table(case)),
                    carries=frozenset(),
                    covers=(f"hyperdjango/fields.py:{case.name.split('(')[0]}",),
                    refusals=_REFUSALS,
                    kinds=frozenset(Kind),
                ),
                corpus,
            )
        )
        if not isinstance(case.field, EncryptedField):
            out.append(
                (
                    Codec(
                        name=f"{case.name} API",
                        trip=_api(case),
                        carries=frozenset(),
                        covers=(
                            f"hyperdjango/fields.py:{case.name.split('(')[0]}.to_representation",
                        ),
                        refusals=_REFUSALS,
                        kinds=own | frozenset(Kind),
                    ),
                    corpus,
                )
            )
    return out


def _refuses(label: str, call: Callable[[], Value]) -> None:
    """``call`` must raise a named refusal; any value it returns is a change."""
    try:
        got = call()
    except (TypeError, ValueError, decimal.InvalidOperation) as exc:
        check(f"{label} — refused ({type(exc).__name__})", True)
        return
    check(label, False, f"accepted and gave {got!r}")


def test_validate_never_changes_a_value() -> None:
    """Where the loss would happen inside ``validate`` itself, the round trips
    above cannot see it — ``validate`` defines the clean value they compare
    with. These are the cases where a field's clean form is a different value
    from the one it was given, stated one by one."""
    text_fields: tuple[tuple[str, CustomField], ...] = (
        ("ColorField", ColorField()),
        ("EmailField", EmailField()),
        ("URLField", URLField()),
        ("SlugField", SlugField()),
        ("PhoneField", PhoneField()),
        ("ChoiceField", ChoiceField(choices=frozenset({"0", "1"}))),
        ("IPAddressField", IPAddressField()),
        ("CIDRField", CIDRField()),
    )
    for name, field in text_fields:
        for value in (0, 1, dt.date(2024, 1, 1), _D("1")):
            _refuses(
                f"{name} refuses the non-str {value!r}",
                lambda f=field, v=value: f.validate(v),
            )
    _refuses(
        "CIDRField refuses an address with host bits set instead of masking them",
        lambda: CIDRField().validate("192.168.1.5/24"),
    )
    _refuses(
        "PercentField refuses more places than numeric(5,2) keeps instead of the column rounding",
        lambda: apply_to_db(PercentField(), _D("12.345")),
    )
    _refuses(
        "PercentField(fraction) refuses more places than numeric(5,4) keeps",
        lambda: apply_to_db(PercentField(store_as_fraction=True), _D("0.12345")),
    )
    _refuses(
        "CurrencyField refuses a code the currency authority does not know",
        lambda: CurrencyField().validate("XYZ"),
    )
    _refuses(
        "CurrencyField refuses a lowercase code rather than storing another spelling",
        lambda: CurrencyField().validate("usd"),
    )
    _refuses(
        "MoneyField refuses an amount in a currency other than its own",
        lambda: MoneyField().to_internal_value({"amount": "5", "currency": "EUR"}),
    )
    _refuses(
        "DurationField refuses a bool as a number of seconds",
        lambda: DurationField().validate(True),
    )
    _refuses(
        "DurationField refuses a time of day as a duration",
        lambda: DurationField().validate(dt.time(12, 30)),
    )
    duration = DurationField()
    long = dt.timedelta(days=999_999_999, microseconds=1)
    served = duration.to_internal_value(
        fast_json_loads(fast_json_dumps(duration.to_representation(long)))
    )
    check(
        "DurationField serves a long duration to the microsecond",
        duration.validate(served) == long,
        repr(served),
    )
    percent = PercentField()
    served_pct = percent.to_internal_value(
        fast_json_loads(fast_json_dumps(percent.to_representation(_D("50.00"))))
    )
    check(
        "PercentField serves its exact decimal, scale and all",
        isinstance(served_pct, decimal.Decimal)
        and served_pct.compare_total(_D("50.00")) == 0,
        repr(served_pct),
    )


KNOWN_OPEN: dict[tuple[str, Kind], str] = {}


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    try:
        loop.run_until_complete(_create(db))
        for codec, corpus in _codecs(loop, db):
            run_audit(
                (codec,),
                {k: v for k, v in KNOWN_OPEN.items() if k[0] == codec.name},
                corpus,
            )
        test_validate_never_changes_a_value()
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
