#!/usr/bin/env python3
# hyper-test: db_isolated
"""Prometheus Alertmanager as an event source (plan row C5).

The mapping, purely (``services.hyperpager.alertmanager.normalize``):

* a notification of a firing and a resolved alert is a trigger and a
  resolve, in order, each keyed ``am.<fingerprint>``; the trigger says what
  the annotations and labels say (summary, source = instance, component =
  job, class = alertname, group = the group key, severity from the label)
  and keeps them exactly in ``custom_details``; it happened at
  ``startsAt``, the resolve at ``endsAt``; Alertmanager's zero time is no
  time;
* an alert with no fingerprint is keyed by its label set — the same key
  whatever order the labels come in, another key for another label set
  (property);
* the severity label's every word maps as declared, case-blind; any other
  word is a warning; a group key longer than the field is hashed, stably;
* a notification of more than ``ALERTS_MAX`` alerts does not validate;
* a description with an escape sequence is recorded: the display fields
  cleaned of controls (TAB, LF, CR kept), the annotation kept exactly.

The flapping corpus (``services/hyperpager/corpora/alertmanager_flapping.json``:
fires, is notified again, resolves, fires, resolves, fires) replayed through
the real intake, each delivery received when the corpus says:

* in order: three alert lifetimes — resolved, resolved, triggered — the
  repeated firing counted on the first, not a fourth;
* in any order of arrival (reversed, and orders Hypothesis draws), the same
  lifetimes with the same bounds: what the source said decides, not when
  the notifications arrived (I14 through this adapter).

Peak RSS: 462 MB measured (the application, one alert at a time).
"""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from services.hyperpager.alertmanager import (
    ALERTS_MAX,
    SEVERITIES,
    AlertIn,
    AlertmanagerState,
    NotificationIn,
    dedup_key_of,
    group_of,
    normalize,
    severity_of,
)
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, record_event
from services.hyperpager.models import (
    Alert,
    EventAction,
    IntegrationKey,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()
CORPUS = (
    Path(__file__).resolve().parent.parent
    / "services/hyperpager/corpora/alertmanager_flapping.json"
)

NOTIFICATION = {
    "version": "4",
    "groupKey": '{}:{alertname="DiskFull"}',
    "status": "firing",
    "receiver": "pager",
    "groupLabels": {"alertname": "DiskFull"},
    "externalURL": "http://alertmanager:9093",
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "DiskFull",
                "instance": "db-7:9100",
                "job": "node",
                "severity": "Critical",
            },
            "annotations": {"summary": "Disk almost full on db-7"},
            "startsAt": "2026-03-01T10:00:00+00:00",
            "endsAt": "0001-01-01T00:00:00+00:00",
            "generatorURL": "http://prometheus:9090/graph?g0.expr=disk",
            "fingerprint": "aa11bb22cc33dd44",
        },
        {
            "status": "resolved",
            "labels": {"alertname": "DiskFull", "instance": "db-8:9100"},
            "annotations": {},
            "startsAt": "2026-03-01T09:00:00+00:00",
            "endsAt": "2026-03-01T09:55:00+00:00",
            "fingerprint": "ee55ff66aa77bb88",
        },
    ],
}


def mapping() -> None:
    events = normalize(NotificationIn.model_validate(NOTIFICATION))
    fire, done = events
    payload = fire.payload
    assert payload is not None
    check(
        "a firing and a resolved alert: a trigger and a resolve, in order, keyed by fingerprint",
        [e.action for e in events] == [EventAction.TRIGGER, EventAction.RESOLVE]
        and fire.dedup_key == "am.aa11bb22cc33dd44"
        and done.dedup_key == "am.ee55ff66aa77bb88"
        and done.payload is None,
        repr(events),
    )
    check(
        "the trigger says what the alert says, and keeps its labels and annotations",
        payload.summary == "Disk almost full on db-7"
        and payload.source == "db-7:9100"
        and payload.component == "node"
        and payload.event_class == "DiskFull"
        and payload.group == '{}:{alertname="DiskFull"}'
        and payload.severity is Severity.CRITICAL
        and payload.custom_details is not None
        and payload.custom_details["labels"] == NOTIFICATION["alerts"][0]["labels"]
        and payload.custom_details["fingerprint"] == "aa11bb22cc33dd44"
        and payload.custom_details["external_url"] == "http://alertmanager:9093",
        repr(payload),
    )
    check(
        "the trigger happened at startsAt, the resolve at endsAt; the zero time is no time",
        fire.timestamp == datetime.fromisoformat("2026-03-01T10:00:00+00:00")
        and done.timestamp == datetime.fromisoformat("2026-03-01T09:55:00+00:00")
        and normalize(
            NotificationIn.model_validate(
                {
                    "status": "resolved",
                    "alerts": [
                        {
                            "status": "resolved",
                            "endsAt": "0001-01-01T00:00:00+00:00",
                            "fingerprint": "00",
                        }
                    ],
                }
            )
        )[0].timestamp
        is None,
    )
    words = all(
        severity_of({"severity": w.upper()}) is s for w, s in SEVERITIES.items()
    )
    check(
        "every severity word maps as declared, case-blind; another word is a warning",
        words
        and severity_of({"severity": "disaster"}) is Severity.WARNING
        and severity_of({}) is Severity.WARNING,
    )
    long_key = "{}:" + "x" * 400
    check(
        "a group key longer than the field is hashed, stably",
        group_of(long_key) == group_of(long_key)
        and group_of(long_key).startswith("am-group.")
        and len(group_of(long_key)) <= 255
        and group_of("short") == "short",
    )
    refused = False
    try:
        NotificationIn.model_validate(
            {
                "status": "firing",
                "alerts": [{"status": "firing", "fingerprint": "ff"}]
                * (ALERTS_MAX + 1),
            }
        )
    except ValidationError, ValidationErrors:
        refused = True
    check(f"more than {ALERTS_MAX} alerts do not validate", refused)
    _keys_follow_the_label_set()
    check("no fingerprint: keyed by the label set, whatever its order", True)


