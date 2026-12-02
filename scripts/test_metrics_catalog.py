"""Metric adapters: registration, self-description, normalisation of raw usage
reports into canonical quantities, sum relations and their refusals
(hyperdjango.metrics_catalog).

# hyper-test: unit
"""

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.metering import DimensionSpec
from hyperdjango.metrics_catalog import (
    METRICS,
    REPORT_MAX_METRICS,
    MeasuredBy,
    MetricAdapter,
    MetricDirection,
    MetricNotReportable,
    RelationMismatch,
    UnknownMetric,
    UsageOutOfBounds,
    UsageRefused,
    metric_catalog,
    metric_of,
    normalise_usage,
    register_metric,
    unregister_metric,
    whole_count_bounds,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.token_metering import TOKEN_DIMENSIONS
from hyperdjango.units import IncompatibleUnits, InexactQuantity, UnitError

BUILTINS = (
    "audio_in_duration",
    "audio_out_duration",
    "cache_write_tokens_in",
    "cached_tokens_in",
    "characters_in",
    "characters_out",
    "client_duration",
    "content_tokens_out",
    "gpu_time",
    "images_in",
    "images_out",
    "queue_duration",
    "reasoning_tokens",
    "request_duration",
    "requests",
    "route_duration",
    "tokens",
    "tokens_in",
    "tokens_out",
    "ttfb_duration",
    "ttft_content_duration",
    "ttft_duration",
    "uncached_tokens_in",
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


def test_builtins_registered() -> None:
    check("builtins.all present", set(BUILTINS) <= set(METRICS.names()))
    check(
        "builtins.tokens_out parts",
        metric_of("tokens_out").parts == ("content_tokens_out", "reasoning_tokens"),
    )
    check(
        "builtins.request_duration by router",
        metric_of("request_duration").measured_by is MeasuredBy.ROUTER,
    )
    check(
        "builtins.request_duration reports ms",
        metric_of("request_duration").unit == "ms",
    )
    check(
        "builtins.gpu_time by provider",
        metric_of("gpu_time").measured_by is MeasuredBy.PROVIDER,
    )
    check(
        "builtins.canonical duration is s",
        metric_of("audio_in_duration").canonical_unit == "s",
    )


def test_describe_schema_is_stable() -> None:
    described = metric_of("tokens_out").describe()
    check(
        "describe.tokens_out exact",
        described
        == {
            "code": "tokens_out",
            "dimension": "tokens",
            "canonical_unit": "tokens",
            "reporting_unit": "tokens",
            "units": ["K_tokens", "M_tokens", "tokens"],
            "direction": "output",
            "measured_by": "provider",
            "max_per_report": "1000000000",
            "parts": ["content_tokens_out", "reasoning_tokens"],
            "description": "All output tokens: content plus reasoning",
        },
        str(described),
    )
    keys = {
        "code",
        "dimension",
        "canonical_unit",
        "reporting_unit",
        "units",
        "direction",
        "measured_by",
        "max_per_report",
        "parts",
        "description",
    }
    catalog = metric_catalog()
    check(
        "catalog.sorted by code",
        [m["code"] for m in catalog] == sorted(m["code"] for m in catalog),
    )
    check("catalog.every entry has the keys", all(set(m) == keys for m in catalog))
    audio = next(m for m in catalog if m["code"] == "audio_out_duration")
    check(
        "catalog.audio units",
        audio["units"] == ["h", "min", "ms", "ns", "s", "us"],
        str(audio["units"]),
    )


def test_normalise() -> None:
    usage = normalise_usage(
        {"tokens_out": 1200, "reasoning_tokens": 900, "audio_out_duration": 2500},
        units={"audio_out_duration": "ms"},
        reporter=MeasuredBy.PROVIDER,
    )
    check("norm.content derived", usage.quantities["content_tokens_out"] == 300)
    check(
        "norm.audio ms to s", usage.quantities["audio_out_duration"] == Decimal("2.5")
    )
    check("norm.derived named", usage.derived == frozenset({"content_tokens_out"}))
    check(
        "norm.values are Decimal",
        all(type(v) is Decimal for v in usage.quantities.values()),
    )

    # Parts given, total derived; and the nested `tokens` total.
    parts = normalise_usage(
        {"tokens_in": 10, "content_tokens_out": 5, "reasoning_tokens": 7}
    )
    check("norm.total from parts", parts.quantities["tokens_out"] == 12)
    check("norm.nested total", parts.quantities["tokens"] == 22)
    check(
        "norm.derived set",
        parts.derived == frozenset({"tokens_out", "tokens", "uncached_tokens_in"}),
        str(parts.derived),
    )

    # All three given and consistent.
    full = normalise_usage(
        {"tokens_out": 12, "content_tokens_out": 5, "reasoning_tokens": 7}
    )
    check("norm.consistent report", full.derived == frozenset())

    check(
        "norm.request_duration from ms",
        normalise_usage({"request_duration": 1234}).quantities["request_duration"]
        == Decimal("1.234"),
    )
    check(
        "norm.K chars",
        normalise_usage(
            {"characters_in": "1.5"}, units={"characters_in": "K_characters"}
        ).quantities["characters_in"]
        == 1500,
    )
    check(
        "norm.zero allowed",
        normalise_usage({"images_out": 0}).quantities["images_out"] == 0,
    )
    check(
        "norm.meter values",
        normalise_usage({"gpu_time": Decimal("0.25")}).meter_values()
        == {"gpu_time": Decimal("0.25")},
    )
    check(
        "norm.triples",
        normalise_usage({"images_out": 2}).triples("img")
        == [("img", "images_out", Decimal(2))],
    )


def test_refusals() -> None:
    _refused(
        "refuse.reasoning exceeds total",
        RelationMismatch,
        lambda: normalise_usage({"tokens_out": 500, "reasoning_tokens": 900}),
        "reasoning_tokens=900",
        "tokens_out=500",
    )
    _refused(
        "refuse.parts disagree with total",
        RelationMismatch,
        lambda: normalise_usage(
            {"tokens_out": 10, "content_tokens_out": 5, "reasoning_tokens": 7}
        ),
        "sum to 12",
    )
    _refused(
        "refuse.unknown metric",
        UnknownMetric,
        lambda: normalise_usage({"bogons": 1}),
        "bogons",
    )
    _refused(
        "refuse.derived reported",
        MetricNotReportable,
        lambda: normalise_usage({"tokens": 5}),
        "derived",
    )
    _refused(
        "refuse.provider reports router metric",
        MetricNotReportable,
        lambda: normalise_usage({"request_duration": 5}, reporter=MeasuredBy.PROVIDER),
        "router",
    )
    _refused(
        "refuse.float",
        InexactQuantity,
        lambda: normalise_usage({"tokens_in": 1.0}),
        "float",
    )
    _refused(
        "refuse.negative",
        UsageOutOfBounds,
        lambda: normalise_usage({"tokens_in": -1}),
        "negative",
    )
    _refused(
        "refuse.fractional tokens",
        UsageOutOfBounds,
        lambda: normalise_usage({"tokens_in": Decimal("1.5")}),
        "whole tokens",
    )
    _refused(
        "refuse.over bound",
        UsageOutOfBounds,
        lambda: normalise_usage({"tokens_in": 10**9 + 1}),
        "per-report bound",
    )
    check(
        "bound.at bound accepted",
        normalise_usage({"tokens_in": 10**9}).quantities["tokens_in"] == 10**9,
    )
    _refused(
        "refuse.unit of another dimension",
        IncompatibleUnits,
        lambda: normalise_usage({"gpu_time": 1}, units={"gpu_time": "GiB"}),
    )
    _refused(
        "refuse.unit named for an unreported code",
        UnitError,
        lambda: normalise_usage({"gpu_time": 1}, units={"audio_in_duration": "ms"}),
    )
    _refused(
        "refuse.finer than a meter records",
        UsageOutOfBounds,
        lambda: normalise_usage(
            {"gpu_time": Decimal("1E-10")}, units={"gpu_time": "ns"}
        ),
        "decimal places",
    )
    too_many = {f"m{i}": 1 for i in range(REPORT_MAX_METRICS + 1)}
    _refused(
        "refuse.too many metrics",
        UsageOutOfBounds,
        lambda: normalise_usage(too_many),
        "at most",
    )
    _refused(
        "refuse.long code is bounded in the message",
        UnknownMetric,
        lambda: normalise_usage({"x" * 100_000: 1}),
        "…",
    )


def test_input_tokens_remainder() -> None:
    """tokens_in is every input token; uncached_tokens_in is what the cache
    parts a report states leave of it — a part not stated counts none, parts
    past the total are refused by name, and the remainder is never reported."""
    check(
        "remainder.tokens_in parts",
        metric_of("tokens_in").parts
        == ("uncached_tokens_in", "cached_tokens_in", "cache_write_tokens_in"),
    )
    check("remainder.uncached is one", metric_of("uncached_tokens_in").remainder)
    check("remainder.cached is not", not metric_of("cached_tokens_in").remainder)
    both = normalise_usage(
        {"tokens_in": 15_000, "cached_tokens_in": 4_000, "cache_write_tokens_in": 1_000}
    )
    check(
        "remainder.uncached = total less both cache parts",
        both.quantities["uncached_tokens_in"] == 10_000,
        str(both.quantities),
    )
    check(
        "remainder.derived names only the remainder",
        both.derived == frozenset({"uncached_tokens_in"}),
        str(both.derived),
    )
    read_only = normalise_usage({"tokens_in": 15_000, "cached_tokens_in": 5_000})
    check(
        "remainder.an unstated cache write counts none",
        read_only.quantities["uncached_tokens_in"] == 10_000
        and "cache_write_tokens_in" not in read_only.quantities,
        str(read_only.quantities),
    )
    plain = normalise_usage({"tokens_in": 800, "tokens_out": 150})
    check(
        "remainder.no cache parts: every input token is uncached, tokens nested",
        plain.quantities["uncached_tokens_in"] == 800
        and plain.quantities["tokens"] == 950,
        str(plain.quantities),
    )
    check(
        "remainder.no total: nothing derived",
        "uncached_tokens_in" not in normalise_usage({"cached_tokens_in": 5}).quantities,
    )
    _refused(
        "remainder.cache parts past the total are refused by name",
        RelationMismatch,
        lambda: normalise_usage(
            {"tokens_in": 1_000, "cached_tokens_in": 900, "cache_write_tokens_in": 200}
        ),
        "cached_tokens_in=900",
        "cache_write_tokens_in=200",
        "tokens_in=1000",
        "uncached_tokens_in",
        "negative",
    )
    _refused(
        "remainder.never reported",
        MetricNotReportable,
        lambda: normalise_usage({"tokens_in": 10, "uncached_tokens_in": 10}),
        "uncached_tokens_in",
    )
    check(
        "remainder.parts at the total leave zero",
        normalise_usage({"tokens_in": 7, "cached_tokens_in": 7}).quantities[
            "uncached_tokens_in"
        ]
        == 0,
    )
    _refused(
        "remainder.a second sum may not claim it",
        UsageRefused,
        lambda: register_metric(
            MetricAdapter(
                "claims_remainder_test",
                "tokens",
                "tokens",
                MetricDirection.INPUT,
                MeasuredBy.PROVIDER,
                Decimal(1),
                parts=("uncached_tokens_in", "cached_tokens_in"),
            )
        ),
        "already the remainder of 'tokens_in'",
    )


def test_router_timings() -> None:
    """The router's timings are ordinary metrics in microseconds, refused by
    name from anyone else and past an hour."""
    codes = (
        "queue_duration",
        "route_duration",
        "ttfb_duration",
        "ttft_duration",
        "ttft_content_duration",
        "client_duration",
    )
    check(
        "timing.every one by the router in us",
        all(
            metric_of(code).measured_by is MeasuredBy.ROUTER
            and metric_of(code).unit == "us"
            and metric_of(code).dimension == "duration"
            for code in codes
        ),
    )
    usage = normalise_usage(
        {"ttft_duration": 250_000, "request_duration": 1_500},
        reporter=MeasuredBy.ROUTER,
    )
    check(
        "timing.us to seconds",
        usage.quantities["ttft_duration"] == Decimal("0.25")
        and usage.quantities["request_duration"] == Decimal("1.5"),
        str(usage.quantities),
    )
    check(
        "timing.an hour is the bound",
        normalise_usage({"ttfb_duration": 3_600_000_000}).quantities["ttfb_duration"]
        == 3600,
    )
    _refused(
        "timing.past an hour refused",
        UsageOutOfBounds,
        lambda: normalise_usage({"ttfb_duration": 3_600_000_001}),
        "ttfb_duration",
        "per-report bound",
    )
    _refused(
        "timing.a provider may not report one",
        MetricNotReportable,
        lambda: normalise_usage({"ttft_duration": 1}, reporter=MeasuredBy.PROVIDER),
        "router",
    )
    check(
        "timing.request_duration is dispatch to last token",
        "never the router's own queue" in metric_of("request_duration").description,
    )


def _normalises(code: str, value: int, unit: str) -> bool:
    try:
        normalise_usage({code: value}, units={code: unit}, reporter=MeasuredBy.ROUTER)
    except UsageRefused:
        return False
    return True


def test_whole_count_bounds() -> None:
    """``whole_count_bounds`` decides a whole count exactly as
    ``normalise_usage`` does — at the bound, one over it, zero and minus one,
    in the reporting unit and another — and refuses by name what a bound
    alone cannot decide."""
    codes = ("queue_duration", "ttft_duration", "request_duration")
    for unit in ("us", "ms"):
        bounds = whole_count_bounds(codes, unit=unit, reporter=MeasuredBy.ROUTER)
        for code in codes:
            top = bounds.maxima[code]
            agree = all(
                _normalises(code, value, unit) == (0 <= value <= top)
                for value in (-1, 0, 1, top - 1, top, top + 1)
            )
            check(f"whole.{unit}.{code} bound agrees with normalise_usage", agree)
    micro = whole_count_bounds(codes, unit="us", reporter=MeasuredBy.ROUTER)
    check(
        "whole.an hour of microseconds for a timing",
        micro.maxima["queue_duration"] == 3_600_000_000,
        str(micro.maxima),
    )
    check(
        "whole.request_duration's own bound",
        micro.maxima["request_duration"] == 10**6 * 10**6,
        str(micro.maxima),
    )
    check("whole.current while the catalog is unchanged", micro.current())
    _refused(
        "whole.unknown metric",
        UnknownMetric,
        lambda: whole_count_bounds(
            ("no_such_metric",), unit="us", reporter=MeasuredBy.ROUTER
        ),
        "no_such_metric",
    )
    _refused(
        "whole.another reporter's metric",
        MetricNotReportable,
        lambda: whole_count_bounds(
            ("ttft_duration",), unit="us", reporter=MeasuredBy.PROVIDER
        ),
        "router",
    )
    _refused(
        "whole.a derived metric",
        MetricNotReportable,
        lambda: whole_count_bounds(
            ("uncached_tokens_in",), unit="tokens", reporter=MeasuredBy.DERIVED
        ),
        "derived",
    )
    _refused(
        "whole.a metric in a sum",
        UsageRefused,
        lambda: whole_count_bounds(
            ("tokens_out",), unit="tokens", reporter=MeasuredBy.PROVIDER
        ),
        "sum",
    )
    _refused(
        "whole.a unit of another dimension",
        IncompatibleUnits,
        lambda: whole_count_bounds(
            ("ttft_duration",), unit="tokens", reporter=MeasuredBy.ROUTER
        ),
        "duration",
    )
    adapter = MetricAdapter(
        "whole_bound_probe",
        "duration",
        "us",
        MetricDirection.INTERNAL,
        MeasuredBy.ROUTER,
        Decimal(1),
    )
    register_metric(adapter)
    try:
        check("whole.stale after a registration", not micro.current())
    finally:
        unregister_metric("whole_bound_probe")


def test_registration() -> None:
    adapter = MetricAdapter(
        "tts_characters_test",
        "characters",
        "characters",
        MetricDirection.INPUT,
        MeasuredBy.ROUTER,
        Decimal(10**6),
        "Characters sent to speech synthesis",
    )
    register_metric(adapter)
    check("reg.registered", metric_of("tts_characters_test") is adapter)
    check("reg.idempotent", register_metric(adapter) is adapter)
    check(
        "reg.dimension spec",
        adapter.dimension_spec()
        == DimensionSpec("tts_characters_test", "counter", "characters", "sum"),
    )
    _refused(
        "reg.rebinding refused",
        ValueError,
        lambda: register_metric(
            MetricAdapter(
                "tts_characters_test",
                "tokens",
                "tokens",
                MetricDirection.INPUT,
                MeasuredBy.ROUTER,
                Decimal(1),
            )
        ),
        "already bound",
    )
    check("reg.unregistered", unregister_metric("tts_characters_test"))
    _refused(
        "reg.a part cannot be removed",
        UsageRefused,
        lambda: unregister_metric("tokens_in"),
    )
    _refused(
        "reg.unit of another dimension",
        IncompatibleUnits,
        lambda: MetricAdapter(
            "x_test",
            "duration",
            "tokens",
            MetricDirection.INPUT,
            MeasuredBy.ROUTER,
            Decimal(1),
        ),
    )
    _refused(
        "reg.parts of another dimension",
        IncompatibleUnits,
        lambda: register_metric(
            MetricAdapter(
                "mixed_test",
                "tokens",
                "tokens",
                MetricDirection.OUTPUT,
                MeasuredBy.DERIVED,
                Decimal(1),
                parts=("tokens_in", "gpu_time"),
            )
        ),
    )
    _refused(
        "reg.unregistered part",
        UnknownMetric,
        lambda: register_metric(
            MetricAdapter(
                "orphan_test",
                "tokens",
                "tokens",
                MetricDirection.OUTPUT,
                MeasuredBy.DERIVED,
                Decimal(1),
                parts=("tokens_in", "nope_test"),
            )
        ),
    )
    loose = MetricAdapter(
        "d_test",
        "tokens",
        "tokens",
        MetricDirection.OUTPUT,
        MeasuredBy.DERIVED,
        Decimal(1),
    )
    check("reg.derived without parts is a remainder", loose.remainder)
    register_metric(loose)
    register_metric(
        MetricAdapter(
            "d_part_test",
            "tokens",
            "tokens",
            MetricDirection.OUTPUT,
            MeasuredBy.PROVIDER,
            Decimal(1),
        )
    )
    _refused(
        "reg.two remainders in one sum",
        UsageRefused,
        lambda: register_metric(
            MetricAdapter(
                "d_sum_test",
                "tokens",
                "tokens",
                MetricDirection.OUTPUT,
                MeasuredBy.PROVIDER,
                Decimal(2),
                parts=("d_test", "uncached_tokens_in"),
            )
        ),
        "remainder",
    )
    unregister_metric("d_part_test")
    unregister_metric("d_test")
    _refused(
        "reg.bad code",
        UnitError,
        lambda: MetricAdapter(
            "Bad-Code",
            "tokens",
            "tokens",
            MetricDirection.OUTPUT,
            MeasuredBy.PROVIDER,
            Decimal(1),
        ),
    )


def test_token_meter_is_built_from_adapters() -> None:
    check(
        "tokenmeter.dimensions",
        (
            DimensionSpec("requests", "counter", "requests", "sum"),
            DimensionSpec("tokens_in", "counter", "tokens", "sum"),
            DimensionSpec("tokens_out", "counter", "tokens", "sum"),
            DimensionSpec("tokens", "counter", "tokens", "sum"),
        )
        == TOKEN_DIMENSIONS,
        str(TOKEN_DIMENSIONS),
    )


def main() -> bool:
    test_builtins_registered()
    test_describe_schema_is_stable()
    test_normalise()
    test_refusals()
    test_input_tokens_remainder()
    test_router_timings()
    test_whole_count_bounds()
    test_registration()
    test_token_meter_is_built_from_adapters()
    return finish()


if __name__ == "__main__":
    run_main(main)
