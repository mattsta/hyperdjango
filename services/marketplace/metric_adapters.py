"""The marketplace's own metric adapters — the quantities it sells that the
platform's metric catalog does not define.

Every quantity of the marketplace's metric catalog
(:class:`~services.marketplace.models.MetricDefinition`) is a metric of the
platform's catalog (:mod:`hyperdjango.metrics_catalog`): its adapter says
what it counts, its canonical unit, who measures it and which sums it is a
part of, so a usage report is normalised, a meter records it and a rate card
prices it the way every other metric is — no metric is special. Most codes
are the platform's own built-ins (``tokens_in`` — every input token — and
its parts ``uncached_tokens_in``, ``cached_tokens_in`` and
``cache_write_tokens_in``, ``content_tokens_out``, ``reasoning_tokens``,
``tokens_out``, ``characters_in``, ``audio_out_duration``,
``request_duration`` …); the two here are the marketplace's, registered once
when the service is imported, the same way an application registers any
metric:

``web_search``   searches the model ran, counted in calls
``tool_calls``   tool calls in the completion, counted in calls

Usage::

    from services.marketplace.metric_adapters import MARKETPLACE_METRICS
    [adapter.code for adapter in MARKETPLACE_METRICS]
"""

from decimal import Decimal

from hyperdjango.metrics_catalog import (
    MeasuredBy,
    MetricAdapter,
    MetricDirection,
    register_metric,
)

_CALLS_MAX = Decimal(10**6)

MARKETPLACE_METRICS: tuple[MetricAdapter, ...] = (
    register_metric(
        MetricAdapter(
            "web_search",
            "requests",
            "calls",
            MetricDirection.INTERNAL,
            MeasuredBy.PROVIDER,
            _CALLS_MAX,
            "Web searches the model ran for the request",
        )
    ),
    register_metric(
        MetricAdapter(
            "tool_calls",
            "requests",
            "calls",
            MetricDirection.OUTPUT,
            MeasuredBy.PROVIDER,
            _CALLS_MAX,
            "Tool calls in the completion",
        )
    ),
)
"""The adapters this service registers, in registration order."""

__all__ = ["MARKETPLACE_METRICS"]
