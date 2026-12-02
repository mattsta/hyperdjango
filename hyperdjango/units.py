"""Billing units — dimensions, exact conversions and billing granularity.

A price is "0.006 per second of audio", "0.36 per hour of audio", "0.30 per
million tokens", "2.00 per 1K characters", "0.0001 per 100 ms of GPU time". The
number in front is money and belongs to :mod:`hyperdjango.pricing`; everything
after "per" is a QUANTITY in a UNIT of a DIMENSION, and that is this module.

Dimensions and units
--------------------
A :class:`Dimension` is what is being counted — ``duration``, ``data``,
``tokens``, ``characters``, ``images``, ``requests`` — and it names ONE base
unit, the canonical unit every quantity of that dimension is recorded in
(seconds, bytes, tokens, …). A :class:`Unit` belongs to exactly one dimension
and states, as an exact :class:`~fractions.Fraction`, how many base units one
of it is: ``ms`` is ``1/1000`` s, ``h`` is ``3600`` s, ``KiB`` is ``1024`` B.

Converting between two units of one dimension is exact rational arithmetic.
Converting between dimensions — seconds into tokens — is refused, naming both
units and both dimensions (:class:`IncompatibleUnits`). There is no float
anywhere: a quantity is an ``int``, a finite :class:`~decimal.Decimal`, a
:class:`~fractions.Fraction` or a decimal string, and a ``float`` or ``bool`` is
refused by name (:class:`InexactQuantity`) because ``0.1`` seconds as a float
is not a tenth of a second.

Canonical quantities are always exact decimals
----------------------------------------------
Every unit's factor must have a denominator whose only prime factors are 2 and
5 (``1/1000``, ``1/8``, ``1024`` — never ``1/3``). That is the one rule that
makes a canonical quantity a TERMINATING decimal whatever unit it was reported
in: 1234 ms is exactly ``Decimal("1.234")`` s, one bit is exactly
``Decimal("0.125")`` B. Canonical quantities are what a meter records
(``NUMERIC``), so they are :class:`~decimal.Decimal`. The other direction —
canonical seconds expressed in hours — does not terminate in general (100 s is
1/36 h), so :func:`from_base` and :func:`convert` answer an exact
:class:`~fractions.Fraction`, and pricing never needs the decimal form of one:
it rates the canonical quantity against a price scaled into canonical units.

Data size: SI prefixes are decimal, IEC prefixes are binary
-----------------------------------------------------------
``kB``/``KB`` = 1000 B, ``MB`` = 10^6 B, ``GB`` = 10^9 B, ``TB`` = 10^12 B —
the SI meaning, the one storage vendors and cloud bandwidth prices use. The
binary multiples are spelled with their IEC names only: ``KiB`` = 1024 B,
``MiB`` = 1024^2 B, ``GiB`` = 1024^3 B, ``TiB`` = 1024^4 B. ``KB`` never means
1024 here; a price per 1024 bytes says ``KiB``.

Billing granularity
-------------------
A :class:`Granularity` is attached to a price (``Price(..., granularity=)``) and
says how a MEASURED quantity becomes a BILLABLE one before it is multiplied by
anything: bill in whole ``increment`` s (rounding ``UP`` = "per started
second", ``DOWN``, ``HALF_EVEN``, or ``NONE``), and never less than ``minimum``
for a use that happened. The rule is exact — every step is integer or
terminating-decimal arithmetic on the canonical quantity — and it is applied to
EACH QUANTITY RATED: rate one request's usage and it is per request, rate a
month's aggregate and it is per month. :class:`GranularityScope` records which
of the two the price means, so rating a period aggregate against a per-use
rule is refused rather than silently rounding the month (see
:func:`hyperdjango.pricing.rate`).

Zero usage bills zero: the minimum is a floor on a use that happened, and a
measured zero is not one.

Extending
---------
Applications register their own dimensions and units on the same registries
the built-ins use (:func:`register_dimension`, :func:`register_unit`); the
duplicate policy is :class:`hyperdjango.extensions.Registry`'s — a name bound to
a different unit is refused unless ``replace=True``.

Usage::

    from decimal import Decimal
    from hyperdjango.units import Granularity, convert, to_base, unit_of

    to_base(Decimal(1234), "ms")          # Decimal("1.234")  (seconds)
    convert(90, "min", "h")               # Fraction(3, 2)
    convert(1, "GiB", "MB")               # Fraction(134217728, 125000)
    second = unit_of("s")
    Granularity(Decimal(1), "s", minimum=Decimal(1)).bind(second, second).apply(
        Decimal("0.2")
    )  # Decimal("1")
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, DecimalTuple, InvalidOperation
from fractions import Fraction
from math import gcd, isfinite

from hyperdjango.enums import Enum
from hyperdjango.extensions import Registry
from hyperdjango.immortal import (
    immortal,
    object_setattr,
    pin_class,
    pin_frozen_value,
)
from hyperdjango.types import JSONValue

__all__ = [
    "DIMENSIONS",
    "QUANTITY_MAX_DIGITS",
    "QUANTITY_MAX_TEXT",
    "UNITS",
    "BoundGranularity",
    "ByteSizeError",
    "Dimension",
    "Granularity",
    "GranularityScope",
    "IncompatibleUnits",
    "InexactQuantity",
    "QuantityOutOfBounds",
    "Quantity",
    "Rounding",
    "Unit",
    "UnitError",
    "UnknownDimension",
    "UnknownUnit",
    "convert",
    "decimal_of_fraction",
    "decimal_of_ratio",
    "dimension_of",
    "display_unit_of",
    "exact_quantity",
    "exact_ratio",
    "format_byte_size",
    "from_base",
    "parse_byte_size",
    "register_dimension",
    "register_unit",
    "to_base",
    "unit_catalog",
    "unit_of",
]

type Quantity = int | Decimal | Fraction | str
"""What a quantity may be given as. Never ``float``, never ``bool``."""


# ── Refusals ──────────────────────────────────────────────────────────────


class UnitError(ValueError):
    """A quantity or unit refused by name. Every refusal in this module is one."""


class UnknownUnit(UnitError):
    """A unit code no dimension registered."""


class UnknownDimension(UnitError):
    """A dimension code nothing registered."""


class IncompatibleUnits(UnitError):
    """A conversion between units of two different dimensions."""


class InexactQuantity(UnitError):
    """A quantity that is not an exact number: a float, a bool, NaN, an
    infinity, text that is not a decimal, or a value with no exact decimal
    form where one is required."""


class QuantityOutOfBounds(UnitError):
    """A quantity whose SHAPE is hostile — more digits, a longer spelling or a
    larger exponent than any real measurement has — refused before any
    arithmetic is done on it."""


# ── Hostile-input bounds ──────────────────────────────────────────────────
#
# Every quantity is attacker-controlled: a usage report is request bytes. A
# Decimal("1e999999999") is a valid literal, and Fraction(Decimal) of it is a
# billion-digit integer — so the SHAPE of a value is checked before anything
# converts it. The bounds sit far above any real measurement (10^40 of
# anything) and far below where arithmetic on the value gets expensive.
QUANTITY_MAX_DIGITS = 40
"""Significant digits a quantity may carry."""
QUANTITY_MAX_EXPONENT = 40
"""The largest ``|adjusted exponent|`` a quantity may carry: 1e-40 … 1e40."""
QUANTITY_MAX_TEXT = 64
"""The longest decimal string accepted as a quantity."""
_FRACTION_MAX_BITS = 160
"""Bits a Fraction's numerator or denominator may carry (≈ 48 digits)."""