_LABELS = st.dictionaries(
    st.text(alphabet="abcdefghij_", min_size=1, max_size=8),
    # Any text a source may write, controls included (not NUL or a lone
    # surrogate, which no text column holds).
    st.text(
        alphabet=st.characters(
            blacklist_categories=("Cs",), blacklist_characters="\x00"
        ),
        max_size=12,
    ),
    min_size=1,
    max_size=6,
)


@settings(max_examples=100, deadline=None)
@given(_LABELS, _LABELS)
def _keys_follow_the_label_set(a: dict[str, str], b: dict[str, str]) -> None:
    reversed_a = dict(reversed(list(a.items())))
    key_a = dedup_key_of(AlertIn(status=AlertmanagerState.FIRING, labels=a))
    assert key_a == dedup_key_of(
        AlertIn(status=AlertmanagerState.FIRING, labels=reversed_a)
    )
    assert (
        key_a == dedup_key_of(AlertIn(status=AlertmanagerState.FIRING, labels=b))
    ) == (a == b)


def _corpus() -> dict:
    return json.loads(CORPUS.read_text(encoding="utf-8"))


def _shift(text: str, by: timedelta) -> str:
    when = datetime.fromisoformat(text)
    if when.year < 1971:
        return text
    return (when + by).isoformat()


async def _replay(
    key_id: int, corpus: dict, order: list[int], fingerprint: str, base: datetime, db
) -> list[tuple[str, datetime, datetime | None]]:
    """Deliver the corpus in ``order`` (each received when the corpus says,
    whatever the order), as alert ``fingerprint``; its lifetimes."""
    by = base - datetime.fromisoformat(corpus["epoch"])
    after = timedelta(seconds=corpus["received_after_s"])
    deliveries = corpus["deliveries"]
    for index in order:
        one = deliveries[index]
        note = NotificationIn.model_validate(
            {
                "status": one["status"],
                "alerts": [
                    {
                        "status": one["status"],
                        "labels": corpus["labels"],
                        "annotations": corpus["annotations"],
                        "startsAt": _shift(one["startsAt"], by),
                        "endsAt": _shift(one["endsAt"], by),
                        "fingerprint": fingerprint,
                    }
                ],
            }
        )
        received = datetime.fromisoformat(one["at"]) + by + after
        for event in normalize(note):
            await record_event(
                key_id,
                event.action,
                dedup_key=event.dedup_key,
                payload=event.payload,
                timestamp=event.timestamp,
                at=received,
                db=db,
            )
    lifetimes = (
        await Alert.objects.using(db)
        .filter(dedup_key=f"am.{fingerprint}")
        .order_by("valid_from")
        .all()
    )
    return [(a.state.value, a.valid_from, a.valid_until) for a in lifetimes]


async def _controls(key_id: int, base: datetime, db) -> None:
    """A description carrying an escape sequence is recorded: the display
    fields cleaned, the annotation itself kept exactly."""
    escaped = "Disk \x1b[31mfull\x1b[0m\non db-9"
    note = NotificationIn.model_validate(
        {
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "Disk\x07Full", "instance": "db-9"},
                    "annotations": {"summary": escaped},
                    "startsAt": base.isoformat(),
                    "fingerprint": "c0c0c0c0",
                }
            ],
        }
    )
    (event,) = normalize(note)
    stored = await record_event(
        key_id,
        event.action,
        dedup_key=event.dedup_key,
        payload=event.payload,
        timestamp=event.timestamp,
        at=base,
        db=db,
    )
    check(
        "an escape in a description: recorded, shown cleaned, kept exactly",
        stored.summary == "Disk  [31mfull [0m\non db-9"
        and stored.event_class == "Disk Full"
        and stored.custom_details["annotations"] == {"summary": escaped},
        repr((stored.summary, stored.event_class, stored.custom_details)),
    )


async def replays() -> None:
    corpus = _corpus()
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        base = utc_now() + timedelta(days=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key_id = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            n = len(corpus["deliveries"])
            in_order = await _replay(
                key_id, corpus, list(range(n)), "f0000000", base, db
            )
            first = (
                await Alert.objects.using(db)
                .filter(dedup_key="am.f0000000")
                .order_by("valid_from")
                .first()
            )
            check(
                "in order: three lifetimes, resolved, resolved, triggered; the repeat "
                "counted on the first",
                [s for s, _, _ in in_order] == corpus["expected"]["lifetimes"]
                and first is not None
                and first.event_count == 3,
                repr((in_order, None if first is None else first.event_count)),
            )
            await _controls(key_id, base, db)
            orders = [list(reversed(range(n)))]
            drawn: list[list[int]] = []

            @settings(max_examples=6, deadline=None)
            @given(st.permutations(list(range(n))))
            def draw(order: list[int]) -> None:
                drawn.append(list(order))

            draw()
            orders.extend(drawn)
            same = []
            for i, order in enumerate(orders, start=1):
                found = await _replay(key_id, corpus, order, f"f{i:07d}", base, db)
                same.append(found == in_order)
            check(
                "in any order of arrival, the same lifetimes with the same bounds",
                all(same) and len(same) == len(orders),
                repr(list(zip(orders, same, strict=True))),
            )


def main() -> bool:
    mapping()
    hyper_setup(APP, seed=SEED)
    asyncio.run(replays())
    return finish()


if __name__ == "__main__":
    run_main(main)
