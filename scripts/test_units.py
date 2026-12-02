"""Billing units: exact conversions, refusals across dimensions, hostile shapes,
and billing granularity (hyperdjango.units).

# hyper-test: unit
"""

import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.units import (
    DIMENSIONS,
    UNITS,
    BoundGranularity,
    Dimension,
    Granularity,
    GranularityScope,
    IncompatibleUnits,
    InexactQuantity,
    QuantityOutOfBounds,
    Rounding,
    Unit,
    UnitError,
    UnknownDimension,
    UnknownUnit,
    convert,
    decimal_of_fraction,
    display_unit_of,
    exact_quantity,
    from_base,
    register_dimension,
    register_unit,
    to_base,
    unit_catalog,
    unit_of,
)


def _refused(name: str, error: type[Exception], fn, *needles: str) -> bool:
    try:
        fn()
    except error as exc:
        text = str(exc)
        missing = [n for n in needles if n not in text]
        return check(name, not missing, f"message {text!r} lacks {missing}")
    except Exception as exc:  # noqa: BLE001 — the test reports the wrong type by name
        return check(name, False, f"raised {type(exc).__name__}: {exc}")
    return check(name, False, f"expected {error.__name__}")


def bind(g: Granularity, quantity_unit: str, price_unit: str = "") -> BoundGranularity:
    q = unit_of(quantity_unit)
    p = unit_of(price_unit) if price_unit else q
    return g.bind(q, p)


# ── Conversions ───────────────────────────────────────────────────────────


def test_duration_conversions() -> None:
    check("dur.ms to s", to_base(1234, "ms") == Decimal("1.234"))
    check("dur.ns to s", to_base(1, "ns") == Decimal("1E-9"))
    check("dur.h to s", to_base(Decimal("1.5"), "h") == Decimal(5400))
    check("dur.min to h", convert(90, "min", "h") == Fraction(3, 2))
    check("dur.100 s in h is 1/36", convert(100, "s", "h") == Fraction(1, 36))
    check("dur.from_base s to ms", from_base(Decimal("2.5"), "ms") == 2500)
    check("dur.aliases resolve", unit_of("seconds") is unit_of("s"))
    check("dur.hour alias", unit_of("hours").factor == 3600)
    # Round trip through every duration unit is the identity.
    for code in ("ns", "us", "ms", "s", "min", "h"):
        back = convert(convert(Decimal("7.25"), "s", code), code, "s")
        check(f"dur.round trip via {code}", back == Fraction(29, 4), str(back))


def test_data_conversions() -> None:
    check("data.KB is decimal", unit_of("KB").factor == 1000)
    check("data.kB is decimal", unit_of("kB").factor == 1000)
    check("data.KiB is binary", unit_of("KiB").factor == 1024)
    check("data.GiB", unit_of("GiB").factor == 2**30)
    check("data.GB", unit_of("GB").factor == 10**9)
    check("data.bit is 1/8 B", to_base(1, "bit") == Decimal("0.125"))
    check(
        "data.1 GiB in MB",
        convert(1, "GiB", "MB") == Fraction(2**30, 10**6),
        str(convert(1, "GiB", "MB")),
    )
    check("data.1 TiB exact bytes", to_base(1, "TiB") == Decimal(2**40))


def test_count_conversions() -> None:
    check("tok.1.5 M tokens", to_base(Decimal("1.5"), "M_tokens") == 1_500_000)
    check("tok.K alias", unit_of("Ktokens") is unit_of("K_tokens"))
    check(
        "chars.1234 chars in K",
        convert(1234, "characters", "K_characters") == Fraction(1234, 1000),
    )
    check("req.call alias", unit_of("call") is unit_of("requests"))


def test_refusals() -> None:
    _refused(
        "refuse.seconds to tokens",
        IncompatibleUnits,
        lambda: convert(1, "s", "tokens"),
        "'s' (duration)",
        "'tokens' (tokens)",
    )
    _refused("refuse.GiB to h", IncompatibleUnits, lambda: convert(1, "GiB", "h"))
    _refused(
        "refuse.unknown unit", UnknownUnit, lambda: unit_of("fortnights"), "fortnights"
    )
    _refused("refuse.float", InexactQuantity, lambda: to_base(0.1, "s"), "float")
    _refused("refuse.bool", InexactQuantity, lambda: to_base(True, "s"), "bool")
    _refused("refuse.NaN", InexactQuantity, lambda: to_base(Decimal("NaN"), "s"))
    _refused("refuse.Infinity", InexactQuantity, lambda: to_base(Decimal("Inf"), "s"))
    _refused("refuse.text", InexactQuantity, lambda: exact_quantity("ten"), "ten")
    _refused(
        "refuse.1/3 has no decimal",
        InexactQuantity,
        lambda: decimal_of_fraction(Fraction(1, 3)),
    )
    _refused(
        "refuse.a unit factor of 1/3",
        UnitError,
        lambda: Unit("third_s", "duration", Fraction(1, 3)),
        "does not terminate",
    )
    _refused(
        "refuse.a unit on an unknown dimension",
        UnknownDimension,
        lambda: register_unit(Unit("parsec", "distance", 1)),
        "distance",
    )
    _refused(
        "refuse.rebinding a unit code",
        ValueError,
        lambda: register_unit(Unit("h", "duration", 60)),
        "already bound",
    )
    check("exact.string decimal", exact_quantity("0.25") == Fraction(1, 4))