_CODE = immortal(re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}\Z"))
_DIMENSION_CODE = immortal(re.compile(r"[a-z][a-z0-9_]{0,31}\Z"))


def _check_decimal_shape(value: Decimal, what: str) -> Decimal:
    if not value.is_finite():
        raise InexactQuantity(f"{what} must be finite, got {value}")
    digits = value.as_tuple().digits
    if len(digits) > QUANTITY_MAX_DIGITS:
        raise QuantityOutOfBounds(
            f"{what} carries {len(digits)} significant digits; at most "
            f"{QUANTITY_MAX_DIGITS} are accepted"
        )
    if value and abs(value.adjusted()) > QUANTITY_MAX_EXPONENT:
        raise QuantityOutOfBounds(
            f"{what} has magnitude 1e{value.adjusted()}; quantities are "
            f"accepted between 1e-{QUANTITY_MAX_EXPONENT} and "
            f"1e{QUANTITY_MAX_EXPONENT}"
        )
    return value


def exact_ratio(value: Quantity, what: str = "quantity") -> tuple[int, int]:
    """``value`` as an exact ``(numerator, denominator)`` pair of integers
    (denominator positive), or a named refusal.

    ``int``, finite ``Decimal``, ``Fraction`` and a plain decimal string are
    accepted; ``float`` and ``bool`` are refused (a float quantity has already
    lost the number it was meant to be), and every accepted value's shape is
    bounded first (:class:`QuantityOutOfBounds`).

    The per-request paths of this module and :mod:`hyperdjango.metrics_catalog`
    work on these integer pairs rather than on :class:`~fractions.Fraction`:
    ``Fraction``'s arithmetic operators are closures built by the stdlib, and
    a shared closure cell does not parallelise on the free-threaded
    interpreter (``benchmarks/scaling`` row ``units_normalise``).
    """
    if isinstance(value, bool):
        raise InexactQuantity(f"{what} must be a number, not a bool ({value!r})")
    if isinstance(value, int):
        if value.bit_length() > _FRACTION_MAX_BITS:
            raise QuantityOutOfBounds(
                f"{what} has {value.bit_length()} bits; at most "
                f"{_FRACTION_MAX_BITS} are accepted"
            )
        return value, 1
    if isinstance(value, Decimal):
        return _check_decimal_shape(value, what).as_integer_ratio()
    if isinstance(value, Fraction):
        numerator, denominator = value.numerator, value.denominator
        if (
            numerator.bit_length() > _FRACTION_MAX_BITS
            or denominator.bit_length() > _FRACTION_MAX_BITS
        ):
            raise QuantityOutOfBounds(
                f"{what} is a fraction wider than {_FRACTION_MAX_BITS} bits"
            )
        return numerator, denominator
    if isinstance(value, str):
        if len(value) > QUANTITY_MAX_TEXT:
            raise QuantityOutOfBounds(
                f"{what} is a {len(value)}-character string; at most "
                f"{QUANTITY_MAX_TEXT} are accepted"
            )
        try:
            parsed = Decimal(value)
        except InvalidOperation as exc:
            raise InexactQuantity(f"{what} is not a decimal number: {value!r}") from exc
        return _check_decimal_shape(parsed, what).as_integer_ratio()
    if isinstance(value, float):
        raise InexactQuantity(
            f"{what} is a float ({value!r}); give an int, a Decimal, a Fraction "
            f"or a decimal string — a float has already lost the exact value"
        )
    raise InexactQuantity(
        f"{what} must be an int, Decimal, Fraction or decimal string, got "
        f"{type(value).__name__}"
    )


