"""The metric catalog — self-describing adapters for every billable quantity.

A *metric* is one thing a request consumes or produces that someone may put a
price on: input tokens, reasoning tokens, characters of text-to-speech input,
seconds of audio out, the router's measured wall time of a request, GPU
seconds a provider spent, images generated. :class:`MetricAdapter` describes
one completely, in data:

``code``          the name usage reports, meters and rate cards use
``dimension``     what it counts (:mod:`hyperdjango.units`) — its canonical
                  unit is the dimension's base unit
``unit``          the unit a raw report states it in by default (``ms`` for
                  the router's request timer, ``s`` for audio)
``direction``     input / output / internal to serving the request
``measured_by``   who may state it — router, provider, platform — or
                  ``derived``: computed from other metrics, never reported
``max_per_report`` the largest canonical quantity one report may carry — the
                  hostile-input bound, far above any real request
``parts``         the metric is the SUM of these metrics (``tokens_out`` =
                  ``content_tokens_out`` + ``reasoning_tokens``); the relation
                  is checked when all are reported and solves for the one
                  that is missing, refusing a negative remainder by name

A sum may have one REMAINDER part: a ``derived`` metric with no parts of its
own, never reported, that is whatever of the total the other parts do not
account for. ``tokens_in`` (every input token, cached ones included) is
``uncached_tokens_in`` + ``cached_tokens_in`` + ``cache_write_tokens_in``,
and ``uncached_tokens_in`` is its remainder: whenever ``tokens_in`` is
known, ``uncached_tokens_in`` is it less the cache parts the report states —
a cache part a report does not state counts none of the total (an unreported
cache read is ordinary input) — and parts that exceed the total are refused
by name, never floored at zero.

Router-measured timings are metrics too: ``queue_duration``,
``route_duration``, ``ttfb_duration``, ``ttft_duration``,
``ttft_content_duration`` and ``client_duration``, reported in microseconds
beside ``request_duration`` — the upstream wall time from dispatch to the
last generated token, never the router's own queue. A caller's invariant
between metrics that no sum states (a first byte before the first token) is
refused by name as :class:`ReportContradiction`.

Adapters live on a :class:`hyperdjango.extensions.Registry`
(:data:`METRICS`, :func:`register_metric`); the platform seeds the built-ins
below and applications register their own the same way. Every adapter
describes itself (:meth:`MetricAdapter.describe`, :func:`metric_catalog`) as
JSON a catalog endpoint, an OpenAPI description or a docs page can print.

Normalising a report
--------------------
:func:`normalise_usage` turns a raw usage report — ``{code: quantity}``, each
in the adapter's reporting unit or a unit the caller names — into exact
canonical quantities, with every refusal named: an unknown code, a derived
code someone reported, a code the reporter may not state, a float, a
negative, a fractional count, a quantity past its bound, parts that do not add
up to their total. The result's quantities are what a meter records and what a
rate card prices (:mod:`hyperdjango.pricing`).

Metering alignment
------------------
A meter dimension named by a metric code records that metric's CANONICAL
quantity: :meth:`MetricAdapter.dimension_spec` is the
:class:`~hyperdjango.metering.DimensionSpec` for it (unit = the canonical unit
code), :meth:`NormalisedUsage.meter_values` is the ``dimensions`` mapping
``MeterEngine.record`` takes, and a rate-card entry bound to the metric
(``RateCardEntry(..., metric=code)``) converts that canonical quantity into
whatever unit its price is written in.

Usage::

    from hyperdjango.metrics_catalog import MeasuredBy, normalise_usage

    usage = normalise_usage(
        {"tokens_out": 1200, "reasoning_tokens": 900, "audio_out_duration": 2500},
        units={"audio_out_duration": "ms"},
        reporter=MeasuredBy.PROVIDER,
    )
    usage.quantities["content_tokens_out"]   # Decimal("300")  (derived)
    usage.quantities["audio_out_duration"]   # Decimal("2.5")  (seconds)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from hyperdjango.enums import Enum
from hyperdjango.extensions import Registry
from hyperdjango.immortal import (
    immortal,
    object_setattr,
    pin_class,
    pin_constants,
    pin_frozen_value,
)
from hyperdjango.metering import METER_VALUE_MAX_PLACES, DimensionSpec
from hyperdjango.types import JSONValue
from hyperdjango.units import (
    UNITS,
    IncompatibleUnits,
    InexactQuantity,
    Quantity,
    Unit,
    UnitError,
    decimal_of_ratio,
    dimension_of,
    exact_ratio,
    unit_of,
)

__all__ = [
    "METRICS",
    "REPORT_MAX_METRICS",
    "MeasuredBy",
    "MetricAdapter",
    "MetricDirection",
    "MetricNotReportable",
    "NormalisedUsage",
    "RelationMismatch",
    "ReportContradiction",
    "UnknownMetric",
    "UsageOutOfBounds",
    "UsageRefused",
    "WholeCountBounds",
    "metric_catalog",
    "metric_of",
    "normalise_usage",
    "register_metric",
    "unregister_metric",
    "whole_count_bounds",
]


# ── Refusals ──────────────────────────────────────────────────────────────


class UsageRefused(UnitError):
    """A usage report refused, naming the metric and why."""


class UnknownMetric(UsageRefused):
    """A code no adapter is registered for."""


class MetricNotReportable(UsageRefused):
    """A derived metric someone reported, or a metric the reporter may not state."""


class UsageOutOfBounds(UsageRefused):
    """A quantity outside what the metric accepts: negative, fractional for a
    counted dimension, finer than a meter records, or past ``max_per_report``."""


class RelationMismatch(UsageRefused):
    """A metric's parts that do not add up to it, or that exceed it."""


