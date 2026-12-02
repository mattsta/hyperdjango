"""OTLPSpanSink — span batches to an OpenTelemetry collector over OTLP/HTTP JSON.

Each drained batch is one ``POST {endpoint}/v1/traces`` in the standard
OTLP/HTTP JSON encoding (``resourceSpans`` → ``scopeSpans`` → ``spans``),
stdlib HTTP only. Metric scrapes are not sent — pair it with the Prometheus
sink, which serves ``/metrics``.

Configured by settings, like every built-in sink, and attached by name::

    TELEMETRY_SINKS = ["prometheus", "otlp"]
    TELEMETRY_OTLP_ENDPOINT = "http://collector:4318"
    TELEMETRY_OTLP_HEADERS = "x-api-key=..."      # name=value,name=value
    TELEMETRY_SERVICE_NAME = "bookstore"          # the resource's service.name

Delivery is best effort and never raises into the drain thread: a collector
that cannot be reached is logged once when it starts failing and once when it
answers again — not once per drain — and the failed batches are counted in
``hyperdjango_telemetry_otlp_export_failures_total``. The configured headers
usually carry a credential and are never logged.
"""

import http.client
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from hyperdjango.conf import get_setting
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue
lazy from hyperdjango.outbound import checked_header

type OTLPValue = dict[str, str | int | float | bool]
type OTLPAttribute = dict[str, str | OTLPValue]

#: Our span status codes are OTel's proto enum.
_OTLP_STATUS: frozendict[int, str] = frozendict(
    {0: "STATUS_CODE_UNSET", 1: "STATUS_CODE_OK", 2: "STATUS_CODE_ERROR"}
)
_SPAN_KIND_SERVER = 2

_export_failures = _tel_metrics.Counter(
    "hyperdjango_telemetry_otlp_export_failures_total",
    "Span batches the OTLP sink could not deliver to its collector",
)


def otlp_attributes(attrs: dict[str, str | int | float | bool]) -> list[OTLPAttribute]:
    """A flat attribute map as the OTLP ``[{key, value: {…Value}}]`` array,
    each value wrapped by its type (a bool before an int: it is one)."""
    out: list[OTLPAttribute] = []
    for key, value in attrs.items():
        if isinstance(value, bool):
            wrapped: OTLPValue = {"boolValue": value}
        elif isinstance(value, int):
            wrapped = {"intValue": str(value)}
        elif isinstance(value, float):
            wrapped = {"doubleValue": value}
        else:
            wrapped = {"stringValue": str(value)}
        out.append({"key": key, "value": wrapped})
    return out


def otlp_span(span: dict) -> dict[str, JSONValue]:
    """One drained span (the ``TelemetrySink.export_spans`` shape) as an OTLP
    JSON span object."""
    status = span["status"]
    otlp_status: dict[str, JSONValue] = {
        "code": _OTLP_STATUS.get(status["code"], "STATUS_CODE_UNSET")
    }
    if status.get("message"):
        otlp_status["message"] = status["message"]
    out: dict[str, JSONValue] = {
        "traceId": span["trace_id"],
        "spanId": span["span_id"],
        "name": span["name"],
        "kind": _SPAN_KIND_SERVER,
        "startTimeUnixNano": str(span["start_time_unix_nano"]),
        "endTimeUnixNano": str(span["end_time_unix_nano"]),
        "status": otlp_status,
    }
    if span["parent_id"]:
        out["parentSpanId"] = span["parent_id"]
    if span["attributes"]:
        out["attributes"] = otlp_attributes(span["attributes"])
    return out


def parse_headers(text: str) -> tuple[tuple[str, str], ...]:
    """``name=value,name=value`` as header pairs, each checked as a header
    line (ASCII, no CR/LF/NUL, a token name) — refused by name otherwise."""
    pairs: list[tuple[str, str]] = []
    for item in text.split(","):
        if not item.strip():
            continue
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(
                "TELEMETRY_OTLP_HEADERS: each entry is name=value "
                f"(entry {len(pairs) + 1} has no '=')"
            )
        name, value = name.strip(), value.strip()
        checked_header(name, value)
        pairs.append((name, value))
    return tuple(pairs)


@dataclass(slots=True)
class OTLPSpanSink:
    """Span batches to an OTLP/HTTP collector (see the module docstring)."""

    endpoint: str
    service_name: str
    # Usually the collector's credential: kept out of the repr (and the logs).
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    timeout_s: float = 5.0
    _url: str = field(init=False, repr=False, default="")
    _resource: list[OTLPAttribute] = field(init=False, repr=False, default_factory=list)
    _failing: bool = field(init=False, repr=False, default=False)

    def __post_init__(self) -> None:
        self._url = f"{self.endpoint.rstrip('/')}/v1/traces"
        self._resource = otlp_attributes(
            {
                "service.name": self.service_name,
                "telemetry.sdk.name": "hyperdjango",
                "telemetry.sdk.language": "python",
            }
        )

    @classmethod
    def from_settings(cls) -> OTLPSpanSink:
        """The sink ``TELEMETRY_OTLP_*`` and ``TELEMETRY_SERVICE_NAME`` describe."""
        return cls(
            endpoint=str(get_setting("TELEMETRY_OTLP_ENDPOINT")),
            service_name=str(get_setting("TELEMETRY_SERVICE_NAME")),
            headers=parse_headers(str(get_setting("TELEMETRY_OTLP_HEADERS"))),
            timeout_s=float(get_setting("TELEMETRY_OTLP_TIMEOUT_SECONDS")),
        )

    def payload(self, spans: list[dict]) -> dict[str, JSONValue]:
        """The OTLP ``resourceSpans`` envelope for one batch."""
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": self._resource},
                    "scopeSpans": [
                        {
                            "scope": {"name": "hyperdjango"},
                            "spans": [otlp_span(s) for s in spans],
                        }
                    ],
                }
            ]
        }

    # ── TelemetrySink protocol ─────────────────────────────────────────────

    def export_metrics(self, prometheus_text: bytes) -> None:
        """Not sent: the Prometheus sink serves the metrics."""
        return

    def export_spans(self, spans: list[dict]) -> None:
        """POST the batch; a failure is counted and logged once per outage."""
        if not spans:
            return
        request = urllib.request.Request(
            self._url,
            data=fast_json_dumps(self.payload(spans)),
            headers={"Content-Type": "application/json", **dict(self.headers)},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s):
                pass
        # Everything a collector or the network can answer with: a refusal,
        # an HTTP error status (URLError), a timeout or reset (OSError), a
        # malformed answer (HTTPException), an unusable URL (ValueError). The
        # drain thread must never die of one; each is counted.
        except (
            urllib.error.URLError,
            OSError,
            http.client.HTTPException,
            ValueError,
        ) as exc:
            _export_failures.inc()
            if not self._failing:
                self._failing = True
                logger.warning(
                    "telemetry: OTLP collector {url} is not accepting spans "
                    "({err}); counting failed batches until it answers",
                    url=self._url,
                    err=type(exc).__name__,
                )
            return
        if self._failing:
            self._failing = False
            logger.info("telemetry: OTLP collector {url} answers again", url=self._url)

    def flush(self) -> None:
        """Nothing buffered: every batch is sent as it is drained."""
        return

    def close(self) -> None:
        """No connection held between batches."""
        return