def exact_quantity(value: Quantity, what: str = "quantity") -> Fraction:
    """``value`` as an exact :class:`~fractions.Fraction`, or a named refusal
    (see :func:`exact_ratio` for what is accepted)."""
    numerator, denominator = exact_ratio(value, what)
    return Fraction(numerator, denominator)


def _terminates(denominator: int) -> bool:
    """Whether ``1/denominator`` has a finite decimal expansion."""
    for prime in (2, 5):
        while denominator % prime == 0:
            denominator //= prime
    return denominator == 1


def decimal_of_ratio(
    numerator: int, denominator: int, what: str = "quantity"
) -> Decimal:
    """The exact decimal of ``numerator / denominator``, or
    :class:`InexactQuantity` when it does not terminate.

    No decimal context is consulted: the digits are computed in integers and
    the result is built from its exact spelling, so it is exact at any size
    (``1/8`` → ``0.125``, ``1234/1000`` → ``1.234``) and at the fewest places
    the value needs.
    """
    common = gcd(numerator, denominator)
    if common != 1:
        numerator //= common
        denominator //= common
    twos = fives = 0
    rest = denominator
    while rest % 2 == 0:
        rest //= 2
        twos += 1
    while rest % 5 == 0:
        rest //= 5
        fives += 1
    if rest != 1:
        raise InexactQuantity(
            f"{what} {numerator}/{denominator} has no exact decimal form (its "
            f"denominator has a prime factor other than 2 and 5)"
        )
    places = max(twos, fives)
    if places == 0:
        return Decimal(numerator)
    return Decimal(f"{numerator * (10**places // denominator)}E-{places}")


def decimal_of_fraction(value: Fraction, what: str = "quantity") -> Decimal:
    """The exact decimal of a terminating fraction (:func:`decimal_of_ratio`)."""
    return decimal_of_ratio(value.numerator, value.denominator, what)


# ── Dimensions and units ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Dimension:
    """What is being counted, and the one base unit it is recorded in.

    ``integral`` dimensions are counted in whole base units — a token, a
    character, an image, a request is never fractional — so a canonical
    quantity of one that is not a whole number is refused where usage is
    normalised (:mod:`hyperdjango.metrics_catalog`).

    ``display_unit`` is the unit a price or a rate of this dimension is
    SHOWN per (``M_tokens``: per million tokens; ``K_characters``: per
    thousand characters); empty means the base unit (per second, per
    image). It is one of the dimension's own registered units, checked when
    the dimension is registered; :func:`display_unit_of` is how a reader
    finds it, so a new dimension states its display unit once, here.
    """

    code: str
    base_unit: str
    description: str = ""
    integral: bool = False
    display_unit: str = ""

    def __post_init__(self) -> None:
        if not _DIMENSION_CODE.match(self.code):
            raise UnitError(
                f"dimension code {self.code!r} must be lowercase letters, digits "
                f"and underscores, starting with a letter, at most 32 characters"
            )
        if not _CODE.match(self.base_unit):
            raise UnitError(
                f"dimension {self.code!r}: base unit code {self.base_unit!r} must "
                f"be letters, digits and underscores, at most 32 characters"
            )

    def describe(self) -> dict[str, JSONValue]:
        """This dimension and every unit registered for it, JSON-able."""
        return {
            "code": self.code,
            "base_unit": self.base_unit,
            "integral": self.integral,
            "display_unit": self.display_unit or self.base_unit,
            "description": self.description,
            "units": [
                unit.describe()
                for code, unit in UNITS.snapshot().items()
                if unit.dimension == self.code and code == unit.code
            ],
        }