class ReportContradiction(UsageRefused):
    """Quantities of one report that cannot all be true together — a caller's
    invariant between metrics that no sum states (a first token after the
    last)."""


REPORT_MAX_METRICS = 64
"""The most metric codes one report may carry."""

_CODE_SHOWN = 64
_CODE = immortal(re.compile(r"[a-z][a-z0-9_]{0,63}\Z"))


def _shown(code: str) -> str:
    """A reported code, bounded for an error message."""
    return repr(code[:_CODE_SHOWN] + ("…" if len(code) > _CODE_SHOWN else ""))


_SCALE = 10**METER_VALUE_MAX_PLACES
"""Canonical quantities are carried as integer counts of 10^-18 units: the
finest resolution a meter records and a ledger column holds."""


def _shown_ratio(numerator: int, denominator: int) -> str:
    """A quantity for an error message: its exact decimal, or ``n/d``."""
    try:
        return str(decimal_of_ratio(numerator, denominator))
    except InexactQuantity:
        return f"{numerator}/{denominator}"


def _shown_scaled(value: int) -> str:
    return str(decimal_of_ratio(value, _SCALE))


_RELATIONS: tuple[tuple[str, tuple[str, ...], str], ...] = ()
"""Every registered sum — ``(total, parts, remainder)``: the remainder is the
code of its one part that is derived and sums nothing itself, or empty —
rebuilt and pinned whenever a metric is registered or removed, so a report
reads one pinned tuple."""


# ── Adapters ──────────────────────────────────────────────────────────────


class MetricDirection(Enum):
    """Which way the quantity flows relative to the request."""

    INPUT = "input"
    OUTPUT = "output"
    INTERNAL = "internal"


class MeasuredBy(Enum):
    """Who states the quantity. ``DERIVED`` is never reported: it is computed
    from its ``parts``, or — a derived metric with no parts, a sum's
    REMAINDER — from the total it is a part of less that sum's other parts."""

    ROUTER = "router"
    PROVIDER = "provider"
    PLATFORM = "platform"
    DERIVED = "derived"


