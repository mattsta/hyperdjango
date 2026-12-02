#!/usr/bin/env python3
# hyper-test: db_isolated
"""An open alert's stored history stays within ``ALERT_HISTORY_MAX`` and its
alert stays exact (compaction, I14), through the intake (``record_event``):

With ``ingest_ceiling_per_minute`` 10 and ``alert_history_max`` 200 (one key
holds at most 10 x 10 + 6 = 106 events unsettled at that ceiling), a storm of
distinct triggers and some acknowledgements at the ceiling — every one stating
a source time five minutes ahead, the latest it is believed, so each stays
unsettled the longest — for two simulated hours:

* the stored history never passes the bound, at any intake;
* every event is counted: ``event_count`` is the number sent and
  ``coalesced_count`` the ones no longer stored;
* the alert is the fold over EVERY event sent — identity, start,
  acknowledgement, content, last instant, count — though most rows are gone;
* an event stated inside the deleted history (a deadline fired late) is
  ordered at the compaction's horizon, and the alert is still the fold over
  every event; a resolve inside the skew bound, after the horizon, splits the
  lifetime and both stored lifetimes are the fold's;
* explaining a compacted event of the alert answers the 404 that says it was
  compacted into the alert; a kept one is explained; an id the alert never
  compacted is the plain 404;
* the doctor's ``pager.alert_history`` passes, naming the largest stored
  history.

Peak RSS: 530 MB measured (the service app imported, set up and seeded).
"""

import asyncio
import os
from datetime import timedelta

# Before the service is imported: its configuration reads the environment.
# env-boundary: this file's own small storm bound, read by the service as a
# replica reads it.
os.environ["HYPERPAGER_INGEST_CEILING_PER_MINUTE"] = "10"
os.environ["HYPERPAGER_ALERT_HISTORY_MAX"] = "200"