@dataclass(frozen=True, slots=True)
class Unit:
    """A named unit of one dimension: ``factor`` base units per one of it.

    ``factor`` is exact (``int``, ``Decimal`` or ``Fraction`` — never float),
    positive, and its denominator has no prime factor other than 2 and 5, so a
    quantity in this unit converts to an exact decimal canonical quantity.
    ``aliases`` are other spellings that resolve to this unit (``second``,
    ``seconds`` for ``s``); each is a registry name of its own and is refused
    if another unit holds it.
    """

    code: str
    dimension: str
    factor: Fraction
    name: str = ""
    aliases: tuple[str, ...] = ()
    # The factor as the exact Decimal it is (terminating by construction): the
    # multiplier pricing scales a price by, computed once.
    base_per_unit: Decimal = field(init=False, repr=False, compare=False)
    # The factor as a reduced integer pair, for the per-request paths (see
    # exact_ratio for why they avoid Fraction arithmetic).
    factor_num: int = field(init=False, repr=False, compare=False)
    factor_den: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _CODE.match(self.code):
            raise UnitError(
                f"unit code {self.code!r} must be letters, digits and underscores, "
                f"starting with a letter, at most 32 characters"
            )
        factor = exact_quantity(self.factor, f"unit {self.code!r} factor")
        if factor <= 0:
            raise UnitError(
                f"unit {self.code!r}: factor must be positive, got {factor}"
            )
        if not _terminates(factor.denominator):
            raise UnitError(
                f"unit {self.code!r}: factor {factor} does not terminate in "
                f"decimal; a unit's factor may only divide by 2s and 5s so every "
                f"quantity in it has an exact canonical decimal"
            )
        aliases = tuple(self.aliases)
        for alias in aliases:
            if not _CODE.match(alias):
                raise UnitError(f"unit {self.code!r}: alias {alias!r} is not a name")
        object_setattr(self, "factor", factor)
        object_setattr(self, "aliases", aliases)
        object_setattr(self, "base_per_unit", decimal_of_fraction(factor))
        object_setattr(self, "factor_num", factor.numerator)
        object_setattr(self, "factor_den", factor.denominator)

    def describe(self) -> dict[str, JSONValue]:
        return {
            "code": self.code,
            "name": self.name,
            "dimension": self.dimension,
            "factor": str(self.factor),
            "aliases": list(self.aliases),
        }


DIMENSIONS: Registry[str, Dimension] = Registry(
    subject="dimension", call="register_dimension", pin=True
)
"""Every dimension, by code."""

UNITS: Registry[str, Unit] = Registry(subject="unit", call="register_unit", pin=True)
"""Every unit, by code AND by each alias (an alias maps to the same Unit)."""


def register_unit(unit: Unit, *, replace: bool = False) -> Unit:
    """Register ``unit`` (and its aliases) on its dimension.

    The dimension must be registered; the dimension's base unit must have
    factor 1. A code or alias already bound to a different unit is refused by
    the registry's policy unless ``replace=True``.
    """
    dimension = DIMENSIONS.get(unit.dimension)
    if dimension is None:
        raise UnknownDimension(
            f"unit {unit.code!r} names dimension {unit.dimension!r}, which is not "
            f"registered; known dimensions: {sorted(DIMENSIONS.names())}"
        )
    if unit.code == dimension.base_unit and unit.factor != 1:
        raise UnitError(
            f"{unit.code!r} is the base unit of {dimension.code!r}; its factor "
            f"must be 1, got {unit.factor}"
        )
    # Registered units live for the process and are read by every request
    # thread: the unit AND what it holds (its factor ints, its code) are pinned.
    pin_frozen_value(unit)
    UNITS.register(unit.code, unit, replace=replace)
    for alias in unit.aliases:
        UNITS.register(alias, unit, replace=replace)
    return unit


def _check_display_unit(dimension: Dimension, units: tuple[Unit, ...]) -> None:
    """Refuse a display unit that is not one of ``dimension``'s own units."""
    if dimension.display_unit and not any(
        dimension.display_unit in (u.code, *u.aliases) for u in units
    ):
        raise UnitError(
            f"dimension {dimension.code!r}: display unit "
            f"{dimension.display_unit!r} is not one of its units "
            f"{sorted(u.code for u in units)}"
        )