@dataclass(frozen=True, slots=True)
class MetricAdapter:
    """One metric, described completely. See the module docstring.

    Subclass to add metric-specific validation: :meth:`normalise` is the one
    method a report's value goes through.
    """

    code: str
    dimension: str
    unit: str
    direction: MetricDirection
    measured_by: MeasuredBy
    max_per_report: Decimal
    description: str = ""
    parts: tuple[str, ...] = ()
    # Resolved once: the reporting unit, the dimension's integrality, whether
    # the metric is derived, and the bound as a reduced integer pair. The
    # per-request path reads only these (no Fraction arithmetic, no enum
    # comparison — see hyperdjango.units.exact_ratio).
    _unit: Unit = field(init=False, repr=False, compare=False)
    _integral: bool = field(init=False, repr=False, compare=False)
    _derived: bool = field(init=False, repr=False, compare=False)
    _max_num: int = field(init=False, repr=False, compare=False)
    _max_den: int = field(init=False, repr=False, compare=False)
    # How a refusal names this metric, built once rather than per value.
    _what: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _CODE.match(self.code):
            raise UnitError(
                f"metric code {self.code!r} must be lowercase letters, digits and "
                f"underscores, starting with a letter, at most 64 characters"
            )
        dimension = dimension_of(self.dimension)
        unit = unit_of(self.unit)
        if unit.dimension != dimension.code:
            raise IncompatibleUnits(
                f"metric {self.code!r}: reporting unit {self.unit!r} measures "
                f"{unit.dimension}, not {dimension.code}"
            )
        if not isinstance(self.direction, MetricDirection):
            raise UnitError(
                f"metric {self.code!r}: direction must be a MetricDirection"
            )
        if not isinstance(self.measured_by, MeasuredBy):
            raise UnitError(f"metric {self.code!r}: measured_by must be a MeasuredBy")
        max_num, max_den = exact_ratio(
            self.max_per_report, f"metric {self.code!r} max_per_report"
        )
        if max_num <= 0:
            raise UnitError(f"metric {self.code!r}: max_per_report must be positive")
        parts = tuple(self.parts)
        if self.code in parts or len(set(parts)) != len(parts):
            raise UnitError(
                f"metric {self.code!r}: parts {parts} must be distinct and must "
                f"not include the metric itself"
            )
        if parts and len(parts) < 2:
            raise UnitError(f"metric {self.code!r}: a sum needs at least two parts")
        # A derived metric with no parts is a sum's remainder
        # (:attr:`remainder`); which sum is the one that names it.
        derived = self.measured_by is MeasuredBy.DERIVED
        object_setattr(
            self,
            "max_per_report",
            decimal_of_ratio(max_num, max_den, f"metric {self.code!r} max_per_report"),
        )
        object_setattr(self, "parts", parts)
        object_setattr(self, "_unit", unit)
        object_setattr(self, "_integral", dimension.integral)
        object_setattr(self, "_derived", derived)
        object_setattr(self, "_max_num", max_num)
        object_setattr(self, "_max_den", max_den)
        object_setattr(self, "_what", f"metric {self.code!r}")

    @property
    def remainder(self) -> bool:
        """Whether this metric is a sum's remainder: derived, summing nothing
        itself — the part of a total its sum's other parts leave."""
        return self._derived and not self.parts

    @property
    def canonical_unit(self) -> str:
        """The unit every recorded and rated quantity of this metric is in."""
        return dimension_of(self.dimension).base_unit

    def normalise(self, value: Quantity, unit: str = "") -> Decimal:
        """One reported value (in ``unit``, default the reporting unit) as its
        exact canonical quantity, or a named refusal."""
        return decimal_of_ratio(self.scaled(value, unit), _SCALE)

    def scaled(self, value: Quantity, unit: str = "") -> int:
        """:meth:`normalise` as an integer count of 10^-18 canonical units —
        the ledger's own resolution — so sums over a report stay in integers.

        Refused by name: a unit of another dimension, a float, a negative, a
        fraction of a counted unit, a quantity past ``max_per_report``, and a
        quantity finer than the 18 places a meter records.
        """
        if unit:
            given = unit_of(unit)
            if given.dimension != self.dimension:
                raise IncompatibleUnits(
                    f"metric {self.code!r} measures {self.dimension}; {unit!r} "
                    f"measures {given.dimension}"
                )
        else:
            given = self._unit
        numerator, denominator = exact_ratio(value, self._what)
        numerator *= given.factor_num
        denominator *= given.factor_den
        if numerator < 0:
            raise UsageOutOfBounds(
                f"metric {self.code!r}: {value} {given.code} is negative"
            )
        if self._integral and numerator % denominator:
            raise UsageOutOfBounds(
                f"metric {self.code!r} counts whole {self.canonical_unit}; "
                f"{value} {given.code} is {_shown_ratio(numerator, denominator)} "
                f"{self.canonical_unit}"
            )
        if numerator * self._max_den > self._max_num * denominator:
            raise UsageOutOfBounds(
                f"metric {self.code!r}: {_shown_ratio(numerator, denominator)} "
                f"{self.canonical_unit} exceeds the per-report bound "
                f"{self.max_per_report}"
            )
        top = numerator * _SCALE
        if top % denominator:
            raise UsageOutOfBounds(
                f"metric {self.code!r}: {_shown_ratio(numerator, denominator)} "
                f"{self.canonical_unit} is finer than the "
                f"{METER_VALUE_MAX_PLACES} decimal places a meter records"
            )
        return top // denominator

    def dimension_spec(self) -> DimensionSpec:
        """The meter dimension that records this metric's canonical quantity."""
        return DimensionSpec(self.code, "counter", self.canonical_unit, "sum")

    def describe(self) -> dict[str, JSONValue]:
        """This metric as JSON: stable keys, every number an exact string."""
        return {
            "code": self.code,
            "dimension": self.dimension,
            "canonical_unit": self.canonical_unit,
            "reporting_unit": self.unit,
            "units": sorted(
                name
                for name, unit in UNITS.snapshot().items()
                if unit.dimension == self.dimension and name == unit.code
            ),
            "direction": self.direction.value,
            "measured_by": self.measured_by.value,
            "max_per_report": str(self.max_per_report),
            "parts": list(self.parts),
            "description": self.description,
        }