from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.orgs import Organization, org_context  # noqa: E402
from hyperdjango.services_registry import app_path, seed_path  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager import events as events_module  # noqa: E402
from services.hyperpager.alert_fold import FoldEvent, fold  # noqa: E402
from services.hyperpager.app import app, orgs  # noqa: E402
from services.hyperpager.checks import alert_history_reading  # noqa: E402
from services.hyperpager.events import (  # noqa: E402
    ALERT_HISTORY_MAX,
    INGEST_SCOPE,
    UNSETTLED_AT_CEILING,
    EventPayload,
    _fold_event,
    record_event,
)
from services.hyperpager.models import (  # noqa: E402
    Alert,
    EventAction,
    IntegrationKey,
    PagerEvent,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

KEY = "compact"
STEP = timedelta(seconds=6)
"""Ten events a minute: the ingest ceiling this file sets."""
AHEAD = timedelta(minutes=5)
"""Every event states a source time this far ahead: believed, and so
unsettled the longest (``alert_fold.UNSETTLED_SPAN``)."""
SENT = 1200
"""Two simulated hours at the ceiling."""
ACK_EVERY = 97


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        with org_context(acme.id):
            service = PagerService(name="Compacting")
            await service.save(db=db)
            minted = await IntegrationKey.mint(
                by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
            )
        key = minted.instance.id
        check(
            "the bound exceeds what one key can hold unsettled at the ceiling",
            ALERT_HISTORY_MAX == 200 and UNSETTLED_AT_CEILING == 100,
            f"{ALERT_HISTORY_MAX} {UNSETTLED_AT_CEILING}",
        )
        t0 = utc_now() + timedelta(days=3)
        sent: list[FoldEvent] = []

        async def send(action, at, stated, value: int = 0) -> PagerEvent:
            with org_context(acme.id):
                row = await record_event(
                    key,
                    action,
                    dedup_key=KEY,
                    payload=EventPayload(
                        summary="queue depth high",
                        source="probe",
                        severity=Severity.ERROR,
                        custom_details={"depth": value},
                        timestamp=stated,
                    )
                    if action is EventAction.TRIGGER
                    else None,
                    timestamp=stated,
                    at=at,
                    db=db,
                )
            sent.append(_fold_event(row))
            return row

        async def stored() -> int:
            with org_context(acme.id):
                return await PagerEvent.objects.using(db).filter(dedup_key=KEY).count()

        async def alerts() -> list[Alert]:
            with org_context(acme.id):
                return (
                    await Alert.objects.using(db)
                    .filter(dedup_key=KEY)
                    .order_by("valid_from")
                    .all()
                )

        async def agrees() -> bool:
            """The stored alerts are the fold over every event sent."""
            rows = await alerts()
            return [
                (
                    a.opened_by_event_id,
                    a.valid_from,
                    a.valid_until,
                    a.acknowledged_at,
                    a.state,
                    a.event_count,
                    a.summary,
                    a.last_event_at,
                )
                for a in rows
            ] == [
                (
                    life.opened_by,
                    life.start,
                    life.end,
                    life.acknowledged_at,
                    events_module._state_of(life),
                    life.events,
                    life.summary,
                    life.last_event_at,
                )
                for life in fold(sent)
            ]

        print(f"\n── {SENT} distinct events at the ceiling ──")
        most = 0
        for n in range(SENT):
            at = t0 + n * STEP
            action = (
                EventAction.ACKNOWLEDGE
                if n % ACK_EVERY == ACK_EVERY - 1
                else EventAction.TRIGGER
            )
            await send(action, at, at + AHEAD, n)
            most = max(most, await stored())
        (alert,) = await alerts()
        now_stored = await stored()
        check(
            f"the stored history never passed {ALERT_HISTORY_MAX} at any intake "
            f"(most: {most}, now {now_stored})",
            most <= ALERT_HISTORY_MAX and now_stored <= ALERT_HISTORY_MAX,
            f"{most} {now_stored}",
        )
        check(
            "every event is counted: event_count is the number sent, "
            "coalesced_count the ones no longer stored",
            alert.event_count == SENT
            and alert.coalesced_count == SENT - now_stored
            and alert.coalesced_count > SENT // 2,
            f"{alert.event_count} {alert.coalesced_count} {now_stored}",
        )
        check(
            "…and the alert is the fold over every event sent, most of them gone",
            await agrees() and alert.compacted_before is not None,
            repr(alert),
        )

        print("\n── Late events ──")
        assert alert.compacted_before is not None
        last = t0 + (SENT - 1) * STEP
        inside = alert.valid_from + timedelta(minutes=30)
        late = await send(EventAction.TRIGGER, inside, None, 99999)
        check(
            "an event stated inside the deleted history is ordered at the "
            "compaction's horizon, and the alert is the fold over every event",
            inside < alert.compacted_before
            and late.effective_at == alert.compacted_before
            and await agrees(),
            f"{late.effective_at} {alert.compacted_before}",
        )
        resolved_at = last + AHEAD - 3 * STEP
        await send(EventAction.RESOLVE, last + STEP, resolved_at)
        split = await alerts()
        check(
            "a resolve inside the skew bound, after the horizon, splits the "
            "lifetime: both stored lifetimes are the fold over every event",
            len(split) == 2
            and split[0].valid_until == resolved_at
            and split[0].id == alert.id
            and await agrees(),
            repr(split),
        )

        print("\n── Explaining a compacted event ──")
        with org_context(acme.id):
            kept = set(
                await PagerEvent.objects.using(db)
                .filter(dedup_key=KEY)
                .values_list("id", flat=True)
                .all()
            )
        gone = next(e.id for e in sent if e.id not in kept)
        _api_key, raw = await orgs.create_api_key(
            maya, acme, name="compaction", scopes="*"
        )
        client = TestClient(app)
        bearer = {"authorization": f"Bearer {raw}"}
        compacted = client.get(
            f"/api/alerts/{alert.id}/events/{gone}/explain", headers=bearer
        )
        explained = client.get(
            f"/api/alerts/{alert.id}/events/{alert.opened_by_event_id}/explain",
            headers=bearer,
        )
        never = client.get(
            f"/api/alerts/{alert.id}/events/{max(kept) + 1000}/explain",
            headers=bearer,
        )
        check(
            "a compacted event's explanation is the 404 that says it was "
            "compacted into the alert",
            compacted.status == 404
            and f"event {gone} was compacted into alert {alert.id}"
            in compacted.json()["detail"],
            f"{compacted.status} {compacted.text()}",
        )
        check(
            "…a kept one (the alert's identity) is explained; an id the alert "
            "never compacted is the plain 404",
            explained.status == 200
            and explained.json()["event"]["id"] == alert.opened_by_event_id
            and never.status == 404
            and "compacted" not in never.json()["detail"],
            f"{explained.status} {never.status} {never.text()}",
        )

        print("\n── The doctor ──")
        reading = await alert_history_reading(db)
        check(
            "pager.alert_history passes: the bound exceeds what a key holds "
            "unsettled at the ceiling, and no open alert stores past it",
            reading.status is CheckStatus.PASS,
            reading.message,
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