def register_dimension(
    dimension: Dimension, units: Iterable[Unit], *, replace: bool = False
) -> Dimension:
    """Register ``dimension`` with its units, the base unit among them."""
    units = tuple(units)
    if not any(u.code == dimension.base_unit for u in units):
        raise UnitError(
            f"dimension {dimension.code!r} must be registered with its base unit "
            f"{dimension.base_unit!r} among its units"
        )
    for unit in units:
        if unit.dimension != dimension.code:
            raise UnitError(
                f"unit {unit.code!r} belongs to {unit.dimension!r}, not "
                f"{dimension.code!r}"
            )
    _check_display_unit(dimension, units)
    pin_frozen_value(dimension)
    DIMENSIONS.register(dimension.code, dimension, replace=replace)
    for unit in units:
        register_unit(unit, replace=replace)
    return dimension


def unit_of(code: str) -> Unit:
    """The unit registered under ``code`` (a code or an alias), or a refusal."""
    unit = UNITS.get(code)
    if unit is None:
        raise UnknownUnit(
            f"unknown unit {code!r}; register it with register_unit, or use one "
            f"of {sorted(u for u, v in UNITS.snapshot().items() if u == v.code)}"
        )
    return unit


def dimension_of(code: str) -> Dimension:
    """The dimension registered under ``code``, or a refusal."""
    dimension = DIMENSIONS.get(code)
    if dimension is None:
        raise UnknownDimension(
            f"unknown dimension {code!r}; known dimensions: "
            f"{sorted(DIMENSIONS.names())}"
        )
    return dimension


def display_unit_of(code: str) -> Unit:
    """The unit a price or a rate of dimension ``code`` is shown per (its
    ``display_unit``, else its base unit), or a refusal for an unknown
    dimension."""
    dimension = dimension_of(code)
    return unit_of(dimension.display_unit or dimension.base_unit)


def _resolve(unit: Unit | str) -> Unit:
    return unit if isinstance(unit, Unit) else unit_of(unit)


def _same_dimension(source: Unit, target: Unit) -> None:
    if source.dimension != target.dimension:
        raise IncompatibleUnits(
            f"cannot convert {source.code!r} ({source.dimension}) to "
            f"{target.code!r} ({target.dimension}): they measure different "
            f"dimensions"
        )


def to_base(value: Quantity, unit: Unit | str, what: str = "quantity") -> Decimal:
    """``value`` in ``unit`` as its exact canonical (base-unit) decimal."""
    resolved = _resolve(unit)
    numerator, denominator = exact_ratio(value, what)
    return decimal_of_ratio(
        numerator * resolved.factor_num, denominator * resolved.factor_den, what
    )


def from_base(value: Quantity, unit: Unit | str, what: str = "quantity") -> Fraction:
    """A canonical quantity expressed in ``unit``, exactly."""
    resolved = _resolve(unit)
    return exact_quantity(value, what) / resolved.factor


def convert(
    value: Quantity, source: Unit | str, target: Unit | str, what: str = "quantity"
) -> Fraction:
    """``value`` in ``source`` expressed in ``target``, exactly.

    Refused by name (:class:`IncompatibleUnits`) when the two units measure
    different dimensions.
    """
    s, t = _resolve(source), _resolve(target)
    _same_dimension(s, t)
    numerator, denominator = exact_ratio(value, what)
    # bounded: exact_ratio refuses a value wider than _FRACTION_MAX_BITS (or QUANTITY_MAX_DIGITS / QUANTITY_MAX_TEXT); integer product with two registered factors, not a repetition
    top = numerator * s.factor_num * t.factor_den
    # bounded: the same _FRACTION_MAX_BITS denominator times two registered factors
    bottom = denominator * s.factor_den * t.factor_num
    return Fraction(top, bottom)


def unit_catalog() -> list[dict[str, JSONValue]]:
    """Every dimension with its units, JSON-able, in code order."""
    return [DIMENSIONS[code].describe() for code in sorted(DIMENSIONS.names())]


# ── Granularity ───────────────────────────────────────────────────────────


class Rounding(Enum):
    """How a measured quantity is brought to a whole number of increments.

    ``UP`` bills every started increment ("per started second"); ``DOWN``
    bills only completed ones; ``HALF_EVEN`` rounds to the nearest, ties to
    the even count; ``NONE`` does not round (only the minimum applies).
    """

    UP = "up"
    DOWN = "down"
    HALF_EVEN = "half_even"
    NONE = "none"


class GranularityScope(Enum):
    """What one application of the rule covers.

    ``USE`` — one use (a request, a call): the rule means "each request is
    billed in started seconds", so it may only be applied to one use's
    quantity, and rating a period aggregate against it is refused.
    ``PERIOD`` — the rule is meant for a billing period's aggregate ("at least
    one hour a month"), and applies to whatever quantity is rated.
    """

    USE = "use"
    PERIOD = "period"