METRICS: Registry[str, MetricAdapter] = Registry(
    subject="metric", call="register_metric", pin=True
)
"""Every metric adapter, by code."""


def _check_parts(adapter: MetricAdapter, known: Mapping[str, MetricAdapter]) -> None:
    """Refuse a sum whose parts are unknown, of another dimension, or whose
    remainder is not its alone (at most one per sum, one sum per remainder)."""
    remainders: list[str] = []
    for part in adapter.parts:
        found = known.get(part)
        if found is None:
            raise UnknownMetric(
                f"metric {adapter.code!r} sums {part!r}, which is not registered; "
                f"register its parts first"
            )
        if found.dimension != adapter.dimension:
            raise IncompatibleUnits(
                f"metric {adapter.code!r} ({adapter.dimension}) cannot sum "
                f"{part!r} ({found.dimension})"
            )
        if found.remainder:
            remainders.append(part)
            owners = sorted(
                other.code
                for other in known.values()
                if part in other.parts and other.code != adapter.code
            )
            if owners:
                raise UsageRefused(
                    f"metric {adapter.code!r} sums {part!r}, which is already "
                    f"the remainder of {owners[0]!r}; a remainder belongs to "
                    f"one sum"
                )
    if len(remainders) > 1:
        raise UsageRefused(
            f"metric {adapter.code!r} sums {len(remainders)} remainders "
            f"({', '.join(remainders)}); what the other parts leave of a total "
            f"is one quantity"
        )


def _publish_relations() -> None:
    """Rebuild :data:`_RELATIONS` from the registry and pin it."""
    global _RELATIONS  # noqa: PLW0603 — the module's one published table
    table = METRICS.snapshot()
    _RELATIONS = tuple(
        (
            adapter.code,
            adapter.parts,
            next((part for part in adapter.parts if table[part].remainder), ""),
        )
        for adapter in table.values()
        if adapter.parts
    )
    pin_constants(globals(), ("_RELATIONS",))


def register_metric(adapter: MetricAdapter, *, replace: bool = False) -> MetricAdapter:
    """Register an application's metric. Its parts must already be registered.

    The adapter and what it holds are pinned: a registered metric lives for
    the process and every report reads it from every request thread.
    """
    _check_parts(adapter, METRICS.snapshot())
    METRICS.register(adapter.code, adapter, replace=replace)
    pin_frozen_value(adapter)
    _publish_relations()
    return adapter