def test_hostile_shapes() -> None:
    _refused(
        "hostile.huge exponent",
        QuantityOutOfBounds,
        lambda: to_base(Decimal("1e999999999"), "s"),
    )
    _refused(
        "hostile.tiny exponent",
        QuantityOutOfBounds,
        lambda: to_base(Decimal("1e-999999999"), "s"),
    )
    _refused(
        "hostile.too many digits",
        QuantityOutOfBounds,
        lambda: to_base(Decimal("1" * 41), "s"),
    )
    _refused("hostile.long text", QuantityOutOfBounds, lambda: to_base("1" * 65, "s"))
    _refused("hostile.huge int", QuantityOutOfBounds, lambda: to_base(10**60, "s"))
    _refused(
        "hostile.wide fraction",
        QuantityOutOfBounds,
        lambda: exact_quantity(Fraction(1, 3**200)),
    )
    # One over the bound is refused, the bound itself is accepted.
    check(
        "hostile.40 digits accepted",
        to_base(Decimal("9" * 40), "s") == Decimal("9" * 40),
    )
    check("hostile.64 chars accepted", exact_quantity("0." + "0" * 30 + "1" * 32) > 0)


def test_extension() -> None:
    fortnight = Dimension("fortnights_test", "fn", "a test dimension")
    register_dimension(fortnight, (Unit("fn", "fortnights_test", 1, "fortnight"),))
    register_unit(Unit("half_fn", "fortnights_test", Fraction(1, 2), "half"))
    check("ext.registered", convert(3, "fn", "half_fn") == 6)
    check(
        "ext.idempotent re-register",
        register_unit(unit_of("half_fn")) is unit_of("half_fn"),
    )
    UNITS.unregister("half_fn")
    UNITS.unregister("fn")
    DIMENSIONS.unregister("fortnights_test")
    catalog = unit_catalog()
    duration = next(d for d in catalog if d["code"] == "duration")
    check(
        "catalog.duration shape",
        duration["base_unit"] == "s"
        and {u["code"] for u in duration["units"]}
        == {"ns", "us", "ms", "s", "min", "h"},
        str(duration),
    )
    check(
        "catalog.minute described",
        {
            "code": "min",
            "name": "minute",
            "dimension": "duration",
            "factor": "60",
            "aliases": ["minute", "minutes"],
        }
        in duration["units"],
    )


# ── Display units ─────────────────────────────────────────────────────────


def test_display_units() -> None:
    check(
        "display.tokens show per million tokens",
        display_unit_of("tokens").code == "M_tokens"
        and display_unit_of("tokens").factor == 10**6,
    )
    check(
        "display.characters show per thousand characters",
        display_unit_of("characters").code == "K_characters"
        and display_unit_of("characters").factor == 10**3,
    )
    check(
        "display.a dimension that names none shows per its base unit",
        display_unit_of("duration").code == "s"
        and display_unit_of("images").code == "images",
    )
    _refused(
        "display.an unknown dimension is refused by name",
        UnknownDimension,
        lambda: display_unit_of("no_such_dimension"),
        "no_such_dimension",
    )
    frames = Dimension(
        "frames_test",
        "frame",
        "a test dimension",
        integral=True,
        display_unit="K_frame",
    )
    register_dimension(
        frames,
        (
            Unit("frame", "frames_test", 1, "frame"),
            Unit("K_frame", "frames_test", 1000, "thousand frames"),
        ),
    )
    check(
        "display.a registered dimension states its own display unit once",
        display_unit_of("frames_test").factor == 1000
        and next(d for d in unit_catalog() if d["code"] == "frames_test")[
            "display_unit"
        ]
        == "K_frame",
    )
    UNITS.unregister("K_frame")
    UNITS.unregister("frame")
    DIMENSIONS.unregister("frames_test")
    _refused(
        "display.a display unit that is not one of the dimension's units is refused",
        UnitError,
        lambda: register_dimension(
            Dimension("bad_display_test", "b", display_unit="M_tokens"),
            (Unit("b", "bad_display_test", 1, "b"),),
        ),
        "bad_display_test",
        "M_tokens",
    )
    check(
        "display.a refused dimension is not registered",
        DIMENSIONS.get("bad_display_test") is None,
    )