@dataclass(frozen=True, slots=True)
class Granularity:
    """How a measured quantity becomes a billable one, attached to a price.

    ``increment`` and ``minimum`` are in ``unit`` — any unit of the price's
    dimension; ``""`` means the price's own unit. ``minimum`` is a floor on
    a use that happened: a measured zero bills zero. Negative quantities are
    refused where a granularity applies — a rounding rule describes usage,
    and a correction is rated from the corrected total, never a negative delta.
    """

    increment: Decimal = Decimal(1)
    unit: str = ""
    minimum: Decimal = Decimal(0)
    rounding: Rounding = Rounding.UP
    scope: GranularityScope = GranularityScope.USE

    def __post_init__(self) -> None:
        increment = decimal_of_fraction(
            exact_quantity(self.increment, "Granularity.increment"),
            "Granularity.increment",
        )
        minimum = decimal_of_fraction(
            exact_quantity(self.minimum, "Granularity.minimum"), "Granularity.minimum"
        )
        if increment <= 0:
            raise UnitError(f"Granularity.increment must be positive, got {increment}")
        if minimum < 0:
            raise UnitError(f"Granularity.minimum must not be negative, got {minimum}")
        if not isinstance(self.rounding, Rounding):
            raise UnitError(
                f"Granularity.rounding must be a Rounding, got {self.rounding!r}"
            )
        if not isinstance(self.scope, GranularityScope):
            raise UnitError(
                f"Granularity.scope must be a GranularityScope, got {self.scope!r}"
            )
        object_setattr(self, "increment", increment)
        object_setattr(self, "minimum", minimum)

    def bind(
        self, quantity_unit: Unit | None, price_unit: Unit | None
    ) -> BoundGranularity:
        """This rule expressed in ``quantity_unit`` — the unit the rated
        quantity arrives in (a metric's canonical unit, or the price's own).

        The increment and minimum are written in ``self.unit``, or in
        ``price_unit`` when that is ``""``, and are converted exactly. A price
        whose unit is a label rather than a registered unit (``None`` for
        both) takes the rule as written: the quantity is in the price's unit.
        """
        written = unit_of(self.unit) if self.unit else price_unit
        if written is None and quantity_unit is None:
            return BoundGranularity(
                self.increment, self.minimum, self.rounding, self.scope
            )
        if written is None or quantity_unit is None:
            raise UnitError(
                f"granularity in {self.unit or 'the price unit'!r} cannot be "
                f"converted: the price's quantity is not in a registered unit"
            )
        return BoundGranularity(
            decimal_of_fraction(
                convert(self.increment, written, quantity_unit),
                "Granularity.increment",
            ),
            decimal_of_fraction(
                convert(self.minimum, written, quantity_unit), "Granularity.minimum"
            ),
            self.rounding,
            self.scope,
        )

    def describe(self) -> dict[str, JSONValue]:
        return {
            "increment": str(self.increment),
            "unit": self.unit,
            "minimum": str(self.minimum),
            "rounding": self.rounding.value,
            "scope": self.scope.value,
        }


@dataclass(frozen=True, slots=True, init=False)
class BoundGranularity:
    """A :class:`Granularity` in the units of the quantity it rounds.

    :meth:`apply` is exact: the quotient ``quantity / increment`` is taken in
    integers (both are decimals, so both are ratios of integers), rounded by
    the rule, and multiplied back — no decimal context is read.
    """

    increment: Decimal
    minimum: Decimal
    rounding: Rounding
    scope: GranularityScope
    _inc_num: int
    _inc_den: int

    def __init__(
        self,
        increment: Decimal,
        minimum: Decimal,
        rounding: Rounding,
        scope: GranularityScope,
    ) -> None:
        num, den = increment.as_integer_ratio()
        object_setattr(self, "increment", increment)
        object_setattr(self, "minimum", minimum)
        object_setattr(self, "rounding", rounding)
        object_setattr(self, "scope", scope)
        object_setattr(self, "_inc_num", num)
        object_setattr(self, "_inc_den", den)

    def apply(self, measured: Decimal) -> Decimal:
        """The billable quantity for ``measured``, in the same unit, exactly."""
        if measured < 0:
            raise UnitError(
                f"a billing granularity applies to usage, and {measured} is "
                f"negative; rate a correction from the corrected total"
            )
        if not measured:
            return measured
        if self.rounding is Rounding.NONE:
            billed = measured
        else:
            q_num, q_den = measured.as_integer_ratio()
            # measured / increment = (q_num * inc_den) / (q_den * inc_num)
            top = q_num * self._inc_den
            bottom = q_den * self._inc_num
            whole, remainder = divmod(top, bottom)
            if remainder:
                if self.rounding is Rounding.UP:
                    whole += 1
                elif self.rounding is Rounding.HALF_EVEN:
                    twice = 2 * remainder
                    if twice > bottom or (twice == bottom and whole % 2 == 1):
                        whole += 1
            billed = decimal_of_ratio(whole * self._inc_num, self._inc_den)
        if billed < self.minimum:
            return self.minimum
        return billed