def unregister_metric(code: str) -> bool:
    """Remove a metric (and any sum it was the total of). Returns whether it
    was registered. A metric other metrics sum cannot be removed while they
    are registered."""
    users = [a.code for a in METRICS.snapshot().values() if code in a.parts]
    if users:
        raise UsageRefused(f"metric {code!r} is a part of {sorted(users)}")
    removed = METRICS.unregister(code)
    _publish_relations()
    return removed


def metric_of(code: str) -> MetricAdapter:
    """The adapter registered under ``code``, or :class:`UnknownMetric`."""
    adapter = METRICS.get(code)
    if adapter is None:
        raise UnknownMetric(f"unknown metric {_shown(code)}")
    return adapter


def metric_catalog() -> list[dict[str, JSONValue]]:
    """Every registered metric's description, in code order."""
    return [METRICS[code].describe() for code in sorted(METRICS.names())]


# ── Normalisation ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class NormalisedUsage:
    """A report's exact canonical quantities, reported and derived.

    Built once per report, so the constructor is written
    (``tests/test_hot_dataclass_shape.py``).
    """

    quantities: dict[str, Decimal]
    derived: frozenset[str]

    def __init__(self, quantities: dict[str, Decimal], derived: frozenset[str]) -> None:
        object_setattr(self, "quantities", quantities)
        object_setattr(self, "derived", derived)

    def meter_values(self) -> dict[str, Decimal]:
        """The ``dimensions`` mapping ``MeterEngine.record`` takes: every
        quantity, canonical, keyed by metric code."""
        return dict(self.quantities)

    def triples(self, meter: str) -> list[tuple[str, str, Decimal]]:
        """``(meter, code, quantity)`` rows for :func:`hyperdjango.pricing.rate`."""
        return [(meter, code, value) for code, value in self.quantities.items()]


def _parts_given(
    values: dict[str, int], parts: tuple[str, ...]
) -> tuple[int, str, int]:
    """The sum of ``parts`` the report states, one missing part and how many."""
    given = 0
    missing = ""
    missing_count = 0
    for part in parts:
        value = values.get(part)
        if value is None:
            missing = part
            missing_count += 1
        else:
            given += value
    return given, missing, missing_count


def _stated(values: dict[str, int], parts: tuple[str, ...]) -> str:
    return ", ".join(f"{p}={_shown_scaled(values[p])}" for p in parts if p in values)


def _solve_sums(
    values: dict[str, int],
    derived: set[str],
    relations: tuple[tuple[str, tuple[str, ...], str], ...],
) -> None:
    """Every sum to a fixpoint: a total from all its parts, a missing part
    from the total and the others; a remainder's sum only when the remainder
    is already known (derived by :func:`_solve`)."""
    for _ in range(len(relations) + 1):
        changed = False
        for code, parts, remainder in relations:
            if remainder and remainder not in values:
                # Settled by _solve's remainder pass, once no other sum can
                # still state one of its parts.
                continue
            total = values.get(code)
            given, missing, missing_count = _parts_given(values, parts)
            if total is None:
                if not missing_count:
                    values[code] = given
                    derived.add(code)
                    changed = True
                continue
            if not missing_count:
                if given != total:
                    raise RelationMismatch(
                        f"metric {code!r} is {_shown_scaled(total)} but its parts "
                        + ", ".join(f"{p}={_shown_scaled(values[p])}" for p in parts)
                        + f" sum to {_shown_scaled(given)}"
                    )
                continue
            if given > total:
                raise RelationMismatch(
                    f"the reported parts of {code!r} ({_stated(values, parts)}) "
                    f"exceed {code}={_shown_scaled(total)}"
                )
            if remainder:
                # The remainder is known; the parts a report leaves unstated
                # count none of the total (the remainder took it).
                continue
            if missing_count == 1:
                values[missing] = total - given
                derived.add(missing)
                changed = True
        if not changed:
            return