# ── Granularity ───────────────────────────────────────────────────────────


def test_granularity() -> None:
    per_started_second = Granularity(Decimal(1), "s", minimum=Decimal(1))
    g = bind(per_started_second, "s")
    check("gran.0.2 s bills 1 s", g.apply(Decimal("0.2")) == 1)
    check("gran.1.0 s bills 1 s", g.apply(Decimal(1)) == 1)
    check("gran.1.001 s bills 2 s", g.apply(Decimal("1.001")) == 2)
    check("gran.zero bills zero", g.apply(Decimal(0)) == 0)
    _refused(
        "gran.negative refused", UnitError, lambda: g.apply(Decimal(-1)), "negative"
    )

    # The same rule bound to a quantity in ms: increments convert exactly.
    in_ms = bind(per_started_second, "ms")
    check("gran.ms increment", in_ms.increment == 1000 and in_ms.minimum == 1000)
    check("gran.1500 ms bills 2000", in_ms.apply(Decimal(1500)) == 2000)

    per_1k_chars = bind(Granularity(Decimal(1), "K_characters"), "characters")
    check("gran.1 char bills 1000", per_1k_chars.apply(Decimal(1)) == 1000)
    check("gran.1000 chars bills 1000", per_1k_chars.apply(Decimal(1000)) == 1000)
    check("gran.1001 chars bills 2000", per_1k_chars.apply(Decimal(1001)) == 2000)

    gpu = bind(Granularity(Decimal(100), "ms"), "s")
    check("gran.gpu 100 ms increments", gpu.increment == Decimal("0.1"))
    check("gran.gpu 0.25 s bills 0.3", gpu.apply(Decimal("0.25")) == Decimal("0.3"))
    check("gran.gpu 0.3 s bills 0.3", gpu.apply(Decimal("0.3")) == Decimal("0.3"))

    down = bind(
        Granularity(Decimal(1), rounding=Rounding.DOWN, minimum=Decimal(1)), "s"
    )
    check("gran.down 2.9 bills 2", down.apply(Decimal("2.9")) == 2)
    check("gran.down 0.5 bills the minimum", down.apply(Decimal("0.5")) == 1)

    even = bind(Granularity(Decimal(1), rounding=Rounding.HALF_EVEN), "s")
    check("gran.half-even 2.5 bills 2", even.apply(Decimal("2.5")) == 2)
    check("gran.half-even 3.5 bills 4", even.apply(Decimal("3.5")) == 4)
    check("gran.half-even 3.4 bills 3", even.apply(Decimal("3.4")) == 3)

    none = bind(Granularity(rounding=Rounding.NONE, minimum=Decimal(5)), "s")
    check("gran.none keeps 7.25", none.apply(Decimal("7.25")) == Decimal("7.25"))
    check("gran.none floors at 5", none.apply(Decimal("0.01")) == 5)

    # Exact at extreme but bounded values: 18 places, 20 integer digits.
    fine = bind(Granularity(Decimal("1E-18")), "s")
    q = Decimal("12345678901234567890.123456789012345678")
    check("gran.exact at ledger scale", fine.apply(q) == q)

    _refused("gran.zero increment", UnitError, lambda: Granularity(Decimal(0)))
    _refused(
        "gran.negative minimum", UnitError, lambda: Granularity(minimum=Decimal(-1))
    )
    _refused("gran.float increment", InexactQuantity, lambda: Granularity(0.5))
    _refused(
        "gran.increment of another dimension",
        IncompatibleUnits,
        lambda: bind(Granularity(Decimal(1), "tokens"), "s"),
    )
    check("gran.scope default is USE", Granularity().scope is GranularityScope.USE)
    check(
        "gran.describe",
        Granularity(Decimal(1), "s", Decimal(1)).describe()
        == {
            "increment": "1",
            "unit": "s",
            "minimum": "1",
            "rounding": "up",
            "scope": "use",
        },
    )


def main() -> bool:
    test_duration_conversions()
    test_data_conversions()
    test_count_conversions()
    test_refusals()
    test_hostile_shapes()
    test_extension()
    test_display_units()
    test_granularity()
    return finish()


if __name__ == "__main__":
    run_main(main)