# ── Built-in dimensions ───────────────────────────────────────────────────


def _u(
    code: str, dimension: str, factor: int | Fraction, name: str, *aliases: str
) -> Unit:
    return Unit(code, dimension, Fraction(factor), name, tuple(aliases))


_K, _M, _G, _T, _P = 10**3, 10**6, 10**9, 10**12, 10**15
_KI, _MI, _GI, _TI, _PI = 2**10, 2**20, 2**30, 2**40, 2**50

_BUILTINS: tuple[tuple[Dimension, tuple[Unit, ...]], ...] = (
    (
        Dimension("count", "units", "A plain count of anything", integral=True),
        (
            _u("units", "count", 1, "unit", "unit"),
            _u("K_units", "count", _K, "thousand units"),
            _u("M_units", "count", _M, "million units"),
        ),
    ),
    (
        Dimension(
            "tokens", "tokens", "Model tokens", integral=True, display_unit="M_tokens"
        ),
        (
            _u("tokens", "tokens", 1, "token", "token"),
            _u("K_tokens", "tokens", _K, "thousand tokens", "Ktokens"),
            _u("M_tokens", "tokens", _M, "million tokens", "Mtokens"),
        ),
    ),
    (
        Dimension(
            "characters",
            "characters",
            "Characters of text",
            integral=True,
            display_unit="K_characters",
        ),
        (
            _u("characters", "characters", 1, "character", "character", "chars"),
            _u("K_characters", "characters", _K, "thousand characters", "Kchars"),
            _u("M_characters", "characters", _M, "million characters", "Mchars"),
        ),
    ),
    (
        Dimension("duration", "s", "Elapsed time (seconds)"),
        (
            _u("ns", "duration", Fraction(1, _G), "nanosecond", "nanoseconds"),
            _u("us", "duration", Fraction(1, _M), "microsecond", "microseconds"),
            _u("ms", "duration", Fraction(1, _K), "millisecond", "milliseconds"),
            _u("s", "duration", 1, "second", "second", "seconds", "sec"),
            _u("min", "duration", 60, "minute", "minute", "minutes"),
            _u("h", "duration", 3600, "hour", "hour", "hours"),
        ),
    ),
    (
        Dimension("data", "B", "Data size (bytes; SI prefixes decimal, IEC binary)"),
        (
            _u("bit", "data", Fraction(1, 8), "bit", "bits"),
            _u("B", "data", 1, "byte", "byte", "bytes"),
            _u("kB", "data", _K, "kilobyte (1000 B)", "KB"),
            _u("MB", "data", _M, "megabyte (10^6 B)"),
            _u("GB", "data", _G, "gigabyte (10^9 B)"),
            _u("TB", "data", _T, "terabyte (10^12 B)"),
            _u("PB", "data", _P, "petabyte (10^15 B)"),
            _u("KiB", "data", _KI, "kibibyte (1024 B)"),
            _u("MiB", "data", _MI, "mebibyte (1024^2 B)"),
            _u("GiB", "data", _GI, "gibibyte (1024^3 B)"),
            _u("TiB", "data", _TI, "tebibyte (1024^4 B)"),
            _u("PiB", "data", _PI, "pebibyte (1024^5 B)"),
        ),
    ),
    (
        Dimension("images", "images", "Images", integral=True),
        (
            _u("images", "images", 1, "image", "image"),
            _u("K_images", "images", _K, "thousand images"),
        ),
    ),
    (
        Dimension("requests", "requests", "Requests or calls served", integral=True),
        (
            _u("requests", "requests", 1, "request", "request", "calls", "call"),
            _u("K_requests", "requests", _K, "thousand requests"),
            _u("M_requests", "requests", _M, "million requests"),
        ),
    ),
)


def _seed_builtins() -> None:
    DIMENSIONS.seed({dimension.code: dimension for dimension, _ in _BUILTINS})
    table: dict[str, Unit] = {}
    for dimension, units in _BUILTINS:
        _check_display_unit(dimension, units)
        pin_frozen_value(dimension)
        for unit in units:
            pin_frozen_value(unit)
            for name in (unit.code, *unit.aliases):
                if name in table:
                    raise ValueError(f"built-in unit name {name!r} is used twice")
                table[name] = unit
    UNITS.seed(table)


_seed_builtins()