def _solve(values: dict[str, int], derived: set[str]) -> None:
    """Check every sum relation the report touches and derive what it can.

    ``values`` are scaled integers (:meth:`MetricAdapter.scaled`), so every
    sum and difference here is exact integer arithmetic. Sums are solved to a
    fixpoint first; then each remainder whose total is known is what the
    stated parts leave of it (a part the report does not state counts none),
    refused by name when they exceed the total; and the sums are solved again
    with the remainders known (``tokens`` from ``tokens_in``).
    """
    relations = _RELATIONS
    _solve_sums(values, derived, relations)
    found = False
    for code, parts, remainder in relations:
        if not remainder or remainder in values:
            continue
        total = values.get(code)
        if total is None:
            continue
        given, _, _ = _parts_given(values, parts)
        if given > total:
            raise RelationMismatch(
                f"the reported parts of {code!r} ({_stated(values, parts)}) exceed "
                f"{code}={_shown_scaled(total)}; the {remainder} they leave would "
                f"be negative"
            )
        values[remainder] = total - given
        derived.add(remainder)
        found = True
    if found:
        _solve_sums(values, derived, relations)


def normalise_usage(
    report: Mapping[str, Quantity],
    *,
    units: Mapping[str, str] | None = None,
    reporter: MeasuredBy | None = None,
) -> NormalisedUsage:
    """A raw usage report as exact canonical quantities, or a named refusal.

    ``report`` maps metric codes to quantities in each metric's reporting
    unit; ``units`` names another unit (of the same dimension) for any code.
    With ``reporter`` given, a code whose adapter is measured by someone else
    is refused. Sum relations are checked and missing members derived; a
    derived code may not be reported.
    """
    if len(report) > REPORT_MAX_METRICS:
        raise UsageOutOfBounds(
            f"a usage report carries {len(report)} metrics; at most "
            f"{REPORT_MAX_METRICS} are accepted"
        )
    named_units = units if units is not None else {}
    for code in named_units:
        if code not in report:
            raise UsageRefused(
                f"a unit is named for {_shown(code)}, which is not reported"
            )
    metrics = METRICS.snapshot()
    values: dict[str, int] = {}
    for code, value in report.items():
        adapter = metrics.get(code)
        if adapter is None:
            raise UnknownMetric(f"unknown metric {_shown(code)} in a usage report")
        if adapter._derived:  # noqa: SLF001 — same module
            raise MetricNotReportable(
                f"metric {code!r} is derived from {', '.join(adapter.parts)}; "
                f"report those instead"
            )
        if reporter is not None and adapter.measured_by is not reporter:
            raise MetricNotReportable(
                f"metric {code!r} is measured by the {adapter.measured_by.value}; "
                f"the {reporter.value} may not report it"
            )
        values[code] = adapter.scaled(value, named_units.get(code, ""))
    derived: set[str] = set()
    _solve(values, derived)
    return NormalisedUsage(
        {code: decimal_of_ratio(value, _SCALE) for code, value in values.items()},
        frozenset(derived),
    )


@dataclass(frozen=True, slots=True, eq=False)
class WholeCountBounds:
    """What :func:`normalise_usage` decides about a report of whole counts of
    one ``unit`` by ``reporter``, reduced to one integer per metric.

    For a metric that takes part in no sum and validates nothing of its own,
    a whole count ``v`` of a unit the metric's dimension accepts at a meter's
    resolution is taken by :func:`normalise_usage` exactly when
    ``0 <= v <= maxima[code]`` — every other check it makes (a known metric,
    not derived, this reporter's, the unit's dimension, a fraction of a
    counted unit, the 18 places) is decided once, when the bounds are built,
    and refused by name there. A request path that states the same whole
    counts on every call (a router's microsecond timings) checks one
    comparison per value instead of an exact-ratio normalisation it would
    throw away.

    ``source`` is the registry table the bounds were derived from:
    :meth:`current` says whether it is still the published one, so a holder
    rebuilds after a metric is registered or replaced and never checks
    against a bound the catalog no longer states.
    """

    unit: str
    reporter: MeasuredBy
    source: dict[str, MetricAdapter]
    maxima: dict[str, int]

    def current(self) -> bool:
        """Whether the catalog still publishes the table these came from."""
        return METRICS.snapshot() is self.source


