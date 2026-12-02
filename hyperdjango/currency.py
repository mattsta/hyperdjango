"""Currency authority — the one place a currency code is known or refused.

Every amount on this platform is an exact :class:`~decimal.Decimal` in a
currency named by its ISO 4217 alphabetic code (:mod:`hyperdjango.pricing`
explains why an amount is never an integer of minor units). What a code
MEANS — that it names a currency at all, and how many decimal places a person
reads it to — is decided here and nowhere else:

* :func:`currency_of` — a code resolved to its :class:`Currency`, or refused by
  name with :class:`UnknownCurrencyError`. ``"usd"``, ``"US$"``, ``"XAU"``
  (a commodity, not a currency) and a code withdrawn from circulation are all
  refused; a price list that names one would otherwise be billed in a
  currency nobody can be paid in.
* :attr:`Currency.minor_units` — the currency's own display exponent: 2 for
  USD, 0 for JPY, 3 for KWD. It is what
  :func:`~hyperdjango.pricing.round_for_display` rounds a total to, so a
  caller that knows the currency never states a number of places itself.

Minor units are a DISPLAY fact. Nothing computes or stores in them: rates are
finer than any minor unit (0.30 per million tokens), and the ledger keeps 18
decimal places whatever the currency (:data:`hyperdjango.pricing.LEDGER_SCALE`).

The table is the ISO 4217 list of circulating currencies (List One, as
amended to 2026), without the fund codes (``BOV``, ``CLF``, ``COU``, ``MXV``,
``USN``, ``UYI``, ``UYW``, ``CHE``, ``CHW``), the precious metals and SDR
(``XAU``, ``XAG``, ``XPD``, ``XPT``, ``XDR``) and the testing and no-currency
codes (``XTS``, ``XXX``), none of which a price is charged in. Codes a country
has withdrawn are absent: ``HRK`` (Croatia, euro 2023), ``BGN`` (Bulgaria,
euro 2026), ``SLL`` (replaced by ``SLE``), ``ZWL`` (replaced by ``ZWG``),
``ANG`` (replaced by ``XCG``), ``CUC``.

The table and every :class:`Currency` in it are pinned
(:mod:`hyperdjango.immortal`): every cost a request asks for reads it.

Usage::

    from hyperdjango.currency import currency_of

    usd = currency_of("USD")
    usd.minor_units            # 2
    currency_of("JPY").quantum # Decimal("1")
    currency_of("usd")         # UnknownCurrencyError: 'usd' is not an ISO 4217 ...
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from hyperdjango.immortal import (
    immortal,
    object_setattr,
    pin_class,
    pin_constants,
    pin_frozen_value,
)

__all__ = [
    "CURRENCIES",
    "Currency",
    "UnknownCurrencyError",
    "currency_of",
]


class UnknownCurrencyError(ValueError):
    """A currency code the authority does not know — named in the message."""


@dataclass(frozen=True, slots=True)
class Currency:
    """One ISO 4217 currency: its alphabetic code and its minor units.

    Built only by this module's table; :func:`currency_of` is how a caller gets
    one. ``quantum`` is ``1E-minor_units``, the exponent a display rounding
    rounds to.
    """

    code: str
    minor_units: int
    quantum: Decimal = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # dynamic-attr: Currency is a frozen dataclass — the pinned object.__setattr__ binding is the only way __post_init__ can store its derived quantum
        object_setattr(self, "quantum", Decimal((0, (1,), -self.minor_units)))


# (code, minor units). ISO 4217 List One, circulating currencies only — see
# the module docstring for what is left out and why.
_ISO_4217: tuple[tuple[str, int], ...] = (
    ("AED", 2), ("AFN", 2), ("ALL", 2), ("AMD", 2), ("AOA", 2), ("ARS", 2),
    ("AUD", 2), ("AWG", 2), ("AZN", 2), ("BAM", 2), ("BBD", 2), ("BDT", 2),
    ("BHD", 3), ("BIF", 0), ("BMD", 2), ("BND", 2), ("BOB", 2), ("BRL", 2),
    ("BSD", 2), ("BTN", 2), ("BWP", 2), ("BYN", 2), ("BZD", 2), ("CAD", 2),
    ("CDF", 2), ("CHF", 2), ("CLP", 0), ("CNY", 2), ("COP", 2), ("CRC", 2),
    ("CUP", 2), ("CVE", 2), ("CZK", 2), ("DJF", 0), ("DKK", 2), ("DOP", 2),
    ("DZD", 2), ("EGP", 2), ("ERN", 2), ("ETB", 2), ("EUR", 2), ("FJD", 2),
    ("FKP", 2), ("GBP", 2), ("GEL", 2), ("GHS", 2), ("GIP", 2), ("GMD", 2),
    ("GNF", 0), ("GTQ", 2), ("GYD", 2), ("HKD", 2), ("HNL", 2), ("HTG", 2),
    ("HUF", 2), ("IDR", 2), ("ILS", 2), ("INR", 2), ("IQD", 3), ("IRR", 2),
    ("ISK", 0), ("JMD", 2), ("JOD", 3), ("JPY", 0), ("KES", 2), ("KGS", 2),
    ("KHR", 2), ("KMF", 0), ("KPW", 2), ("KRW", 0), ("KWD", 3), ("KYD", 2),
    ("KZT", 2), ("LAK", 2), ("LBP", 2), ("LKR", 2), ("LRD", 2), ("LSL", 2),
    ("LYD", 3), ("MAD", 2), ("MDL", 2), ("MGA", 2), ("MKD", 2), ("MMK", 2),
    ("MNT", 2), ("MOP", 2), ("MRU", 2), ("MUR", 2), ("MVR", 2), ("MWK", 2),
    ("MXN", 2), ("MYR", 2), ("MZN", 2), ("NAD", 2), ("NGN", 2), ("NIO", 2),
    ("NOK", 2), ("NPR", 2), ("NZD", 2), ("OMR", 3), ("PAB", 2), ("PEN", 2),
    ("PGK", 2), ("PHP", 2), ("PKR", 2), ("PLN", 2), ("PYG", 0), ("QAR", 2),
    ("RON", 2), ("RSD", 2), ("RUB", 2), ("RWF", 0), ("SAR", 2), ("SBD", 2),
    ("SCR", 2), ("SDG", 2), ("SEK", 2), ("SGD", 2), ("SHP", 2), ("SLE", 2),
    ("SOS", 2), ("SRD", 2), ("SSP", 2), ("STN", 2), ("SVC", 2), ("SYP", 2),
    ("SZL", 2), ("THB", 2), ("TJS", 2), ("TMT", 2), ("TND", 3), ("TOP", 2),
    ("TRY", 2), ("TTD", 2), ("TWD", 2), ("TZS", 2), ("UAH", 2), ("UGX", 0),
    ("USD", 2), ("UYU", 2), ("UZS", 2), ("VED", 2), ("VES", 2), ("VND", 0),
    ("VUV", 0), ("WST", 2), ("XAF", 0), ("XCD", 2), ("XCG", 2), ("XOF", 0),
    ("XPF", 0), ("YER", 2), ("ZAR", 2), ("ZMW", 2), ("ZWG", 2),
)  # fmt: skip

#: Every currency the platform prices in, by code. Read-only by convention:
#: a code the table does not hold is refused, never added at run time.
CURRENCIES: frozendict[str, Currency] = immortal(
    frozendict({code: Currency(code, minor_units) for code, minor_units in _ISO_4217})
)


def currency_of(code: str) -> Currency:
    """The :class:`Currency` whose ISO 4217 alphabetic code is ``code``.

    Raises:
        TypeError: ``code`` is not a string.
        UnknownCurrencyError: no circulating ISO 4217 currency has that code
            (codes are three upper-case letters, exactly as ISO writes them).
    """
    if not isinstance(code, str):
        raise TypeError(
            f"a currency is named by its ISO 4217 code, a str; got "
            f"{type(code).__name__} {code!r}"
        )
    found = CURRENCIES.get(code)
    if found is not None:
        return found
    raise UnknownCurrencyError(
        f"{code!r} is not an ISO 4217 currency code this platform prices in "
        "(three upper-case letters of a circulating currency, e.g. 'USD')"
    )


pin_class(Currency)
pin_constants(globals(), ("CURRENCIES", "_ISO_4217"))
for _currency in CURRENCIES.values():
    pin_frozen_value(_currency)