# ── Byte sizes: the one grammar and the one formatter ─────────────────────
#
# "10 MB" is ten million bytes and "10 MiB" is 10,485,760, everywhere: the
# data dimension above names SI prefixes decimal and IEC prefixes binary, and
# a size typed as text (a log rotation, a validated ByteSize field, a setting)
# is read by parse_byte_size against those same units. A size is printed by
# format_byte_size, labelled with the unit it was divided by. The platform
# used to read "10 MB" as 10,485,760 in the log sink and 10,000,000 in
# ByteSize, and print 10,000,000 bytes as "9.5 MB".


class ByteSizeError(UnitError):
    """Text that is not a byte size: a bad number, an unknown unit, trailing
    text, or a fraction of a byte."""


#: The byte units a size may be written in, by case-folded spelling: the
#: data dimension's units of whole bytes (``bit`` is not one). Case-folded
#: because a byte size has no other unit a different case could mean.
_BYTE_UNITS = frozendict(
    {
        name.lower(): unit.factor_num
        for dimension, units in _BUILTINS
        if dimension.code == "data"
        for unit in units
        if unit.factor_den == 1
        for name in (unit.code, *unit.aliases)
    }
)

#: An unsigned decimal, optional spaces, a unit name -- and nothing after.
_BYTE_SIZE = immortal(
    re.compile(r"([0-9]{1,30})(?:\.([0-9]{1,30}))?[ \t]*([A-Za-z]{0,8})\Z")
)

#: What a size is printed in, largest first, per unit system.
_DECIMAL_LADDER = ("PB", "TB", "GB", "MB", "kB")
_BINARY_LADDER = ("PiB", "TiB", "GiB", "MiB", "KiB")


def parse_byte_size(text: str) -> int:
    """Bytes in a size written as text: ``"10 MB"`` → 10,000,000,
    ``"10 MiB"`` → 10,485,760, ``"512"`` → 512.

    The units are the data dimension's: ``B``, ``kB``/``KB``, ``MB``, ``GB``,
    ``TB``, ``PB`` (decimal) and ``KiB``, ``MiB``, ``GiB``, ``TiB``, ``PiB``
    (binary), in any case. Spaces and tabs around it are ignored; anything
    else after the unit is refused (``"10 MB garbage"``, a trailing newline),
    as is an unknown unit, a sign, and a value that is not a whole number of
    bytes (``"1.5 B"``, ``"0.1 KiB"``) -- never truncated to one.
    """
    if not isinstance(text, str):
        raise ByteSizeError(f"a byte size is text, got {type(text).__name__}")
    stripped = text.strip(" \t")
    match = _BYTE_SIZE.match(stripped)
    if match is None:
        raise ByteSizeError(
            f"{text[:64]!r} is not a byte size (a number and an optional unit: "
            "B, kB, MB, GB, TB, PB, KiB, MiB, GiB, TiB, PiB)"
        )
    whole, fraction, unit_text = match.groups()
    factor = _BYTE_UNITS.get(unit_text.lower() if unit_text else "b")
    if factor is None:
        raise ByteSizeError(
            f"{unit_text!r} is not a byte unit (B, kB, MB, GB, TB, PB, KiB, MiB, "
            "GiB, TiB, PiB)"
        )
    digits = whole + (fraction or "")
    scale = 10 ** len(fraction or "")
    total, remainder = divmod(int(digits) * factor, scale)
    if remainder:
        raise ByteSizeError(f"{stripped!r} is not a whole number of bytes")
    return total


def format_byte_size(value: int | float, *, binary: bool = False) -> str:
    """A byte count for a person to read: ``"1 byte"``, ``"512 bytes"``,
    ``"10.0 MB"`` (decimal, the default) or ``"9.5 MiB"`` (``binary=True``),
    one fraction digit, labelled with the unit it was divided by."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ByteSizeError(f"a byte count is a number, got {type(value).__name__}")
    if isinstance(value, float) and not isfinite(value):
        raise ByteSizeError(f"{value!r} is not a byte count")
    sign = "-" if value < 0 else ""
    size = abs(value)
    for code in _BINARY_LADDER if binary else _DECIMAL_LADDER:
        factor = _BYTE_UNITS[code.lower()]
        if size >= factor:
            return f"{sign}{size / factor:.1f} {code}"
    count = int(size)
    return f"{sign}{count} {'byte' if count == 1 else 'bytes'}"


for _cls in (
    Dimension,
    Unit,
    Granularity,
    BoundGranularity,
    Rounding,
    GranularityScope,
):
    pin_class(_cls)
# A rounding rule's members are read by every rated row (`is Rounding.UP`).
for _member in (*Rounding, *GranularityScope):
    immortal(_member)
# The shape check reads `Decimal.as_tuple()` per quantity, which allocates a
# DecimalTuple — a heap type, and allocating one takes a reference on the type
# every thread shares (free-threading rule 11). Pinned once, like the
# interpreter types hyperdjango.immortal pins.
immortal(DecimalTuple)