def whole_count_bounds(
    codes: tuple[str, ...], *, unit: str, reporter: MeasuredBy
) -> WholeCountBounds:
    """The largest whole count of ``unit`` each of ``codes`` takes in one
    report by ``reporter`` (:class:`WholeCountBounds`), pinned: the holder
    reads it from every request thread.

    Refused by name, because a bound alone would not decide the report the
    way :func:`normalise_usage` does: an unknown metric, a derived one,
    another reporter's, one that takes part in a sum (the sum is checked
    across the report), one whose adapter class validates values of its own,
    a unit of another dimension, a unit that is a fraction of a counted unit,
    and a unit finer than the places a meter records.
    """
    table = METRICS.snapshot()
    given = unit_of(unit)
    in_sums = {member for total, parts, _ in _RELATIONS for member in (total, *parts)}
    maxima: dict[str, int] = {}
    for code in codes:
        adapter = table.get(code)
        if adapter is None:
            raise UnknownMetric(f"unknown metric {_shown(code)}")
        if type(adapter) is not MetricAdapter:
            raise UsageRefused(
                f"metric {code!r} is a {type(adapter).__name__}, which validates "
                f"values of its own; report it through normalise_usage"
            )
        if adapter._derived:  # noqa: SLF001 — same module
            raise MetricNotReportable(f"metric {code!r} is derived, never reported")
        if adapter.measured_by is not reporter:
            raise MetricNotReportable(
                f"metric {code!r} is measured by the {adapter.measured_by.value}; "
                f"the {reporter.value} may not report it"
            )
        if code in in_sums:
            raise UsageRefused(
                f"metric {code!r} takes part in a sum, which is checked across a "
                f"report; its bound alone does not decide one"
            )
        if given.dimension != adapter.dimension:
            raise IncompatibleUnits(
                f"metric {code!r} measures {adapter.dimension}; {unit!r} "
                f"measures {given.dimension}"
            )
        if adapter._integral and given.factor_num % given.factor_den:  # noqa: SLF001
            raise UsageRefused(
                f"metric {code!r} counts whole {adapter.canonical_unit}; one "
                f"{unit} is a fraction of one"
            )
        if (_SCALE * given.factor_num) % given.factor_den:
            raise UsageRefused(
                f"one {unit} is finer than the {METER_VALUE_MAX_PLACES} decimal "
                f"places a meter records"
            )
        maxima[code] = (adapter._max_num * given.factor_den) // (  # noqa: SLF001
            adapter._max_den * given.factor_num  # noqa: SLF001
        )
    bounds = WholeCountBounds(given.code, reporter, table, maxima)
    pin_frozen_value(bounds)
    return bounds


# ── Built-in metrics ──────────────────────────────────────────────────────

_IN, _OUT, _INT = (
    MetricDirection.INPUT,
    MetricDirection.OUTPUT,
    MetricDirection.INTERNAL,
)
_PROVIDER, _ROUTER = MeasuredBy.PROVIDER, MeasuredBy.ROUTER
_PLATFORM, _DERIVED = MeasuredBy.PLATFORM, MeasuredBy.DERIVED
_TOKENS_MAX = Decimal(10**9)
_CHARS_MAX = Decimal(10**10)
_SECONDS_MAX = Decimal(10**7)
_TIMING_MAX = Decimal(3600)
"""One hour, in seconds: the longest an attempt's router-measured timing may
be — far past any deadline a request is answered under."""

