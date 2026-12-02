#!/usr/bin/env python3
# hyper-test: db_isolated
"""Event ingest records exactly what it accepted (plan row B1, claim I13).

Through the application's own dispatch (``TestClient``) and the tables
``hyper setup`` creates:

* one accepted event is one row in the key's organization, for the key's
  service, with everything the event stated — summary, source, severity,
  Events v2's ``class`` (read through its alias), the source timestamp, the
  custom details — and the instant it was received;
* a retry under the same ``Idempotency-Key`` is replayed and records nothing;
* the payload bounds, as a property: for any summary, source and dedup_key
  length around its bound and any severity, the answer is 202 exactly when
  every field is inside its bound, 400 otherwise, never anything else — and a
  row is written exactly when the answer is 202.

Peak RSS: 392 MB measured (the service app imported, set up and seeded in process).
"""

import datetime as dt

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.auth.user import User
from hyperdjango.native._coro import get_thread_event_loop, run_coro_on_loop
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
    run_property,
)
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE
from services.hyperpager.models import (
    EventAction,
    IntegrationKey,
    PagerEvent,
    PagerService,
    Severity,
)
from services.hyperpager.models.events import DEDUP_KEY_MAX, SHORT_TEXT_MAX, SUMMARY_MAX

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_EXAMPLES = 60
_OVER = 40
"""How far past each bound the property's lengths reach."""

SEVERITIES = (*(s.value for s in Severity), "dire")


class Harness:
    """The client, the Acme organization and one integration key."""

    def __init__(self) -> None:
        self.loop = get_thread_event_loop()
        self.client = TestClient(app)
        self.acme_id = 0
        self.service_id = 0
        self.key_id = 0
        self.raw = ""

    def run(self, coro):
        return run_coro_on_loop(self.loop, coro)

    async def prepare(self) -> None:
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        self.acme_id = acme.id
        with org_context(acme.id):
            service = await PagerService.objects.order_by("id").first()
            assert service is not None
            self.service_id = service.id
            minted = await IntegrationKey.mint(
                by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=app.db
            )
        self.key_id = minted.instance.id
        self.raw = minted.raw_key

    async def _count(self) -> int:
        with org_context(self.acme_id):
            return await PagerEvent.objects.count()

    def count(self) -> int:
        return self.run(self._count())

    async def _last(self) -> PagerEvent | None:
        with org_context(self.acme_id):
            return await PagerEvent.objects.order_by("-id").first()

    def last(self) -> PagerEvent | None:
        return self.run(self._last())

    def post(self, body: dict, headers: dict[str, str] | None = None):
        return self.client.post(
            "/v2/enqueue", json={**body, "routing_key": self.raw}, headers=headers
        )


def test_what_is_recorded(h: Harness) -> None:
    print("\n── An accepted event is one row of what it stated ──")
    stamp = dt.datetime(2026, 11, 2, 8, 30, tzinfo=dt.UTC)
    before = h.count()
    resp = h.post(
        {
            "event_action": "trigger",
            "dedup_key": "payments-latency",
            "payload": {
                "summary": "p99 over 2s",
                "source": "prom-eu-1",
                "severity": "error",
                "timestamp": stamp.isoformat(),
                "component": "api",
                "group": "payments",
                "class": "latency",
                "custom_details": {"p99_ms": 2311, "hosts": ["a", "b"]},
            },
        }
    )
    row = h.last()
    check("202", resp.status == 202, resp.text()[:200])
    check("one row more", h.count() == before + 1)
    check(
        "the row is the key's service and key, in the key's organization",
        row is not None
        and row.service_id == h.service_id
        and row.integration_key_id == h.key_id
        and row.tenant_id == h.acme_id,
        repr(row),
    )
    check(
        "…holding what the event stated",
        row is not None
        and row.action is EventAction.TRIGGER
        and row.dedup_key == "payments-latency"
        and row.summary == "p99 over 2s"
        and row.source == "prom-eu-1"
        and row.severity is Severity.ERROR
        and row.source_time == stamp
        and row.component == "api"
        and row.group == "payments"
        and row.event_class == "latency"
        and row.custom_details == {"p99_ms": 2311, "hosts": ["a", "b"]},
        repr(row),
    )
    check(
        "…and when it was received",
        row is not None
        and abs((row.received_at - dt.datetime.now(dt.UTC)).total_seconds()) < 3600,
        repr(row.received_at if row else None),
    )


def test_idempotency(h: Harness) -> None:
    print("\n── A retry under one Idempotency-Key records once ──")
    before = h.count()
    retry = {"idempotency-key": '"retry-7"'}
    event = {
        "event_action": "trigger",
        "payload": {"summary": "s", "source": "x", "severity": "info"},
    }
    first = h.post(event, retry)
    again = h.post(event, retry)
    check(
        "both answered 202, the second replayed",
        first.status == 202
        and again.status == 202
        and again.headers.get("idempotent-replayed") == "true",
        str(again.headers),
    )
    check("…and one row was written", h.count() == before + 1, str(h.count() - before))


def _valid(summary: int, source: int, dedup: int | None, severity: str) -> bool:
    return (
        1 <= summary <= SUMMARY_MAX
        and 1 <= source <= SHORT_TEXT_MAX
        and (dedup is None or 1 <= dedup <= DEDUP_KEY_MAX)
        and severity != "dire"
    )


def prop_bounds(h: Harness):
    @settings(max_examples=_EXAMPLES, deadline=None)
    @given(
        summary=st.integers(0, SUMMARY_MAX + _OVER),
        source=st.integers(0, SHORT_TEXT_MAX + _OVER),
        dedup=st.one_of(st.none(), st.integers(0, DEDUP_KEY_MAX + _OVER)),
        severity=st.sampled_from(SEVERITIES),
    )
    @example(
        summary=SUMMARY_MAX, source=SHORT_TEXT_MAX, dedup=DEDUP_KEY_MAX, severity="info"
    )
    @example(summary=SUMMARY_MAX + 1, source=1, dedup=None, severity="info")
    @example(summary=1, source=SHORT_TEXT_MAX + 1, dedup=None, severity="info")
    @example(summary=1, source=1, dedup=DEDUP_KEY_MAX + 1, severity="info")
    @example(summary=0, source=1, dedup=None, severity="info")
    @example(summary=1, source=1, dedup=0, severity="info")
    @example(summary=1, source=1, dedup=None, severity="dire")
    def prop(summary: int, source: int, dedup: int | None, severity: str) -> None:
        body = {
            "event_action": "trigger",
            "payload": {
                "summary": "s" * summary,
                "source": "x" * source,
                "severity": severity,
            },
        }
        if dedup is not None:
            body["dedup_key"] = "k" * dedup
        before = h.count()
        resp = h.post(body)
        written = h.count() - before
        expected = 202 if _valid(summary, source, dedup, severity) else 400
        assert resp.status == expected, (
            f"{summary=} {source=} {dedup=} {severity=}: {resp.status} "
            f"{resp.text()[:200]}"
        )
        assert written == (1 if expected == 202 else 0), f"{written} rows"

    return prop


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    h = Harness()
    h.run(app.startup())
    try:
        h.run(h.prepare())
        test_what_is_recorded(h)
        test_idempotency(h)
        run_property(prop_bounds(h))
    finally:
        h.run(app.shutdown())
    return finish()


if __name__ == "__main__":
    run_main(main)
