"""Ingest refusals are recorded, never silent (row C33).

A source whose payload no longer maps (a Grafana or Datadog shape change, a
mapping edited badly, an Alertmanager notification past the alert bound) is
answered 400 on every send — and pages nobody. A body that fails its model
is answered before any handler runs, so the record is made from the answer:
:func:`record_refusals` (installed on the application) sees every ``/v2/``
answer in 400..499 that is not an authentication or rate refusal (those are
on the security trail, ``checks.ingest_rejections``), and

* counts it — ``hyperdjango_pager_ingest_refused_total{route, status}``, the route
  one of the ingest paths (bounded labels);
* notes it on the integration key that sent it — ``last_refused_at`` and the
  answer's own detail (``last_refusal``), at most once per
  :data:`RECORD_EVERY` per key, so a storm of refusals is one write per key
  every few seconds; the key's API answer and the doctor
  (``checks.ingest_payload_refusals``) read it.
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta

from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.expressions import Q
from hyperdjango.native import fast_json_loads
from hyperdjango.orgs.resource_keys import presented_resource_key_id
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.telemetry import metrics as _tel_metrics
from services.hyperpager.models.events import REFUSAL_MAX, IntegrationKey

INGEST_PREFIX = "/v2/"
ROUTES = frozenset({"enqueue", "alertmanager", "webhook", "sns", "heartbeats"})
RECORD_EVERY = timedelta(seconds=10)
"""The most often one key's refusal is written."""
_ON_THE_SECURITY_TRAIL = frozenset({401, 403, 404, 429})

_refused_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_ingest_refused_total",
    "Ingest requests refused for what they said (not who sent them), by route "
    "and status.",
    label_names=("route", "status"),
)


def refusal_detail(body: bytes) -> str:
    """What the answer said: its ``detail`` and the fields its ``errors``
    name (the unified error body), at most :data:`REFUSAL_MAX` characters."""
    try:
        parsed = fast_json_loads(body)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    detail = parsed.get("detail")
    errors = parsed.get("errors")
    text = detail if isinstance(detail, str) else ""
    if isinstance(errors, dict) and errors:
        text = f"{text} ({', '.join(sorted(str(k) for k in errors)[:8])})"
    return text[:REFUSAL_MAX]


async def record_refusals(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Count and note an ingest refusal on its key (module docstring)."""
    response = await call_next(request)
    status = response.status
    if (
        not 400 <= status < 500
        or status in _ON_THE_SECURITY_TRAIL
        or not request.path.startswith(INGEST_PREFIX)
    ):
        return response
    route = request.path[len(INGEST_PREFIX) :].split("/", 1)[0]
    _refused_total.inc_tuple((route if route in ROUTES else "other", str(status)))
    key_id = presented_resource_key_id(request, IntegrationKey)
    if key_id is not None:
        # A key id names one row across every organization; the request's
        # org context is the key's own whenever one was presented.
        now = utc_now()
        await (
            IntegrationKey.objects.unscoped()
            .using(get_db())
            .filter(id=key_id)
            .filter(
                Q(last_refused_at__isnull=True)
                | Q(last_refused_at__lt=now - RECORD_EVERY)
            )
            .update(
                last_refused_at=now,
                last_refusal=refusal_detail(response.body) or f"answered {status}",
            )
        )
    return response


__all__ = ["RECORD_EVERY", "refusal_detail", "record_refusals"]