_BUILTIN_METRICS: tuple[MetricAdapter, ...] = (
    MetricAdapter(
        "requests",
        "requests",
        "requests",
        _INT,
        _PLATFORM,
        Decimal(10**6),
        "Requests served",
    ),
    MetricAdapter(
        "cached_tokens_in",
        "tokens",
        "tokens",
        _IN,
        _PROVIDER,
        _TOKENS_MAX,
        "Input tokens read from a prompt cache",
    ),
    MetricAdapter(
        "cache_write_tokens_in",
        "tokens",
        "tokens",
        _IN,
        _PROVIDER,
        _TOKENS_MAX,
        "Input tokens written to a prompt cache",
    ),
    MetricAdapter(
        "uncached_tokens_in",
        "tokens",
        "tokens",
        _IN,
        _DERIVED,
        _TOKENS_MAX,
        "Input tokens neither read from nor written to a prompt cache",
    ),
    MetricAdapter(
        "tokens_in",
        "tokens",
        "tokens",
        _IN,
        _PROVIDER,
        _TOKENS_MAX,
        "Every input (prompt) token, cached ones included",
        ("uncached_tokens_in", "cached_tokens_in", "cache_write_tokens_in"),
    ),
    MetricAdapter(
        "content_tokens_out",
        "tokens",
        "tokens",
        _OUT,
        _PROVIDER,
        _TOKENS_MAX,
        "Output tokens of the visible completion",
    ),
    MetricAdapter(
        "reasoning_tokens",
        "tokens",
        "tokens",
        _OUT,
        _PROVIDER,
        _TOKENS_MAX,
        "Output tokens spent on reasoning, not shown in the completion",
    ),
    MetricAdapter(
        "tokens_out",
        "tokens",
        "tokens",
        _OUT,
        _PROVIDER,
        _TOKENS_MAX,
        "All output tokens: content plus reasoning",
        ("content_tokens_out", "reasoning_tokens"),
    ),
    MetricAdapter(
        "tokens",
        "tokens",
        "tokens",
        _INT,
        _DERIVED,
        2 * _TOKENS_MAX,
        "Input plus output tokens: what a token allowance caps",
        ("tokens_in", "tokens_out"),
    ),
    MetricAdapter(
        "characters_in",
        "characters",
        "characters",
        _IN,
        _ROUTER,
        _CHARS_MAX,
        "Characters of input text",
    ),
    MetricAdapter(
        "characters_out",
        "characters",
        "characters",
        _OUT,
        _ROUTER,
        _CHARS_MAX,
        "Characters of output text",
    ),
    MetricAdapter(
        "audio_in_duration",
        "duration",
        "s",
        _IN,
        _PROVIDER,
        _SECONDS_MAX,
        "Duration of input audio",
    ),
    MetricAdapter(
        "audio_out_duration",
        "duration",
        "s",
        _OUT,
        _PROVIDER,
        _SECONDS_MAX,
        "Duration of generated audio",
    ),
    MetricAdapter(
        "request_duration",
        "duration",
        "ms",
        _INT,
        _ROUTER,
        Decimal(10**6),
        "Upstream wall time of the request, measured by the router: from "
        "dispatch to the last generated token (or the terminal failure) — "
        "never the router's own queue",
    ),
    MetricAdapter(
        "queue_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From the router holding the whole request to its dispatch upstream "
        "(routing, admission and the router's own queue)",
    ),
    MetricAdapter(
        "route_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From the router holding the whole request to the accept that chose its offer",
    ),
    MetricAdapter(
        "ttfb_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From dispatch to the first byte of the upstream response",
    ),
    MetricAdapter(
        "ttft_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From dispatch to the first generated token, reasoning or content",
    ),
    MetricAdapter(
        "ttft_content_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From dispatch to the first content (non-reasoning) token or tool call",
    ),
    MetricAdapter(
        "client_duration",
        "duration",
        "us",
        _INT,
        _ROUTER,
        _TIMING_MAX,
        "From the router holding the whole request to the response fully "
        "written to the client (or the client gone): what the client felt",
    ),
    MetricAdapter(
        "gpu_time",
        "duration",
        "s",
        _INT,
        _PROVIDER,
        _SECONDS_MAX,
        "Accelerator time the provider spent on the request",
    ),
    MetricAdapter(
        "images_in",
        "images",
        "images",
        _IN,
        _PROVIDER,
        Decimal(10**4),
        "Images given as input",
    ),
    MetricAdapter(
        "images_out",
        "images",
        "images",
        _OUT,
        _PROVIDER,
        Decimal(10**4),
        "Images generated",
    ),
)


def _seed_builtins() -> None:
    table: dict[str, MetricAdapter] = {}
    for adapter in _BUILTIN_METRICS:
        _check_parts(adapter, table)
        pin_frozen_value(adapter)
        table[adapter.code] = adapter
    METRICS.seed(table)
    _publish_relations()


_seed_builtins()

for _cls in (
    MetricAdapter,
    NormalisedUsage,
    WholeCountBounds,
    MetricDirection,
    MeasuredBy,
):
    pin_class(_cls)
# A report compares its reporter against each adapter's `measured_by`.
for _member in (*MetricDirection, *MeasuredBy):
    immortal(_member)
pin_constants(globals(), ("_SCALE",))
